from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from time import perf_counter
from urllib.parse import urlsplit

import httpx

from .adapters import ShopAdapter, build_default_adapters
from .adapters.base import PartialMarker, partial_marker
from .cache import TTLCache
from .filters import filter_playable
from .http_client import is_same_site, pause_recorded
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
# A result the adapter's soft deadline cut short is cached only briefly.
PARTIAL_CACHE_TTL_S = 60.0
CACHE_MAX_ENTRIES = 5000

# Per-shop circuit breaker: after this many consecutive failed searches a shop
# is skipped for the cooldown, then a single trial request probes it again.
DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_COOLDOWN_S = 900.0  # 15 min
# Failures within this window of the previously counted one (one wave of
# concurrent searches) count once toward the threshold.
BREAKER_BURST_WINDOW_S = 5.0
FAILURE_THRESHOLD_ENV = "CZ_MTG_SHOP_FAILURE_THRESHOLD"
COOLDOWN_ENV = "CZ_MTG_SHOP_COOLDOWN_S"


def _failure_threshold() -> int:
    raw = os.environ.get(FAILURE_THRESHOLD_ENV)
    if raw is None:
        return DEFAULT_FAILURE_THRESHOLD
    try:
        value = int(raw)
        if value < 1:
            raise ValueError
        return value
    except ValueError as exc:
        raise ValueError(f"{FAILURE_THRESHOLD_ENV} must be a positive integer") from exc


def _cooldown_s() -> float:
    raw = os.environ.get(COOLDOWN_ENV)
    if raw is None:
        return DEFAULT_COOLDOWN_S
    try:
        value = float(raw)
        if not value > 0 or value == float("inf"):
            raise ValueError
        return value
    except ValueError as exc:
        raise ValueError(f"{COOLDOWN_ENV} must be a positive number") from exc


def _is_shop_fault(exc: BaseException) -> bool:
    """True if ``exc`` shows the shop itself is unhealthy.

    Only transport failures (connect/read timeouts, protocol errors) and HTTP
    5xx/429 count. Other 4xx, parse errors and our own outer timeout depend on
    the query or on our load, so they must not open the breaker for everyone.
    The ``__cause__``/``__context__`` chain is walked because adapters may wrap
    httpx errors.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.TransportError):
            return True
        if isinstance(current, httpx.HTTPStatusError):
            code = current.response.status_code
            return code >= 500 or code == 429
        current = current.__cause__ or current.__context__
    return False


def _is_paused_429(exc: BaseException) -> bool:
    """True if ``exc`` is an HTTP 429 whose host got a Retry-After pause in
    http_client: the pause throttles that host, so it is not a shop fault."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.HTTPStatusError):
            return current.response.status_code == 429 and pause_recorded(
                current.request.url.host
            )
        current = current.__cause__ or current.__context__
    return False


@dataclass
class _Breaker:
    failures: int = 0
    last_counted_at: float | None = None
    opened_at: float | None = None
    trial_in_flight: bool = False


class Aggregator:
    def __init__(
        self,
        adapters: Iterable[ShopAdapter] | None = None,
        *,
        failure_threshold: int | None = None,
        cooldown_s: float | None = None,
        time_func: Callable[[], float] = time.monotonic,
    ) -> None:
        self._failure_threshold = failure_threshold if failure_threshold is not None else _failure_threshold()
        self._cooldown_s = cooldown_s if cooldown_s is not None else _cooldown_s()
        self._time = time_func
        self._adapters: list[ShopAdapter] = list(adapters) if adapters is not None else build_default_adapters()
        self._cache: TTLCache[list[Offer]] = TTLCache(CACHE_TTL_S, max_entries=CACHE_MAX_ENTRIES)
        self._last_status: dict[ShopId, ShopStatus] = {
            a.shop_id: ShopStatus(shop=a.shop_id, ok=True) for a in self._adapters
        }
        self._breakers: dict[ShopId, _Breaker] = {a.shop_id: _Breaker() for a in self._adapters}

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
        *,
        cache_only: Iterable[ShopId] = (),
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
        ``error`` if every one of its sub-queries failed, or if some failed and
        the merged result is empty (a failed part is not shown as "no hits");
        with offers from the other parts it is ``success``. ``query`` (and
        so the echoed name) is left untouched.

        ``cache_only`` shops are answered from the cache when every sub-query
        is cached, and otherwise not asked at all: they get an ``error`` row
        with code ``timeout`` (the decklist optimizer passes shops that timed
        out repeatedly in the same list). The breaker is not touched.
        """
        started = perf_counter()
        target_ids = set(shops) if shops is not None else None
        deny_ids = set(exclude_shops) if exclude_shops is not None else set()
        cache_only_ids = set(cache_only)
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
        responses = await asyncio.gather(
            *(
                self._search_shop(adapter, queries, cache_only=adapter.shop_id in cache_only_ids)
                for adapter in adapters
            )
        )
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
        # Shops skipped by the breaker are listed but do not make the search
        # "partial"; status is computed over the shops actually queried.
        queried = [r for r in shop_results if not (r.error and r.error.code == "unavailable")]
        failures = sum(result.status == "error" for result in queried)
        if failures == len(queried):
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

    def _admit(self, shop_id: ShopId) -> str:
        """Return "pass" (closed), "trial" (this request is the half-open trial) or "skip"."""
        breaker = self._breakers[shop_id]
        if breaker.opened_at is None:
            return "pass"
        if self._time() - breaker.opened_at < self._cooldown_s or breaker.trial_in_flight:
            return "skip"
        breaker.trial_in_flight = True
        return "trial"

    def _record(self, shop_id: ShopId, outcome: str, is_trial: bool) -> None:
        """Apply a fetched outcome ("success", "fault" or "neutral") to the breaker."""
        breaker = self._breakers[shop_id]
        if is_trial:
            breaker.trial_in_flight = False
        elif breaker.opened_at is not None:
            return  # late result from a request admitted before the breaker opened
        if outcome == "neutral":
            return
        if outcome == "success":
            breaker.failures = 0
            breaker.last_counted_at = None
            breaker.opened_at = None
            return
        now = self._time()
        if (
            breaker.opened_at is None
            and breaker.last_counted_at is not None
            and now - breaker.last_counted_at < BREAKER_BURST_WINDOW_S
        ):
            return  # same burst as the failure already counted
        breaker.last_counted_at = now
        breaker.failures += 1
        if breaker.opened_at is not None or breaker.failures >= self._failure_threshold:
            if breaker.opened_at is None:
                log.warning("shop %s unavailable: circuit open", shop_id)
            breaker.opened_at = self._time()

    async def _search_shop(
        self, adapter: ShopAdapter, queries: list[SearchQuery], *, cache_only: bool = False
    ) -> tuple[ShopAdapter, ShopSearchResult, list[Offer], int, str | None]:
        """One logical shop search (all sub-queries) = one breaker outcome.

        Cache hits never touch the breaker: if every sub-query is cached they
        are served even while open. Otherwise the outcome is folded from the
        sub-queries actually fetched: any success -> success, else any shop
        fault -> failure, else neutral (neither counts nor resets).
        """
        outcomes: list[str] = []
        mode = "pass"
        if not all(self._cache.get(self._cache_key(adapter, q)) is not None for q in queries):
            if cache_only:
                status = ShopSearchResult(
                    shop=adapter.shop_id,
                    status="error",
                    offer_count=0,
                    duration_ms=0,
                    error=SearchError(code="timeout", message="Shop skipped after repeated timeouts"),
                )
                return adapter, status, [], 0, "Timeout: Shop skipped after repeated timeouts"
            mode = self._admit(adapter.shop_id)
            if mode == "skip":
                status = ShopSearchResult(
                    shop=adapter.shop_id,
                    status="error",
                    offer_count=0,
                    duration_ms=0,
                    error=SearchError(code="unavailable", message="Shop temporarily unavailable"),
                )
                return adapter, status, [], 0, "Unavailable: Shop temporarily unavailable"
        is_trial = mode == "trial"
        try:
            parts = await asyncio.gather(
                *(self._search_one_with_status(adapter, q, outcomes) for q in queries)
            )
        except BaseException:
            # e.g. cancellation: release the trial without counting it.
            if is_trial:
                self._breakers[adapter.shop_id].trial_in_flight = False
            raise
        merged = _merge_responses(list(parts))
        fetched = [o for o in outcomes if o != "cached"]
        if merged[1].status == "error":
            # What is reported (every sub-query failed, or one failed and the
            # rest found nothing) is what the breaker records.
            outcome = "fault" if "fault" in fetched else "neutral"
        elif "success" in fetched:
            outcome = "success"
        elif "fault" in fetched:
            outcome = "fault"
        else:
            outcome = "neutral"
        if fetched or is_trial:
            self._record(adapter.shop_id, outcome, is_trial)
        return merged

    async def _search_one_with_status(
        self, adapter: ShopAdapter, query: SearchQuery, outcomes: list[str] | None = None
    ) -> tuple[ShopAdapter, ShopSearchResult, list[Offer], int, str | None]:
        started = perf_counter()
        # Breaker outcome of this sub-query: "cached", "success", "fault" or "neutral".
        outcome = "neutral"
        try:
            raw_offers, cached = await self._run_one(adapter, query)
            outcome = "cached" if cached else "success"
        except TimeoutError:
            log.warning("adapter %s timed out", adapter.shop_id)
            status = ShopSearchResult(
                shop=adapter.shop_id,
                status="error",
                offer_count=0,
                duration_ms=elapsed_ms(started),
                error=SearchError(code="timeout", message="Shop request timed out"),
            )
            return adapter, status, [], 0, "Timeout: Shop request timed out"
        except Exception as exc:  # noqa: BLE001 - adapters must never crash a search
            if _is_shop_fault(exc) and not _is_paused_429(exc):
                outcome = "fault"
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
        finally:
            if outcomes is not None:
                outcomes.append(outcome)

        raw_offers = _sanitize_offers(adapter, raw_offers)
        raw_count = len(raw_offers)
        visible_offers = raw_offers if query.include_non_playable else filter_playable(raw_offers)
        status = ShopSearchResult(
            shop=adapter.shop_id,
            status="success",
            offer_count=len(visible_offers),
            duration_ms=elapsed_ms(started),
        )
        return adapter, status, visible_offers, raw_count, None

    @staticmethod
    def _cache_key(adapter: ShopAdapter, query: SearchQuery) -> str:
        return f"{adapter.shop_id}|{query.name.lower().strip()}|{(query.edition or '').lower().strip()}|{int(query.in_stock_only)}|{int(query.include_non_playable)}"

    async def _run_one(self, adapter: ShopAdapter, query: SearchQuery) -> tuple[list[Offer], bool]:
        """Return the shop's offers and whether they came from the cache."""
        fetched = False
        marker = PartialMarker()

        async def fetch() -> list[Offer]:
            nonlocal fetched
            fetched = True
            token = partial_marker.set(marker)
            try:
                return await asyncio.wait_for(adapter.search(query), timeout=PER_SHOP_TIMEOUT_S)
            finally:
                partial_marker.reset(token)

        offers = await self._cache.get_or_compute(
            self._cache_key(adapter, query),
            fetch,
            lambda: PARTIAL_CACHE_TTL_S if marker.partial else None,
        )
        return offers, not fetched

    def status(self) -> list[ShopStatus]:
        return [self._last_status[a.shop_id] for a in self._adapters]


def _sanitize_offers(adapter: ShopAdapter, offers: list[Offer]) -> list[Offer]:
    """Drop offers no result should show: a price of zero or less, or a link
    that is not on the shop's own site (``adapter.base_url`` host or a
    subdomain; ``https`` only). Applied after every adapter call (cached or
    not), so search, compare and the optimizer are all covered."""
    allowed = urlsplit(getattr(adapter, "base_url", "") or "").hostname or ""
    kept: list[Offer] = []
    no_price = off_site = 0
    for offer in offers:
        if offer.price_czk <= 0:
            no_price += 1
        elif not is_same_site(offer.url, allowed):
            off_site += 1
        else:
            kept.append(offer)
    if no_price:
        log.debug("adapter %s: dropped %d offers with a price of zero or less", adapter.shop_id, no_price)
    if off_site:
        # A warning, not debug: a shop that starts linking elsewhere (or over
        # plain http) would otherwise lose all its offers without a trace.
        log.warning("adapter %s: dropped %d offers linking off-site (not https on %s)", adapter.shop_id, off_site, allowed)
    return kept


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
    failed = [p for p in parts if p[1].status != "success"]
    duration_ms = max(p[1].duration_ms for p in parts)
    offer_total = sum(len(p[2]) for p in ok)
    if not ok or (failed and not offer_total):
        # Every sub-query failed, or some failed and the others found nothing:
        # the empty result would hide the failure, so report the shop as error.
        first = failed[0]
        return first[0], first[1].model_copy(update={"duration_ms": duration_ms}), [], 0, first[4]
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
        duration_ms=duration_ms,
    )
    return adapter, status, offers, sum(p[3] for p in ok), None
