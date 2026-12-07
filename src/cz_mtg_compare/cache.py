from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Generic, TypeVar

T = TypeVar("T")


class TTLCache(Generic[T]):
    def __init__(self, ttl_seconds: float = 600.0, max_entries: int | None = None) -> None:
        self.ttl = ttl_seconds
        self.max_entries = max_entries
        self._store: dict[str, tuple[float, float, T]] = {}  # key -> (stored at, ttl, value)

    def get(self, key: str) -> T | None:
        item = self._store.get(key)
        if item is None:
            return None
        ts, ttl, value = item
        if time.monotonic() - ts > ttl:
            self._store.pop(key, None)
            return None
        return value

    def set(self, key: str, value: T, ttl: float | None = None) -> None:
        now = time.monotonic()
        # Entries use the cache's TTL unless a shorter ``ttl`` is given (rare, so
        # insertion order is nearly expiry order): an overwrite moves the key to
        # the newest end, and eviction only ever looks at the oldest end (O(1)
        # amortised): expired entries go, then the oldest while the cache is
        # full. A short-lived entry behind an older one expires on ``get`` and
        # is bounded by ``max_entries``.
        self._store.pop(key, None)
        if self.max_entries is not None:
            while self._store:
                oldest = next(iter(self._store))
                if now - self._store[oldest][0] > self._store[oldest][1] or len(self._store) >= self.max_entries:
                    del self._store[oldest]
                else:
                    break
        self._store[key] = (now, self.ttl if ttl is None else min(ttl, self.ttl), value)

    def clear(self) -> None:
        self._store.clear()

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
