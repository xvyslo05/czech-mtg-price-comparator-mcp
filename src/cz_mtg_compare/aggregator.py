from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from time import perf_counter

from .adapters import ShopAdapter, build_default_adapters
from .cache import TTLCache
from .filters import filter_playable
from .models import (
    Offer,
    SearchError,
    SearchQuery,
    SearchResult,
    ShopId,
    ShopSearchResult,
    ShopStatus,
)

log = logging.getLogger(__name__)

PER_SHOP_TIMEOUT_S = 20.0
CACHE_TTL_S = 600.0  # 10 min
CACHE_MAX_ENTRIES = 5000


class Aggregator:
    def __init__(self, adapters: Iterable[ShopAdapter] | None = None) -> None:
        self._adapters: list[ShopAdapter] = list(adapters) if adapters is not None else build_default_adapters()
        self._cache: TTLCache[list[Offer]] = TTLCache(CACHE_TTL_S, max_entries=CACHE_MAX_ENTRIES)
        self._last_status: dict[ShopId, ShopStatus] = {
            a.shop_id: ShopStatus(shop=a.shop_id, ok=True) for a in self._adapters
        }

    @property
    def shop_ids(self) -> list[ShopId]:
        return [a.shop_id for a in self._adapters]

    @property
    def adapters(self) -> list[ShopAdapter]:
        return list(self._adapters)

    def get_adapter(self, shop_id: str) -> ShopAdapter | None:
        for adapter in self._adapters:
            if adapter.shop_id == shop_id:
                return adapter
        return None

    async def search(
        self,
        query: SearchQuery,
        shops: Iterable[ShopId] | None = None,
        exclude_shops: Iterable[ShopId] | None = None,
        extra_names: Iterable[str] = (),
    ) -> list[Offer]:
        # Preserve the established list-search contract: historically an
        # explicit empty list was treated like None and searched all shops.
        selected = list(shops) if shops is not None else None
        if selected == []:
            selected = None
        result = await self.search_with_status(
            query, shops=selected, exclude_shops=exclude_shops, extra_names=extra_names
        )
        return result.offers

    async def search_with_status(
        self,
        query: SearchQuery,
        shops: Iterable[ShopId] | None = None,
        exclude_shops: Iterable[ShopId] | None = None,
        extra_names: Iterable[str] = (),
    ) -> SearchResult:
        """Search selected shops and return query-scoped status from this call.

        Unlike :meth:`search`, an explicit empty ``shops`` iterable selects no
        shops. ``None`` selects all configured shops. Status objects are built
        from each task's own result, never by reading the mutable last-status
        snapshot after concurrent requests have finished.

        ``extra_names`` are additional card names (e.g. a double-faced card's
        front face) queried alongside ``query.name``. Each name is a separate,
        independently cached sub-query per shop; a shop's offers are merged and
        de-duplicated and it still yields exactly one status row. A shop is
        ``error`` only if every one of its sub-queries failed. ``query`` (and
        so the echoed name) is left untouched.
        """
        started = perf_counter()
        target_ids = set(shops) if shops is not None else None
        deny_ids = set(exclude_shops) if exclude_shops is not None else set()
        adapters = [
            a for a in self._adapters
            if (target_ids is None or a.shop_id in target_ids)
            and a.shop_id not in deny_ids
        ]

        if not adapters:
            return SearchResult(
                query=query,
                status="no_shops",
                offers=[],
                shops=[],
                duration_ms=elapsed_ms(started),
            )

        queries = [query]
        for extra in extra_names:
            if extra.lower().strip() not in {q.name.lower().strip() for q in queries}:
                queries.append(query.model_copy(update={"name": extra}))
        flat = await asyncio.gather(
            *(self._search_one_with_status(adapter, q) for adapter in adapters for q in queries)
        )
        n = len(queries)
        responses = [
            _merge_responses(flat[i * n : (i + 1) * n]) for i in range(len(adapters))
        ]
        offers: list[Offer] = []
        shop_results: list[ShopSearchResult] = []
        for adapter, shop_result, shop_offers, raw_count, legacy_error in responses:
            shop_results.append(shop_result)
            if shop_result.status == "error":
                self._last_status[adapter.shop_id] = ShopStatus(
                    shop=adapter.shop_id,
                    ok=False,
                    last_error=legacy_error,
                )
                continue
            self._last_status[adapter.shop_id] = ShopStatus(
                shop=adapter.shop_id, ok=True, last_offer_count=raw_count
            )
            offers.extend(shop_offers)

        offers.sort(key=lambda offer: (offer.price_czk, offer.shop))
        failures = sum(result.status == "error" for result in shop_results)
        if failures == len(shop_results):
            outcome = "failed"
        elif failures:
            outcome = "partial"
        elif offers:
            outcome = "success"
        else:
            outcome = "no_results"

        return SearchResult(
            query=query,
            status=outcome,
            offers=offers,
            shops=shop_results,
            duration_ms=elapsed_ms(started),
        )

    async def _search_one_with_status(
        self, adapter: ShopAdapter, query: SearchQuery
    ) -> tuple[ShopAdapter, ShopSearchResult, list[Offer], int, str | None]:
        started = perf_counter()
        try:
            raw_offers = await self._run_one(adapter, query)
        except asyncio.TimeoutError:
            log.warning("adapter %s timed out", adapter.shop_id)
            status = ShopSearchResult(
                shop=adapter.shop_id,
                status="error",
                offer_count=0,
                duration_ms=elapsed_ms(started),
                error=SearchError(code="timeout", message="Shop request timed out"),
            )
            return adapter, status, [], 0, "Timeout: Shop request timed out"
        except Exception as exc:
            # Keep exception detail in local logs only. Adapter exceptions may
            # contain URLs, response snippets, or credentials.
            log.warning("adapter %s failed: %s", adapter.shop_id, type(exc).__name__)
            status = ShopSearchResult(
                shop=adapter.shop_id,
                status="error",
                offer_count=0,
                duration_ms=elapsed_ms(started),
                error=SearchError(code="adapter_error", message="Shop request failed"),
            )
            return adapter, status, [], 0, type(exc).__name__

        raw_count = len(raw_offers)
        visible_offers = raw_offers if query.include_non_playable else filter_playable(raw_offers)
        status = ShopSearchResult(
            shop=adapter.shop_id,
            status="success",
            offer_count=len(visible_offers),
            duration_ms=elapsed_ms(started),
        )
        return adapter, status, visible_offers, raw_count, None

    async def _run_one(self, adapter: ShopAdapter, query: SearchQuery) -> list[Offer]:
        key = f"{adapter.shop_id}|{query.name.lower().strip()}|{(query.edition or '').lower().strip()}|{int(query.in_stock_only)}"

        async def fetch() -> list[Offer]:
            return await asyncio.wait_for(adapter.search(query), timeout=PER_SHOP_TIMEOUT_S)

        return await self._cache.get_or_compute(key, fetch)

    def status(self) -> list[ShopStatus]:
        return [self._last_status[a.shop_id] for a in self._adapters]


def elapsed_ms(started: float) -> int:
    return max(0, round((perf_counter() - started) * 1000))


def _merge_responses(
    parts: list[tuple[ShopAdapter, ShopSearchResult, list[Offer], int, str | None]],
) -> tuple[ShopAdapter, ShopSearchResult, list[Offer], int, str | None]:
    """Fold one shop's sub-query responses into a single response."""
    if len(parts) == 1:
        return parts[0]
    adapter = parts[0][0]
    ok = [p for p in parts if p[1].status == "success"]
    if not ok:
        first = parts[0]
        return first[0], first[1].model_copy(
            update={"duration_ms": max(p[1].duration_ms for p in parts)}
        ), [], 0, first[4]
    seen: set[tuple] = set()
    offers: list[Offer] = []
    for _, _, part_offers, _, _ in ok:
        for offer in part_offers:
            key = (
                offer.shop, offer.url, offer.shop_ref, offer.edition, offer.set_code,
                offer.condition, offer.language, offer.foil, offer.price_czk,
            )
            if key not in seen:
                seen.add(key)
                offers.append(offer)
    status = ShopSearchResult(
        shop=adapter.shop_id,
        status="success",
        offer_count=len(offers),
        duration_ms=max(p[1].duration_ms for p in parts),
    )
    return adapter, status, offers, sum(p[3] for p in ok), None
