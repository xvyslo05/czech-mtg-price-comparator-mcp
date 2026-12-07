from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Iterable
from typing import Any

from ..models import Offer, SearchQuery, ShopId

# Seconds after the start of ``adapter.search()`` past which an adapter stops
# starting further requests (next result page, product-detail fetches) and
# returns what it has. Well below aggregator.PER_SHOP_TIMEOUT_S so a slow shop
# answers partially instead of timing out and losing everything it fetched.
SOFT_DEADLINE_S = 10.0


def _now() -> float:
    """Monotonic clock of :class:`Deadline`; tests monkeypatch it."""
    return time.monotonic()


class DeadlineExceeded(Exception):
    """Result slot of a task :meth:`Deadline.gather` cancelled for lack of time."""


class Deadline:
    """Soft time budget of one ``adapter.search()`` call, started on creation."""

    def __init__(self) -> None:
        self._start = _now()

    def elapsed(self) -> float:
        return _now() - self._start

    def passed(self) -> bool:
        return self.elapsed() >= SOFT_DEADLINE_S

    def remaining(self) -> float:
        return max(0.0, SOFT_DEADLINE_S - self.elapsed())

    async def gather(self, awaitables: Iterable[Awaitable[Any]]) -> list[Any]:
        """Like ``gather(..., return_exceptions=True)`` within the remaining
        budget: tasks still running when it is spent are cancelled and their
        slot holds a :class:`DeadlineExceeded`."""
        pending = list(awaitables)
        if self.remaining() <= 0:
            for a in pending:
                getattr(a, "close", lambda: None)()  # never started
            return [DeadlineExceeded() for _ in pending]
        tasks = [asyncio.ensure_future(a) for a in pending]
        if not tasks:
            return []
        try:
            await asyncio.wait(tasks, timeout=self.remaining())
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return [
            DeadlineExceeded() if t.cancelled() else (t.exception() or t.result()) for t in tasks
        ]


class AccountFeatureNotSupported(RuntimeError):
    """A shop adapter doesn't implement the requested account feature."""

    def __init__(self, shop_id: str, feature: str) -> None:
        self.shop_id = shop_id
        self.feature = feature
        super().__init__(f"shop '{shop_id}' does not support {feature}")


class ShopAdapter(ABC):
    shop_id: ShopId
    base_url: str

    # Account-feature capability flags. Adapters override individually as
    # features come online; the default (all False) keeps existing
    # read-only adapters honest about what they can do.
    supports_login: bool = False
    supports_cart: bool = False
    supports_watchlist: bool = False

    @abstractmethod
    async def search(self, query: SearchQuery) -> list[Offer]:
        """Search the shop and return raw offers (already normalized into the Offer model)."""

    async def parse(self, html: str, query: SearchQuery) -> list[Offer]:
        """Parse pre-fetched HTML. Default impl raises; adapters override when fixture testing."""
        raise NotImplementedError

    # --- Account features ---------------------------------------------------
    # Default impls raise AccountFeatureNotSupported. Adapters that support a
    # feature override the matching method *and* set the matching flag to True.

    async def login(self) -> None:
        raise AccountFeatureNotSupported(self.shop_id, "login")

    async def logout(self) -> None:
        raise AccountFeatureNotSupported(self.shop_id, "logout")

    async def add_to_cart(self, shop_ref: str, count: int = 1) -> dict[str, Any]:
        raise AccountFeatureNotSupported(self.shop_id, "add_to_cart")

    async def view_cart(self) -> dict[str, Any]:
        raise AccountFeatureNotSupported(self.shop_id, "view_cart")

    async def clear_cart(self) -> dict[str, Any]:
        raise AccountFeatureNotSupported(self.shop_id, "clear_cart")

    async def add_to_watchlist(self, shop_ref: str) -> dict[str, Any]:
        raise AccountFeatureNotSupported(self.shop_id, "add_to_watchlist")
