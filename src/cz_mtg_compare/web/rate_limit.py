"""Per-process sliding-window request limits; use a shared limiter in production clusters."""
from __future__ import annotations

import math
import os
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .quota import canonical_ip


META_PATHS = frozenset({
    "/v1/quota",
    "/v1/auth/me",
    "/v1/auth/whoami",
    "/v1/account/searches",
    "/v1/config",
    "/v1/shops",
    "/v1/shops/catalog",
    "/v1/shops/capabilities",
})


@dataclass(frozen=True)
class RateLimitSettings:
    search_per_minute: int = 60
    auth_per_minute: int = 10
    optimize_per_minute: int = 3
    max_keys: int = 10000
    meta_per_minute: int = 120

    def __post_init__(self) -> None:
        if min(self.search_per_minute, self.auth_per_minute, self.optimize_per_minute,
               self.max_keys, self.meta_per_minute) < 1:
            raise ValueError("rate limits and max_keys must be positive")

    @classmethod
    def from_env(cls) -> RateLimitSettings:
        def read(name: str, default: int) -> int:
            value = os.environ.get(name)
            if value is None:
                return default
            try:
                parsed = int(value)
                if parsed < 1:
                    raise ValueError
                return parsed
            except ValueError as exc:
                raise ValueError(f"{name} must be a positive integer") from exc

        return cls(
            search_per_minute=read("CZ_MTG_RATE_SEARCH_PER_MINUTE", 60),
            auth_per_minute=read("CZ_MTG_RATE_AUTH_PER_MINUTE", 10),
            optimize_per_minute=read("CZ_MTG_RATE_OPTIMIZE_PER_MINUTE", 3),
            max_keys=read("CZ_MTG_RATE_MAX_KEYS", 10000),
            meta_per_minute=read("CZ_MTG_RATE_META_PER_MINUTE", 120),
        )


class RateLimitMiddleware:
    """Limit by ASGI client address (IPv6 collapsed to its /64, like the quota),
    never by untrusted forwarding headers."""

    def __init__(self, app: ASGIApp, settings: RateLimitSettings | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.app = app
        self.settings = settings or RateLimitSettings.from_env()
        self.clock = clock
        self._buckets: dict[tuple[str, str], deque[float]] = {}

    def _classify(self, method: str, path: str) -> tuple[str, int] | None:
        # Match whole route paths, including optional trailing slashes, so
        # unrelated endpoints and preflight requests don't consume a budget.
        path = path.rstrip("/")
        if method == "GET" and path in {"/v1/cards/search", "/v1/cards/compare", "/v1/cards/lookup", "/v1/cards/autocomplete", "/v1/cards/prints"}:
            return "search", self.settings.search_per_minute
        if method == "POST" and path == "/v1/decklists/check":
            return "check", self.settings.optimize_per_minute
        if method == "POST" and path in {"/v1/decklists/optimize", "/v1/decklists/optimize/stream"}:
            return "optimize", self.settings.optimize_per_minute
        # Both create a session row for a cookieless caller. The web client
        # fetches a CSRF token before every write, so that route gets the
        # roomier search limit in its own bucket.
        if method == "GET" and path == "/v1/auth/csrf":
            return "csrf", self.settings.search_per_minute
        if method == "GET" and path == "/v1/auth/oauth/google/start":
            return "auth", self.settings.auth_per_minute
        if method == "POST" and path in {
            "/v1/auth/login",
            "/v1/auth/signup",
            "/v1/auth/verify/request",
            "/v1/auth/verify/confirm",
            "/v1/auth/password/forgot",
            "/v1/auth/password/reset",
            "/v1/auth/password/change",
            "/v1/auth/account/delete",
            "/v1/billing/checkout",
            "/v1/billing/checkout/confirm",
            "/v1/billing/portal",
            "/v1/feedback",
        }:
            return "auth", self.settings.auth_per_minute
        # Cheap reads (quota, session identity, config, shop lists) that still
        # hit the database or the shop registry; /v1/health stays unlimited.
        if method == "GET" and path in META_PATHS:
            return "meta", self.settings.meta_per_minute
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        bucket_type = self._classify(scope["method"], scope["path"])
        if bucket_type is None:
            await self.app(scope, receive, send)
            return
        category, limit = bucket_type
        client = scope.get("client")
        key = (category, canonical_ip(client[0]) if client else "unknown")
        now = self.clock()
        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= self.settings.max_keys:
                # Remove expired keys first. If all are active, reject the new
                # key rather than evicting a live bucket and resetting a quota.
                expired = [k for k, v in self._buckets.items() if v[-1] <= now - 60]
                for old_key in expired:
                    del self._buckets[old_key]
                if len(self._buckets) >= self.settings.max_keys:
                    retry = max(1, math.ceil(min(v[-1] for v in self._buckets.values()) + 60 - now))
                    await self._reject(scope, receive, send, retry)
                    return
            bucket = self._buckets[key] = deque()
        while bucket and bucket[0] <= now - 60:
            bucket.popleft()
        if len(bucket) >= limit:
            retry = max(1, math.ceil(bucket[0] + 60 - now))
            await self._reject(scope, receive, send, retry)
            return
        bucket.append(now)
        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send, retry: int) -> None:
        response = JSONResponse({"detail": "Too many requests"}, status_code=429,
                                headers={"Retry-After": str(retry)})
        await response(scope, receive, send)
