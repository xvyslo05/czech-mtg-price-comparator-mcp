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
from .http_client import HostPaused, describe_error, is_same_site, pause_recorded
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

# Message of an ``adapter_error`` that was an ``httpx.ReadTimeout`` (a slow shop
# or a stalled network); the optimizer tells it from other errors by this.
READ_TIMEOUT_MESSAGE = "Shop did not answer in time"

PER_SHOP_TIMEOUT_S = 20.0
# A request that finds the half-open trial in flight waits at most this long
# (in total) for it to finish before it is skipped as unavailable.
TRIAL_WAIT_S = PER_SHOP_TIMEOUT_S
CACHE_TTL_S = 600.0  # 10 min
# A result the adapter's soft deadline cut short is cached only briefly.
PARTIAL_CACHE_TTL_S = 60.0
CACHE_MAX_ENTRIES = 5000
# How long a failed trial with an unconfirmed card name keeps an open breaker
# closed to others: the failure may be the query's doing, so not the full cooldown.
UNCONFIRMED_TRIAL_COOLDOWN_S = 60.0
# Offers held by the result cache over all entries (bounds its memory).
CACHE_MAX_OFFERS = 100_000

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
    http_client. Not used: such a 429 counts as a shop fault like any other."""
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


def _is_transport_fault(exc: BaseException) -> bool:
    """True if ``exc`` is a transport failure (no HTTP response was received)
    rather than an HTTP status; same chain walk as :func:`_is_shop_fault`."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.TransportError):
            return True
        if isinstance(current, httpx.HTTPStatusError):
            return False
        current = current.__cause__ or current.__context__
    return False


def _got_http_response(exc: BaseException) -> bool:
    """True if the chain of ``exc`` holds an HTTP status error: a response was
    received, whatever its status, so the network between us and the shop works."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.HTTPStatusError):
            return True
        current = current.__cause__ or current.__context__
    return False


@dataclass
class _Breaker:
    failures: int = 0
    last_counted_at: float | None = None
    opened_at: float | None = None
    trial_in_flight: bool = False
    # Set when the current trial ends or the breaker closes; requests that
    # found the trial in flight wait on it. Every trial gets its own event.
    trial_event: asyncio.Event | None = None

    def release_trial(self) -> None:
        """Clear the trial flag and wake the waiters."""
        self.trial_in_flight = False
        self.wake()

    def wake(self) -> None:
        if self.trial_event is not None:
            self.trial_event.set()


class _Round:
    """The shops of one ``search_with_status`` call. A shop that must decide
    whether its transport fault is a local outage waits here until every other
    shop of the call has finished fetching or left the round (a shop that waits
    for another search's half-open trial leaves before it fetches; see
    ``_search_shop``)."""

    def __init__(self, pending: int) -> None:
        self.pending = pending
        self.fetched = asyncio.Event()

    def done(self) -> None:
        self.pending -= 1
        if self.pending <= 0:
            self.fetched.set()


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
        self._cache: TTLCache[list[Offer]] = TTLCache(
            CACHE_TTL_S, max_entries=CACHE_MAX_ENTRIES, max_weight=CACHE_MAX_OFFERS, weigh=len
        )
        self._last_status: dict[ShopId, ShopStatus] = {
            a.shop_id: ShopStatus(shop=a.shop_id, ok=True) for a in self._adapters
        }
        self._breakers: dict[ShopId, _Breaker] = {a.shop_id: _Breaker() for a in self._adapters}
        # When any shop last gave an HTTP answer (any status). Without one since
        # a request was sent, transport faults point at our own network.
        self._last_answer_at: float | None = None
        # End of the 429 pause that last held back a request to the shop.
        self._paused_until: dict[ShopId, float] = {}

    def pause_remaining(self, shop_id: ShopId) -> float:
        """Seconds left of the 429 pause that last held back a request to the shop."""
        return max(0.0, self._paused_until.get(shop_id, 0.0) - self._time())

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
        count_faults: bool = True,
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

        ``count_faults=False`` (the name is not a confirmed card name) keeps
        failures of this search from counting toward a breaker; successes count.
        As the trial of an open breaker such a failure only keeps it open for
        ``UNCONFIRMED_TRIAL_COOLDOWN_S``.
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
        several_shops = len(adapters) >= 2
        shop_round = _Round(len(adapters)) if several_shops else None
        responses = await asyncio.gather(
            *(
                self._search_shop(
                    adapter,
                    queries,
                    cache_only=adapter.shop_id in cache_only_ids,
                    several_shops=several_shops,
                    shop_round=shop_round,
                    count_faults=count_faults,
                )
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
        """Return "pass" (closed), "trial" (this request is the half-open trial),
        "wait" (a trial is in flight; wait on ``trial_event``) or "skip"."""
        breaker = self._breakers[shop_id]
        if breaker.opened_at is None:
            return "pass"
        if self._time() - breaker.opened_at < self._cooldown_s:
            return "skip"
        if breaker.trial_in_flight:
            return "wait"
        breaker.trial_in_flight = True
        breaker.trial_event = asyncio.Event()
        return "trial"

    def _record(self, shop_id: ShopId, outcome: str, is_trial: bool) -> None:
        """Apply a fetched outcome ("success", "fault" or "neutral") to the breaker."""
        breaker = self._breakers[shop_id]
        if is_trial:
            breaker.release_trial()
        elif breaker.opened_at is not None and outcome != "success":
            return  # late result from a request admitted before the breaker opened
        # A late success of a non-trial request closes an open breaker below.
        if outcome == "neutral":
            return
        if outcome == "success":
            breaker.failures = 0
            breaker.last_counted_at = None
            breaker.opened_at = None
            breaker.wake()
            if breaker.trial_in_flight:
                # The old trial is still running: later waiters must wait for
                # its end, not on the event that was just set for the others.
                breaker.trial_event = asyncio.Event()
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

    async def _wait_for_trial(self, shop_id: ShopId) -> str:
        """Wait while another request is the half-open trial; return the new
        admission ("pass", "trial" or "skip"). Gives up after TRIAL_WAIT_S."""
        breaker = self._breakers[shop_id]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TRIAL_WAIT_S
        mode = "wait"
        while mode == "wait":
            event = breaker.trial_event  # this trial's, never a newer one's
            assert event is not None
            try:
                await asyncio.wait_for(event.wait(), timeout=max(0.0, deadline - loop.time()))
            except TimeoutError:
                return "skip"
            mode = self._admit(shop_id)
            if mode == "wait" and breaker.trial_event is event:
                # Woken, yet still waiting on the same already-set event: never
                # spin, let the other tasks run.
                await asyncio.sleep(0)
        return mode

    async def _search_shop(
        self,
        adapter: ShopAdapter,
        queries: list[SearchQuery],
        *,
        cache_only: bool = False,
        several_shops: bool = False,
        shop_round: _Round | None = None,
        count_faults: bool = True,
    ) -> tuple[ShopAdapter, ShopSearchResult, list[Offer], int, str | None]:
        """One logical shop search (all sub-queries) = one breaker outcome.

        Cache hits never touch the breaker: if every sub-query is cached they
        are served even while open. Otherwise the outcome is folded from the
        sub-queries actually fetched: any success -> success, else any shop
        fault -> failure, else neutral (neither counts nor resets).

        A request that finds the half-open trial in flight waits for it. A
        failure that is only transport faults while no shop answered (and
        several shops were searched) is neutral: it is our own network. That is
        decided once every shop of the same search has finished fetching
        (``shop_round``), so a fast-failing shop is not judged before its
        healthy siblings have answered.
        """
        round_done = shop_round is None

        def finish_round() -> None:
            nonlocal round_done
            if not round_done:
                round_done = True
                assert shop_round is not None
                shop_round.done()

        try:
            return await self._search_shop_in_round(
                adapter, queries, cache_only, several_shops, shop_round, finish_round, count_faults
            )
        finally:
            finish_round()

    async def _search_shop_in_round(
        self,
        adapter: ShopAdapter,
        queries: list[SearchQuery],
        cache_only: bool,
        several_shops: bool,
        shop_round: _Round | None,
        finish_round: Callable[[], None],
        count_faults: bool,
    ) -> tuple[ShopAdapter, ShopSearchResult, list[Offer], int, str | None]:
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
            if mode == "wait":
                # Leave the round before waiting on another search's trial: that
                # trial may itself be waiting for its own round, and two such
                # searches would otherwise wait on each other until TRIAL_WAIT_S.
                finish_round()
                mode = await self._wait_for_trial(adapter.shop_id)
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
        sent_at = self._time()
        try:
            parts = await asyncio.gather(
                *(self._search_one_with_status(adapter, q, outcomes) for q in queries)
            )
        except BaseException:
            # e.g. cancellation: release the trial without counting it.
            if is_trial:
                self._breakers[adapter.shop_id].release_trial()
            raise
        finish_round()  # this shop has fetched everything it will fetch
        merged = _merge_responses(list(parts))
        fetched = [o for o in outcomes if o != "cached"]
        faults = [o for o in fetched if o in ("fault", "transport_fault")]
        if merged[1].status == "error":
            # What is reported (every sub-query failed, or one failed and the
            # rest found nothing) is what the breaker records.
            outcome = "fault" if faults else "neutral"
        elif "success" in fetched:
            outcome = "success"
        elif faults:
            outcome = "fault"
        else:
            outcome = "neutral"
        unconfirmed_fault = outcome == "fault" and not count_faults
        if unconfirmed_fault:
            outcome = "neutral"  # not a confirmed card name: the failure may be the query's doing
        if (
            outcome == "fault"
            and several_shops
            and all(o == "transport_fault" for o in faults)
            and (self._last_answer_at is None or self._last_answer_at < sent_at)
        ):
            if shop_round is not None:
                try:
                    await asyncio.wait_for(
                        shop_round.fetched.wait(),
                        timeout=TRIAL_WAIT_S + PER_SHOP_TIMEOUT_S + 1,
                    )
                except TimeoutError:
                    pass  # decide with what is known
                except BaseException:
                    if is_trial:
                        self._breakers[adapter.shop_id].release_trial()
                    raise
            if self._last_answer_at is None or self._last_answer_at < sent_at:
                # Nobody answered since this request went out: more likely our
                # own network (e.g. a DNS hang) than every shop being down.
                log.info("shop %s: transport errors with no answer from any shop, treated as a local network problem", adapter.shop_id)
                outcome = "neutral"
        if fetched or is_trial:
            self._record(adapter.shop_id, outcome, is_trial)
        breaker = self._breakers[adapter.shop_id]
        if is_trial and unconfirmed_fault and breaker.opened_at is not None:
            # Without this every following request would be a trial of a dead shop.
            breaker.opened_at = self._time() - self._cooldown_s + min(self._cooldown_s, UNCONFIRMED_TRIAL_COOLDOWN_S)
        return merged

    async def _search_one_with_status(
        self, adapter: ShopAdapter, query: SearchQuery, outcomes: list[str] | None = None
    ) -> tuple[ShopAdapter, ShopSearchResult, list[Offer], int, str | None]:
        started = perf_counter()
        # Breaker outcome of this sub-query: "cached", "success", "fault",
        # "transport_fault" (a fault without any HTTP response) or "neutral".
        outcome = "neutral"
        try:
            raw_offers, cached = await self._run_one(adapter, query)
            outcome = "cached" if cached else "success"
            if not cached:
                self._last_answer_at = self._time()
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
            if _got_http_response(exc):
                self._last_answer_at = self._time()
            if _is_shop_fault(exc):
                # "transport_fault": no HTTP response at all (see _search_shop).
                outcome = "transport_fault" if _is_transport_fault(exc) else "fault"
            # Keep exception detail in local logs only. Adapter exceptions may
            # contain URLs, response snippets, or credentials.
            log.warning("adapter %s failed: %s", adapter.shop_id, describe_error(exc))
            if isinstance(exc, HostPaused):
                self._paused_until[adapter.shop_id] = self._time() + exc.remaining
            message = READ_TIMEOUT_MESSAGE if isinstance(exc, httpx.ReadTimeout) else "Shop request failed"
            status = ShopSearchResult(
                shop=adapter.shop_id,
                status="error",
                offer_count=0,
                duration_ms=elapsed_ms(started),
                error=SearchError(code="adapter_error", message=message),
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
