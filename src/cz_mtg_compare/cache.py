from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Generic, TypeVar

T = TypeVar("T")


class TTLCache(Generic[T]):
    def __init__(self, ttl_seconds: float = 600.0, max_entries: int | None = None) -> None:
        self.ttl = ttl_seconds
        self.max_entries = max_entries
        self._store: dict[str, tuple[float, T]] = {}

    def get(self, key: str) -> T | None:
        item = self._store.get(key)
        if item is None:
            return None
        ts, value = item
        if time.monotonic() - ts > self.ttl:
            self._store.pop(key, None)
            return None
        return value

    def set(self, key: str, value: T) -> None:
        now = time.monotonic()
        # One TTL per cache, so insertion order is expiry order: an overwrite
        # moves the key to the newest end, and eviction only ever looks at the
        # oldest end (O(1) amortised): expired entries go, then the oldest
        # while the cache is full.
        self._store.pop(key, None)
        if self.max_entries is not None:
            while self._store:
                oldest = next(iter(self._store))
                if now - self._store[oldest][0] > self.ttl or len(self._store) >= self.max_entries:
                    del self._store[oldest]
                else:
                    break
        self._store[key] = (now, value)

    def clear(self) -> None:
        self._store.clear()

    async def get_or_compute(self, key: str, fn: Callable[[], Awaitable[T]]) -> T:
        cached = self.get(key)
        if cached is not None:
            return cached
        value = await fn()
        self.set(key, value)
        return value
