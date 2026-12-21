from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Generic, TypeVar

T = TypeVar("T")


class TTLCache(Generic[T]):
    def __init__(
        self,
        ttl_seconds: float = 600.0,
        max_entries: int | None = None,
        *,
        max_weight: int | None = None,
        weigh: Callable[[T], int] | None = None,
    ) -> None:
        """``max_weight`` bounds the sum of ``weigh(value)`` over all entries."""
        self.ttl = ttl_seconds
        self.max_entries = max_entries
        self.max_weight = max_weight
        self._weigh = weigh
        self._weight = 0
        self._store: dict[str, tuple[float, float, T, int]] = {}  # key -> (stored at, ttl, value, weight)

    def _drop(self, key: str) -> None:
        item = self._store.pop(key, None)
        if item is not None:
            self._weight -= item[3]

    def get(self, key: str) -> T | None:
        item = self._store.get(key)
        if item is None:
            return None
        ts, ttl, value, _ = item
        if time.monotonic() - ts > ttl:
            self._drop(key)
            return None
        return value

    def set(self, key: str, value: T, ttl: float | None = None) -> None:
        now = time.monotonic()
        # Entries use the cache's TTL unless a shorter ``ttl`` is given (rare, so
        # insertion order is nearly expiry order): an overwrite moves the key to
        # the newest end, and eviction only ever looks at the oldest end (O(1)
        # amortised): expired entries go, then the oldest while the cache is
        # full or over its weight. A short-lived entry behind an older one
        # expires on ``get`` and is bounded by the limits.
        self._drop(key)
        weight = self._weigh(value) if self._weigh is not None else 0
        if self.max_weight is not None and weight > self.max_weight:
            return  # would not fit even alone
        if self.max_entries is not None or self.max_weight is not None:
            while self._store:
                oldest = next(iter(self._store))
                stored_at, stored_ttl = self._store[oldest][:2]
                if (
                    now - stored_at > stored_ttl
                    or (self.max_entries is not None and len(self._store) >= self.max_entries)
                    or (self.max_weight is not None and self._weight + weight > self.max_weight)
                ):
                    self._drop(oldest)
                else:
                    break
        self._store[key] = (now, self.ttl if ttl is None else min(ttl, self.ttl), value, weight)
        self._weight += weight

    def clear(self) -> None:
        self._store.clear()
        self._weight = 0

    async def get_or_compute(
        self,
        key: str,
        fn: Callable[[], Awaitable[T]],
        ttl_of: Callable[[], float | None] | None = None,
    ) -> T:
        """``ttl_of`` is asked after ``fn`` ran for a shorter TTL of this entry."""
        cached = self.get(key)
        if cached is not None:
            return cached
        value = await fn()
        self.set(key, value, ttl_of() if ttl_of is not None else None)
        return value
