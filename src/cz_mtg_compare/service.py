"""Transport-agnostic service layer.

All tool logic lives here. The MCP server (``server.py``) and any future
transport (FastAPI, hosted MCP, CLI) construct a ``CardCompareService`` and
forward calls. Keeping this module free of MCP/HTTP imports lets the same
implementation power multiple delivery surfaces without coupling.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from typing import Any

from .adapters.base import AccountFeatureNotSupported
from .aggregator import Aggregator
from .credentials import has_credentials
from .models import Condition, Offer, SearchQuery, SearchResult, ShopId, ShopStatus
from .name_match import offer_matches
from .optimizer import (
    DecklistOptimization,
    DecklistOptimizer,
    ProgressCallback,
    ResolvedName,
    Strategy,
)
from .scryfall import CardInfo, ScryfallClient


log = logging.getLogger(__name__)

# Scryfall layouts whose shops list the card under the front-face name only.
# Split and aftermath cards are listed under the full "A // B" name.
FRONT_FACE_LAYOUTS = frozenset(
    {"transform", "modal_dfc", "double_faced_token", "reversible_card", "flip", "adventure"}
)
SCRYFALL_LOOKUP_TIMEOUT_S = 5.0
# Bulk name resolution: how many collection misses get a per-name exact lookup
# (the rest are searched as typed), and the cap on the whole resolution.
DECKLIST_RESOLVE_FALLBACK_BUDGET = 25
MAX_CARD_NAME_LENGTH = 120  # SearchQuery.name limit; longer names are never sent to Scryfall
DECKLIST_RESOLVE_TIMEOUT_S = 45.0
FACE_SEPARATOR = " // "


def shop_listed_name(card: CardInfo) -> str:
    """The name shops list the card under: the front face for double-faced,
    adventure and flip cards, the full "A // B" name otherwise."""
    if card.layout in FRONT_FACE_LAYOUTS and FACE_SEPARATOR in card.name:
        return card.name.split(FACE_SEPARATOR, 1)[0].strip()
    return card.name


class CardCompareService:
    def __init__(
        self,
        aggregator: Aggregator | None = None,
        optimizer: DecklistOptimizer | None = None,
        scryfall: ScryfallClient | None = None,
    ) -> None:
        self.aggregator = aggregator or Aggregator()
        self.optimizer = optimizer or DecklistOptimizer(self.aggregator)
        self.scryfall = scryfall or ScryfallClient()

    async def search_card(
        self,
        name: str,
        edition: str | None = None,
        in_stock_only: bool = True,
        shops: list[ShopId] | None = None,
        exclude_shops: list[ShopId] | None = None,
        include_non_playable: bool = False,
    ) -> list[Offer]:
        # An explicit empty list historically meant "all shops" on this path.
        result = await self.compare_card(
            name,
            edition=edition,
            in_stock_only=in_stock_only,
            shops=shops or None,
            exclude_shops=exclude_shops,
            include_non_playable=include_non_playable,
        )
        return result.offers

    async def compare_card(
        self,
        name: str,
        edition: str | None = None,
        in_stock_only: bool = True,
        shops: list[ShopId] | None = None,
        exclude_shops: list[ShopId] | None = None,
        include_non_playable: bool = False,
    ) -> SearchResult:
        """Return offers plus query-scoped per-shop status for web clients.

        When ``name`` is an exact Scryfall card name, offers whose shop name is
        not that card (or a printed name of it) are dropped and the per-shop
        counts and overall status recomputed; otherwise nothing is filtered.
        """
        query = SearchQuery(
            name=name,
            edition=edition,
            in_stock_only=in_stock_only,
            include_non_playable=include_non_playable,
        )
        resolving = asyncio.ensure_future(self._resolve_exact(name))
        targets_task: asyncio.Future[list[str] | None] | None = None
        try:
            extra_names: list[str] = []
            if FACE_SEPARATOR in name:
                card = await resolving
                if card is not None and card.layout in FRONT_FACE_LAYOUTS:
                    front = name.split(FACE_SEPARATOR, 1)[0].strip()
                    extra_names = [front] if front else []
            # Scryfall name lookups run alongside the shop searches.
            targets_task = asyncio.ensure_future(self._name_targets(resolving))
            result = await self.aggregator.search_with_status(
                query,
                shops=shops,
                exclude_shops=exclude_shops,
                extra_names=extra_names,
            )
            targets = await targets_task
        finally:
            resolving.cancel()
            if targets_task is not None:
                targets_task.cancel()
        return result if targets is None else _filter_by_name(result, targets)

    async def _resolve_exact(self, name: str) -> CardInfo | None:
        """Exact Scryfall lookup bounded by ``SCRYFALL_LOOKUP_TIMEOUT_S``; ``None`` on failure."""
        try:
            return await asyncio.wait_for(
                self.scryfall.resolve(name, exact=True), SCRYFALL_LOOKUP_TIMEOUT_S
            )
        except Exception as exc:
            log.warning("scryfall exact lookup failed, offers not name-filtered: %s", type(exc).__name__)
            return None

    async def _name_targets(self, resolving: asyncio.Future[CardInfo | None]) -> list[str] | None:
        """Names an offer may carry for the resolved card, or ``None`` to skip filtering."""
        return await self._card_targets(await resolving)

    async def _card_targets(self, card: CardInfo | None) -> list[str] | None:
        if card is None or not card.name:
            return None
        targets = {card.name, *card.printed_names.values()}
        if card.layout in FRONT_FACE_LAYOUTS and FACE_SEPARATOR in card.name:
            targets.add(card.name.split(FACE_SEPARATOR, 1)[0].strip())
        try:
            targets |= await self.scryfall.printed_names(card.name)
        except Exception as exc:
            log.warning("scryfall printed-names lookup failed, using English names only: %s", type(exc).__name__)
        return sorted(targets)

    async def _resolve_decklist_names(self, names: list[str]) -> dict[str, ResolvedName]:
        """Resolve decklist names for the bulk search (exact only, never fuzzy).

        One Scryfall collection request, then a per-name exact lookup for the
        first ``DECKLIST_RESOLVE_FALLBACK_BUDGET`` misses. Result is keyed by
        lowercased name; names Scryfall does not know (or any failure) are
        absent and get searched as typed, unfiltered.
        """
        lookups = [n for n in names if len(n) <= MAX_CARD_NAME_LENGTH]

        async def resolve() -> dict[str, ResolvedName]:
            try:
                cards = dict(await self.scryfall.exact_many(lookups))
                collection_ok = True
            except Exception as exc:
                log.warning("scryfall collection lookup failed, bulk names not resolved: %s", type(exc).__name__)
                cards, collection_ok = {}, False
            if collection_ok:
                misses = [n for n in lookups if n.lower() not in cards][:DECKLIST_RESOLVE_FALLBACK_BUDGET]
                found = await asyncio.gather(*(self._resolve_exact(n) for n in misses))
                cards.update({n.lower(): c for n, c in zip(misses, found) if c is not None})

            async def one(key: str, card: CardInfo) -> tuple[str, ResolvedName] | None:
                targets = await self._card_targets(card)
                if targets is None:
                    return None
                return key, ResolvedName(search_name=shop_listed_name(card), targets=targets)

            pairs = await asyncio.gather(*(one(k, c) for k, c in cards.items()))
            return dict(p for p in pairs if p is not None)

        try:
            return await asyncio.wait_for(resolve(), DECKLIST_RESOLVE_TIMEOUT_S)
        except Exception as exc:
            log.warning("decklist name resolution failed, searching names as typed: %s", type(exc).__name__)
            return {}

    def list_shops(self) -> list[ShopStatus]:
        return self.aggregator.status()

    async def lookup_card(self, name: str, exact: bool = False) -> CardInfo | None:
        return await self.scryfall.resolve(name, exact=exact)

    async def optimize_decklist(
        self,
        decklist: str,
        in_stock_only: bool = True,
        include_non_playable: bool = False,
        shops: list[ShopId] | None = None,
        exclude_shops: list[ShopId] | None = None,
        strategy: Strategy = "cheapest",
        on_progress: ProgressCallback | None = None,
        min_condition: Condition | None = None,
    ) -> DecklistOptimization:
        return await self.optimizer.optimize(
            decklist,
            in_stock_only=in_stock_only,
            include_non_playable=include_non_playable,
            shops=shops,
            exclude_shops=exclude_shops,
            strategy=strategy,
            on_progress=on_progress,
            min_condition=min_condition,
            resolve_names=self._resolve_decklist_names,
        )

    def shop_account_capabilities(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for adapter in self.aggregator.adapters:
            out.append(
                {
                    "shop": adapter.shop_id,
                    "supports_login": adapter.supports_login,
                    "supports_cart": adapter.supports_cart,
                    "supports_watchlist": adapter.supports_watchlist,
                    "credentials_configured": has_credentials(adapter.shop_id),
                }
            )
        return out

    async def shop_login(self, shop: ShopId) -> dict[str, Any]:
        adapter = self._require_adapter(shop)
        require_login(adapter)
        await adapter.login()
        return {"shop": shop, "ok": True}

    async def add_to_cart(self, shop: ShopId, shop_ref: str, count: int = 1) -> dict[str, Any]:
        adapter = self._require_adapter(shop)
        require_capability(adapter, "cart")
        return await adapter.add_to_cart(shop_ref, count=count)

    async def view_cart(self, shop: ShopId) -> dict[str, Any]:
        adapter = self._require_adapter(shop)
        require_capability(adapter, "cart")
        return await adapter.view_cart()

    async def clear_cart(self, shop: ShopId) -> dict[str, Any]:
        adapter = self._require_adapter(shop)
        require_capability(adapter, "cart")
        return await adapter.clear_cart()

    async def add_to_watchlist(self, shop: ShopId, shop_ref: str) -> dict[str, Any]:
        adapter = self._require_adapter(shop)
        require_capability(adapter, "watchlist")
        return await adapter.add_to_watchlist(shop_ref)

    def _require_adapter(self, shop: ShopId):
        adapter = self.aggregator.get_adapter(shop)
        if adapter is None:
            raise ValueError(
                f"shop '{shop}' is not enabled "
                "(check `list_shops`; the shop may be disabled via CZ_MTG_DISABLED_SHOPS)"
            )
        return adapter


def _filter_by_name(result: SearchResult, targets: list[str]) -> SearchResult:
    """Drop offers whose name is not a target; recompute counts and overall status.

    Per-shop ``status`` only knows success/error, so a shop emptied by the
    filter stays ``success`` with ``offer_count`` 0 (as for a shop with no
    hits). Only an overall ``success`` can degrade, to ``no_results``.
    """
    offers = [o for o in result.offers if offer_matches(o.card_name, targets)]
    counts = Counter(o.shop for o in offers)
    shops = [
        s if s.status == "error" else s.model_copy(update={"offer_count": counts[s.shop]})
        for s in result.shops
    ]
    status = result.status
    if status == "success" and not offers:
        status = "no_results"
    return result.model_copy(update={"offers": offers, "shops": shops, "status": status})


def require_capability(adapter, feature: str) -> None:
    """Refuse a cart/watchlist call when the adapter's capability flag is False,
    even if the underlying method happens to be implemented. The flag is the
    source of truth for what's exposed at the transport layer.
    """
    flag = f"supports_{feature}"
    if not getattr(adapter, flag, False):
        raise AccountFeatureNotSupported(adapter.shop_id, feature)


def require_login(adapter) -> None:
    if not getattr(adapter, "supports_login", False):
        raise AccountFeatureNotSupported(adapter.shop_id, "login")


default_service = CardCompareService()
