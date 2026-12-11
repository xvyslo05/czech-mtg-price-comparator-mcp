"""Request-body cap, security response headers and a validation-error handler
that never echoes the submitted input.

All three middlewares are pure ASGI (not ``BaseHTTPMiddleware``) so streaming
responses (the NDJSON optimize stream) are passed through chunk by chunk.
"""

from __future__ import annotations

import logging
import os

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

MAX_BODY_BYTES_ENV = "CZ_MTG_MAX_BODY_BYTES"
DEFAULT_MAX_BODY_BYTES = 524288

# Routes whose responses are per-caller or must never be served from a cache.
NO_STORE_EXACT: frozenset[str] = frozenset(
    {"/v1/cards/compare", "/v1/cards/search", "/v1/quota"}
)
NO_STORE_PREFIXES: tuple[str, ...] = (
    "/v1/auth/",
    "/v1/account/",
    "/v1/decklists/",
    "/v1/billing/",
    "/v1/feedback",
    "/v1/config",
)

SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "strict-origin-when-cross-origin"),
)


def max_body_bytes_from_env() -> int:
    value = os.environ.get(MAX_BODY_BYTES_ENV)
    if value is None:
        return DEFAULT_MAX_BODY_BYTES
    try:
        parsed = int(value)
        if parsed < 1:
            raise ValueError
        return parsed
    except ValueError as exc:
        raise ValueError(f"{MAX_BODY_BYTES_ENV} must be a positive integer") from exc


class _BodyTooLarge(HTTPException):
    """An HTTPException so FastAPI's body reader re-raises it (any other
    exception from ``receive`` becomes a 400) and the app answers 413."""

    def __init__(self) -> None:
        super().__init__(status_code=413, detail="request too large")


class BodySizeLimitMiddleware:
    """413 for request bodies above ``max_bytes``: up front when
    ``Content-Length`` already says so, else while a chunked body streams in."""

    def __init__(self, app: ASGIApp, max_bytes: int | None = None) -> None:
        self.app = app
        self.max_bytes = max_bytes if max_bytes is not None else max_body_bytes_from_env()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        for name, value in scope["headers"]:
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = 0
                if declared > self.max_bytes:
                    await self._reject(scope, receive, send)
                    return
                break

        received = 0
        started = False

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise _BodyTooLarge()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, tracking_send)
        except _BodyTooLarge:
            if started:
                raise
            await self._reject(scope, receive, send)

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse({"detail": "request too large"}, status_code=413)
        await response(scope, receive, send)


class UnhandledErrorMiddleware:
    """500 ``{"detail": "internal error"}`` for an exception no handler took.

    Starlette's own handler for ``Exception`` sits outside the user middleware,
    so its response would miss the security headers; this one is added inside
    ``SecurityHeadersMiddleware``. Only the exception type is logged, never its
    message. Once the response has started the exception is re-raised."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except ClientDisconnect:
            raise
        except Exception as exc:  # noqa: BLE001 — last line of defence
            log.error("unhandled exception: %s", type(exc).__name__)
            if started:
                raise
            response = JSONResponse({"detail": "internal error"}, status_code=500)
            await response(scope, receive, send)


class SecurityHeadersMiddleware:
    """Adds the static security headers to every response and
    ``Cache-Control: no-store`` on per-caller routes that set no policy."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"].rstrip("/") or "/"
        no_store = path in NO_STORE_EXACT or any(
            path.startswith(prefix) for prefix in NO_STORE_PREFIXES
        )

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS:
                    headers[name] = value
                if no_store and "cache-control" not in headers:
                    headers["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_with_headers)


async def validation_error_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    """422 with ``loc``/``msg``/``type`` only: FastAPI's default also returns
    ``input`` (the submitted value, e.g. a password), ``ctx`` and ``url``."""
    return JSONResponse(
        status_code=422,
        content={
            "detail": [
                {"loc": list(err["loc"]), "msg": err["msg"], "type": err["type"]}
                for err in exc.errors()
            ]
        },
    )
