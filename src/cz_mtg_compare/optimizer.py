from __future__ import annotations

import asyncio
import inspect
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from .aggregator import READ_TIMEOUT_MESSAGE, Aggregator
from .decklist import DecklistEntry, DecklistParseResult, DeckSection, parse_decklist
from .filters import is_tournament_illegal
from .models import Condition, Offer, SearchQuery, ShopId
from .name_match import (
    normalize_name,
    offer_matches,
    strip_decorations,
    unresolved_match_kind,
)

log = logging.getLogger(__name__)

Strategy = Literal["cheapest", "fewest_shops"]

# Cap how many per-card searches the optimizer fans out at once. Each card
# search internally fans out to every enabled shop in parallel; without an
# outer cap a 100-card Commander deck enqueues hundreds of HTTP requests
# through the per-host concurrency semaphore (3) at once, and most of them
# time out *waiting in the queue* before they ever execute. Six concurrent
# cards keep the requests in flight (six times the number of shops) under the
# per-host queue limit.
# Override via the CZ_MTG_OPTIMIZE_CONCURRENCY env var.
MAX_CONCURRENT_CARDS = 6
OPTIMIZE_CONCURRENCY_ENV = "CZ_MTG_OPTIMIZE_CONCURRENCY"

# A shop that times out for this many cards of one optimization is not asked
# about the remaining cards of that run: only cached answers are used, the other cards
# count as timed out. Each card waits for its slowest shop, so one shop
# answering in 20 s held a 92-card list for about five minutes (measured
# 2026-12-12). The circuit breaker does not cover the per-shop timeout: it is
# neutral there. httpx read timeouts of searches that overlapped count as one:
# a single stall of our own network hits every request in flight.
SLOW_SHOP_TIMEOUTS = 2

# Error codes of a per-card shop failure the optimizer tries once more after
# the first pass, when the shop answered for other cards of the same list.
# "timeout" is never retried: the shop is slow, not briefly cut off.
RETRY_CODES = ("adapter_error", "unavailable")

# Before that retry the optimizer waits out a shop's 429 pause of at most this
# long, once: a held-back request fails at once, and so would the retry.
RETRY_PAUSE_MAX_S = 20.0


def _max_concurrent_cards() -> int:
    raw = os.environ.get(OPTIMIZE_CONCURRENCY_ENV)
    if raw is None:
        return MAX_CONCURRENT_CARDS
    try:
        value = int(raw)
        if value < 1:
            raise ValueError
        return value
    except ValueError as exc:
        raise ValueError(f"{OPTIMIZE_CONCURRENCY_ENV} must be a positive integer") from exc


# Called after each card finishes: (done, total, card_name, offer_count).
ProgressCallback = Callable[[int, int, str, int], "Awaitable[None] | None"]

# Hard cap on the number of distinct cards optimize() will search for in a
# single call. Each unique card triggers up to one HTTP request per shop, so
# 100 unique × 6 shops = up to 600 requests; that's already the upper bound
# of polite behaviour. Override via the CZ_MTG_MAX_UNIQUE_CARDS env var.
DEFAULT_MAX_UNIQUE_CARDS = 100
MAX_UNIQUE_CARDS_ENV = "CZ_MTG_MAX_UNIQUE_CARDS"


def _max_unique_cards() -> int:
    raw = os.environ.get(MAX_UNIQUE_CARDS_ENV, "").strip()
    if not raw:
        return DEFAULT_MAX_UNIQUE_CARDS
    try:
        value = int(raw)
    except ValueError:
        log.warning("ignoring invalid %s=%r; using default %d",
                    MAX_UNIQUE_CARDS_ENV, raw, DEFAULT_MAX_UNIQUE_CARDS)
        return DEFAULT_MAX_UNIQUE_CARDS
    if value <= 0:
        log.warning("ignoring non-positive %s=%d; using default %d",
                    MAX_UNIQUE_CARDS_ENV, value, DEFAULT_MAX_UNIQUE_CARDS)
        return DEFAULT_MAX_UNIQUE_CARDS
    return value


# How much extra the fewest_shops strategy may pay (vs. the cheapest-split
# total) in exchange for consolidating the order into fewer shops. Expressed
# as an integer percent. Override via CZ_MTG_CONSOLIDATE_TOLERANCE_PCT.
DEFAULT_CONSOLIDATE_TOLERANCE_PCT = 10
CONSOLIDATE_TOLERANCE_ENV = "CZ_MTG_CONSOLIDATE_TOLERANCE_PCT"


def _consolidate_tolerance_pct() -> int:
    raw = os.environ.get(CONSOLIDATE_TOLERANCE_ENV, "").strip()
    if not raw:
        return DEFAULT_CONSOLIDATE_TOLERANCE_PCT
    try:
        value = int(raw)
    except ValueError:
        log.warning("ignoring invalid %s=%r; using default %d",
                    CONSOLIDATE_TOLERANCE_ENV, raw, DEFAULT_CONSOLIDATE_TOLERANCE_PCT)
        return DEFAULT_CONSOLIDATE_TOLERANCE_PCT
    if value <= 0:
        log.warning("ignoring non-positive %s=%d; using default %d",
                    CONSOLIDATE_TOLERANCE_ENV, value, DEFAULT_CONSOLIDATE_TOLERANCE_PCT)
        return DEFAULT_CONSOLIDATE_TOLERANCE_PCT
    return value


# When picking "best" per card we prefer lower price; among equal prices, we
# prefer better condition and non-foil (foil is usually a different SKU,
# but if a foil is somehow cheaper we still use it). The condition order is
# the one used by the web filter and Cardmarket grading: NM > EX > GD > LP >
# PL > HP, unknown last.
_CONDITION_RANK: dict[Condition, int] = {
    Condition.NM: 0,
    Condition.EX: 1,
    Condition.GD: 2,
    Condition.LP: 3,
    Condition.PL: 4,
    Condition.HP: 5,
    Condition.UNKNOWN: 6,
}


class Allocation(BaseModel):
    """`quantity` copies of a card bought from one offer."""

    offer: Offer
    quantity: int
    subtotal_czk: float  # quantity * offer.price_czk


class CardPick(BaseModel):
    """One card resolved to one or more offers (or marked missing)."""

    name: str
    quantity: int
    section: DeckSection
    # Where the copies come from, cheapest offer first. A card can be split
    # across offers (editions, shops) when no single offer has enough stock.
    allocations: list[Allocation] = Field(default_factory=list)
    # Copies no offer could supply (stock ran out).
    missing_quantity: int = 0
    chosen: Offer | None = None  # first allocation's offer
    chosen_total_czk: float | None = None  # sum of allocation subtotals
    alternatives: list[Offer] = Field(default_factory=list)
    missing: bool = False  # nothing allocated at all


class ShopBundle(BaseModel):
    """How well a single shop covers the decklist on its own."""

    shop: ShopId
    covered_cards: int  # cards whose full quantity this shop can supply
    missing_cards: list[str]
    total_czk: float  # sum of the cheapest allocation per covered card
    coverage_pct: float  # covered_cards / total_unique_cards * 100


class ShoppingLine(BaseModel):
    """One line in the shopping plan: copies of a card to buy from one offer."""

    quantity: int
    name: str
    edition: str | None = None
    condition: Condition
    foil: bool
    language: str | None = None
    stock_exact: bool = True  # False: the shop only reports "in stock"
    unit_price_czk: float
    subtotal_czk: float  # quantity * unit_price_czk
    url: str
    # The shop's own price for foreign shops (None for CZK offers).
    unit_price_native: float | None = None
    currency: str = "CZK"


class ShoppingGroup(BaseModel):
    """All cards to buy from a single shop, grouped from the cheapest split."""

    shop: ShopId
    lines: list[ShoppingLine]
    items_count: int   # number of distinct entries (lines)
    cards_count: int   # sum of quantities
    subtotal_czk: float  # sum of line subtotals


class ShopRunStatus(BaseModel):
    """How one shop fared across all card searches of a bulk run."""

    shop: ShopId
    # "unavailable": the circuit breaker skipped the shop for at least one card;
    # "error": it failed for at least one card; otherwise "success".
    status: Literal["success", "error", "unavailable"]
    failed_cards: int  # cards for which the shop errored or was unavailable


class DecklistOptimization(BaseModel):
    total_cards: int
    unique_cards: int
    parser_errors: list[str] = Field(default_factory=list)

    # Which strategy produced `picks` and `shopping_plan`.
    strategy: Strategy = "cheapest"

    picks: list[CardPick]
    # Total of the per-card greedy cheapest split — always populated as a
    # baseline reference, regardless of the active strategy.
    cheapest_split_total_czk: float
    # Cards with nothing allocated (partially covered cards are not listed;
    # see `CardPick.missing_quantity`).
    cheapest_split_missing: list[str]

    # Total of the consolidated plan when strategy == "fewest_shops". Equals
    # the sum of `shopping_plan` subtotals in that mode. None when
    # strategy == "cheapest".
    consolidated_total_czk: float | None = None

    # Same data as `picks`, regrouped by shop for direct rendering as a
    # shopping plan / chart. Sorted by descending shop subtotal.
    shopping_plan: list[ShoppingGroup] = Field(default_factory=list)

    per_shop_bundles: list[ShopBundle]

    # Per queried shop: did it answer for every card of this run.
    shop_status: list[ShopRunStatus] = Field(default_factory=list)


@dataclass(frozen=True)
class ResolvedName:
    """How to search one decklist name once Scryfall resolved it."""

    search_name: str  # the name shops list the card under
    targets: list[str]  # names an offer may carry (see name_match.offer_matches)
    extra_names: tuple[str, ...] = ()
    # Further names (printed names in other languages), fetched while that
    # card's shop search runs so they never delay the search itself.
    more_targets: Callable[[], Awaitable[Iterable[str]]] | None = None


# Resolves distinct decklist names; result keyed by lowercased name, missing
# keys are unresolved (searched as typed; see ``_filter_unresolved``).
NameResolver = Callable[[list[str]], Awaitable[dict[str, ResolvedName]]]


def _filter_unresolved(offers: list[Offer], typed: str) -> list[Offer]:
    """Offers that plainly carry a typed name Scryfall did not resolve.

    Exact matches win. Without one, offers matching through legend shorthand
    (``Ragavan`` for ``Ragavan, Nimble Pilferer``) count only when they are all
    the same card; several different cards (``Jace``) are ambiguous, so none.
    """
    kinds = [(o, unresolved_match_kind(o.card_name, typed)) for o in offers]
    exact = [o for o, kind in kinds if kind == "exact"]
    if exact:
        return exact
    shorthand = [o for o, kind in kinds if kind == "shorthand"]
    cards = {strip_decorations(normalize_name(o.card_name)) for o in shorthand}
    return shorthand if len(cards) <= 1 else []


def _offer_score(offer: Offer) -> tuple[float, int, int, int]:
    """Sort key for picking the best offer for a card.

    Cheaper wins; ties broken by exact stock (an offer known to have the
    copies beats one that may not), then better condition; then non-foil
    preferred.
    """
    return (
        offer.price_czk,
        0 if getattr(offer, "stock_exact", True) else 1,
        _CONDITION_RANK.get(offer.condition, 99),
        1 if offer.foil else 0,
    )


def _money(value: float) -> float:
    return round(value, 2)


def _offer_key(offer: Offer) -> tuple:
    """Identity of a purchasable offer (the aggregator's de-duplication key);
    stock is shared between equal keys."""
    return (
        offer.shop, offer.url, offer.shop_ref, offer.edition, offer.set_code,
        offer.condition, offer.language, offer.foil, offer.price_czk,
    )


@dataclass(frozen=True)
class _Slot:
    """Copies an offer can supply: at most `cap`, or any number when None.

    `overflow` slots are a last resort, used only after every non-overflow
    slot of the card is exhausted.
    """

    offer: Offer
    cap: int | None
    key: tuple
    score: tuple
    overflow: bool = False


def _slots(offers: Iterable[Offer], in_stock_only: bool) -> list[_Slot]:
    """Slots of a card's offers: first the primary ones in `_offer_score`
    order, then the overflow ones.

    An offer with exact stock supplies at most its `stock_qty`. An offer whose
    quantity is unknown supplies `max(stock_qty, 1)` as a primary slot and, as
    a last resort, any number via an overflow slot (as does an exact-stock-0
    offer when out-of-stock offers are asked for). Offers that supply nothing
    are dropped, as are identical duplicates.
    """
    primary: list[_Slot] = []
    overflow: list[_Slot] = []  # unknown-stock offers: may well have the copies
    overflow_zero: list[_Slot] = []  # known out of stock: really a last resort
    seen: set[tuple] = set()
    for offer in sorted(offers, key=_offer_score):
        key = _offer_key(offer)
        if key in seen:
            continue
        seen.add(key)
        score = _offer_score(offer)
        if not getattr(offer, "stock_exact", True):
            primary.append(_Slot(offer, max(offer.stock_qty, 1), key, score))
            overflow.append(_Slot(offer, None, key, score, True))
        elif offer.stock_qty > 0:
            primary.append(_Slot(offer, offer.stock_qty, key, score))
        elif not in_stock_only:
            overflow_zero.append(_Slot(offer, None, key, score, True))
    return primary + overflow + overflow_zero


def _constrained_order(slots_list: list[list[_Slot]]) -> list[int]:
    """Indices of cards, most constrained first (fewest distinct offers, then
    least supply), so shared stock goes to the card that has no alternative."""
    def key(i: int) -> tuple[int, float]:
        slots = slots_list[i]
        supply = sum(s.cap if s.cap is not None else 10**6 for s in slots)
        return len({s.key for s in slots}), supply
    return sorted(range(len(slots_list)), key=key)


def _take(
    slots: Iterable[_Slot], quantity: int, used: dict[tuple, int] | None = None
) -> tuple[list[tuple[Offer, int]], int]:
    """Walk `slots` in order taking up to `quantity` copies; returns
    ((offer, copies) pairs, copies left unsupplied). Copies of one offer are
    merged. `used` counts copies already taken per offer key (shared stock)
    and is updated."""
    if used is None:
        used = {}
    taken: dict[tuple, list] = {}
    remaining = quantity
    for slot in slots:
        if remaining <= 0:
            break
        n = remaining
        if slot.cap is not None:
            n = min(slot.cap - used.get(slot.key, 0), remaining)
            if n <= 0:
                continue
        used[slot.key] = used.get(slot.key, 0) + n
        if slot.key in taken:
            taken[slot.key][1] += n
        else:
            taken[slot.key] = [slot.offer, n]
        remaining -= n
    return [(o, n) for o, n in taken.values()], remaining


def _allocations(taken: list[tuple[Offer, int]]) -> list[Allocation]:
    return [
        Allocation(offer=o, quantity=n, subtotal_czk=_money(o.price_czk * n))
        for o, n in taken
    ]


def _total(allocations: Iterable[Allocation]) -> float:
    return _money(sum(a.subtotal_czk for a in allocations))


def _make_pick(
    entry: DecklistEntry,
    allocations: list[Allocation],
    missing_quantity: int,
    alternatives: list[Offer],
) -> CardPick:
    return CardPick(
        name=entry.name,
        quantity=entry.quantity,
        section=entry.section,
        allocations=allocations,
        missing_quantity=missing_quantity,
        chosen=allocations[0].offer if allocations else None,
        chosen_total_czk=_total(allocations) if allocations else None,
        alternatives=alternatives,
        missing=not allocations,
    )


def unique_decklist_entries(
    decklist_text: str,
) -> tuple[DecklistParseResult, list[DecklistEntry]]:
    """Parse and dedupe a decklist (case-insensitive), enforcing the unique-card
    cap. Raises ValueError on parse failure or when over the cap."""
    parsed = parse_decklist(decklist_text)

    # Sum quantities per unique (case-insensitive) card name; keep first-seen casing
    # and section, plus aggregated quantity.
    per_name: dict[str, DecklistEntry] = {}
    for e in parsed.entries:
        key = e.name.lower()
        if key in per_name:
            per_name[key] = per_name[key].model_copy(
                update={"quantity": per_name[key].quantity + e.quantity}
            )
        else:
            per_name[key] = e

    unique_entries = list(per_name.values())
    limit = _max_unique_cards()
    if len(unique_entries) > limit:
        raise ValueError(
            f"decklist has {len(unique_entries)} unique cards, "
            f"exceeds the {limit}-card search limit."
        )
    return parsed, unique_entries


def _merge_same_card(
    entries: list[DecklistEntry], resolved: dict[str, ResolvedName]
) -> tuple[list[DecklistEntry], dict[str, list[str]]]:
    """Merge entries that resolved to the same card: quantities are summed, the
    first entry keeps its name and section. Returns the merged entries and, per
    kept (lowercased) name, the typed names folded into it."""
    merged: dict[object, DecklistEntry] = {}
    aliases: dict[str, list[str]] = {}
    for entry in entries:
        card = resolved.get(entry.name.lower())
        key: object = (
            (card.search_name.lower(), tuple(n.lower() for n in card.extra_names))
            if card is not None
            else entry.name.lower()
        )
        kept = merged.get(key)
        if kept is None:
            merged[key] = entry
            continue
        merged[key] = kept.model_copy(update={"quantity": kept.quantity + entry.quantity})
        aliases.setdefault(kept.name.lower(), []).append(entry.name)
    return list(merged.values()), aliases


class DecklistOptimizer:
    def __init__(self, aggregator: Aggregator | None = None) -> None:
        self._aggregator = aggregator or Aggregator()
        self._concurrency = _max_concurrent_cards()

    async def optimize(
        self,
        decklist_text: str,
        in_stock_only: bool = True,
        include_non_playable: bool = False,
        shops: Iterable[ShopId] | None = None,
        exclude_shops: Iterable[ShopId] | None = None,
        strategy: Strategy = "cheapest",
        on_progress: ProgressCallback | None = None,
        min_condition: Condition | None = None,
        resolve_names: NameResolver | None = None,
    ) -> DecklistOptimization:
        if min_condition is not None:
            min_condition = Condition(min_condition)
            if min_condition is Condition.UNKNOWN:
                raise ValueError("min_condition must be one of NM, EX, GD, LP, PL, HP")
        parsed, unique_entries = unique_decklist_entries(decklist_text)

        # Strict card identity: names Scryfall knows are searched under the
        # name shops list and only offers carrying one of the card's names
        # survive. Unresolved names keep the raw name and only offers that plainly
        # carry it survive (``_filter_unresolved``).
        resolved: dict[str, ResolvedName] = {}
        if resolve_names is not None and unique_entries:
            resolved = await resolve_names([e.name for e in unique_entries])
        # Name variants of one Scryfall card ("Fire // Ice" / "Fire/Ice") are one
        # pick; progress still reports every typed name (the aliases).
        progress_total = len(unique_entries)
        unique_entries, aliases = _merge_same_card(unique_entries, resolved)

        # Fan out one aggregator.search() per unique card, capped by an outer
        # concurrency limit so the per-host queue inside the aggregator stays
        # short enough that individual requests don't time out waiting their turn.
        sem = asyncio.Semaphore(self._concurrency)
        total = progress_total
        done = 0
        # An empty ``shops`` list means all shops, as in Aggregator.search().
        shop_filter = list(shops) if shops is not None else None
        if shop_filter == []:
            shop_filter = None
        deny_filter = list(exclude_shops) if exclude_shops is not None else None
        shop_order: list[ShopId] = []  # shops in order of first answer
        # Failed shops per card (key: lowercased entry name), shop -> error code.
        # The retry pass overwrites or removes entries; shop_status reads the end state.
        card_failures: dict[str, dict[ShopId, str]] = {}
        answered_shops: set[ShopId] = set()  # returned success for at least one card
        shop_timeouts: dict[ShopId, int] = {}  # cards that hit the per-shop timeout
        last_read_timeout: dict[ShopId, float] = {}  # when one last counted in shop_timeouts
        slow_shops: list[ShopId] = []  # skipped for the rest of this run

        async def _filter_offers(
            entry: DecklistEntry,
            card: ResolvedName | None,
            offers: list[Offer],
            more: asyncio.Future[Iterable[str]] | None,
        ) -> list[Offer]:
            """Keep the offers that carry this card's name and pass the filters
            (used by the main pass and the retry pass alike)."""
            if card is None:
                # Unresolved (Scryfall unknown, non-game or down): keep only
                # offers that plainly carry the typed name, never tokens.
                if resolve_names is not None:
                    offers = _filter_unresolved(offers, entry.name)
            else:
                targets = list(card.targets)
                if more is not None:
                    try:
                        targets.extend(await more)
                    except Exception as exc:  # noqa: BLE001 - extra names are best effort
                        log.warning("extra card names unavailable: %s", type(exc).__name__)
                offers = [o for o in offers if offer_matches(o.card_name, targets)]
            # Gold-bordered / collector printings are not tournament legal.
            offers = [o for o in offers if not is_tournament_illegal(o)]
            if min_condition is not None:
                limit = _CONDITION_RANK[min_condition]
                offers = [
                    o for o in offers if _CONDITION_RANK.get(o.condition, 99) <= limit
                ]
            return offers

        async def _search(entry: DecklistEntry) -> tuple[DecklistEntry, list[Offer]]:
            nonlocal done
            card = resolved.get(entry.name.lower())
            more: asyncio.Future[Iterable[str]] | None = None
            try:
                async with sem:
                    if card is not None and card.more_targets is not None:
                        more = asyncio.ensure_future(card.more_targets())
                    skipped = list(slow_shops)
                    started = time.monotonic()
                    result = await self._aggregator.search_with_status(
                        SearchQuery(
                            name=card.search_name if card else entry.name,
                            in_stock_only=in_stock_only,
                            include_non_playable=include_non_playable,
                        ),
                        shops=shop_filter,
                        exclude_shops=deny_filter,
                        extra_names=card.extra_names if card else (),
                        cache_only=skipped,
                        count_faults=card is not None or resolve_names is None,
                    )
                failures = card_failures.setdefault(entry.name.lower(), {})
                for shop_result in result.shops:
                    if shop_result.shop not in shop_order:
                        shop_order.append(shop_result.shop)
                    if shop_result.status == "success":
                        answered_shops.add(shop_result.shop)
                    if shop_result.status == "error":
                        code = shop_result.error.code if shop_result.error else "error"
                        failures[shop_result.shop] = code
                        read_timeout = (
                            shop_result.error is not None
                            and shop_result.error.message == READ_TIMEOUT_MESSAGE
                            and started >= last_read_timeout.get(shop_result.shop, 0.0)
                        )
                        if read_timeout:
                            last_read_timeout[shop_result.shop] = time.monotonic()
                        if code == "timeout" or read_timeout:
                            count = shop_timeouts.get(shop_result.shop, 0) + 1
                            shop_timeouts[shop_result.shop] = count
                            if count >= SLOW_SHOP_TIMEOUTS and shop_result.shop not in slow_shops:
                                slow_shops.append(shop_result.shop)
                                log.info(
                                    "optimizer: %s timed out %d times, skipped for the rest of this list",
                                    shop_result.shop,
                                    count,
                                )
                offers = await _filter_offers(entry, card, result.offers, more)
            finally:
                if more is not None:
                    more.cancel()
            if on_progress is not None:
                for name in (entry.name, *aliases.get(entry.name.lower(), ())):
                    done += 1
                    outcome = on_progress(done, total, name, len(offers))
                    if inspect.isawaitable(outcome):
                        await outcome
            return entry, offers

        async def _retry(entry: DecklistEntry, retry_shops: list[ShopId]) -> tuple[DecklistEntry, list[Offer]]:
            """Search one card again at ``retry_shops`` only; no progress events."""
            card = resolved.get(entry.name.lower())
            more: asyncio.Future[Iterable[str]] | None = None
            try:
                async with sem:
                    if card is not None and card.more_targets is not None:
                        more = asyncio.ensure_future(card.more_targets())
                    result = await self._aggregator.search_with_status(
                        SearchQuery(
                            name=card.search_name if card else entry.name,
                            in_stock_only=in_stock_only,
                            include_non_playable=include_non_playable,
                        ),
                        shops=retry_shops,
                        exclude_shops=deny_filter,
                        extra_names=card.extra_names if card else (),
                        cache_only=list(slow_shops),
                        count_faults=card is not None or resolve_names is None,
                    )
                failures = card_failures[entry.name.lower()]
                for shop_result in result.shops:
                    if shop_result.status == "error":
                        failures[shop_result.shop] = shop_result.error.code if shop_result.error else "error"
                    else:
                        failures.pop(shop_result.shop, None)
                offers = await _filter_offers(entry, card, result.offers, more)
            finally:
                if more is not None:
                    more.cancel()
            return entry, offers

        async def _run_tasks(tasks: list[asyncio.Task]) -> list:
            # Explicit tasks: if one search (or the callback) fails, or we are
            # cancelled, gather alone leaves the siblings running.
            try:
                return await asyncio.gather(*tasks)
            except BaseException:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

        results = await _run_tasks([asyncio.create_task(_search(e)) for e in unique_entries])

        # Retry pass: a shop that failed for a card but answered for others of
        # this list was most likely cut off briefly (e.g. our own network), so
        # ask it once more for exactly those cards.
        retries: list[tuple[DecklistEntry, list[ShopId]]] = []
        for entry, _ in results:
            failed = card_failures.get(entry.name.lower(), {})
            retry_shops = [
                shop for shop in shop_order
                if failed.get(shop) in RETRY_CODES
                and shop in answered_shops
                and shop not in slow_shops  # would only yield a cache-only "timeout" row
            ]
            if retry_shops:
                retries.append((entry, retry_shops))
        if retries:
            log.info(
                "optimizer: retrying %d cards at %d shops that failed for some cards but answered for others",
                len(retries),
                len({shop for _, shops_ in retries for shop in shops_}),
            )
            pauses = [self._aggregator.pause_remaining(s) for s in {s for _, shops_ in retries for s in shops_}]
            await asyncio.sleep(max((p for p in pauses if p <= RETRY_PAUSE_MAX_S), default=0.0))
            retried = await _run_tasks([asyncio.create_task(_retry(e, s)) for e, s in retries])
            extra_offers = {e.name.lower(): offers for e, offers in retried}
            results = [(e, offers + extra_offers.get(e.name.lower(), [])) for e, offers in results]

        slots_by_card = {e.name.lower(): _slots(offers, in_stock_only) for e, offers in results}

        used: dict[tuple, int] = {}  # stock shared by entries listing the same offer
        entry_slots = [slots_by_card[e.name.lower()] for e, _ in results]
        takes: dict[int, tuple[list[tuple[Offer, int]], int]] = {}
        for i in _constrained_order(entry_slots):
            takes[i] = _take(entry_slots[i], results[i][0].quantity, used)
        baseline_picks: list[CardPick] = []
        for i, (entry, offers) in enumerate(results):
            taken, missing_qty = takes[i]
            baseline_picks.append(
                _make_pick(
                    entry,
                    _allocations(taken),
                    missing_qty,
                    sorted(offers, key=_offer_score)[:5],
                )
            )

        cheapest_split_total = _money(sum(p.chosen_total_czk or 0 for p in baseline_picks))
        cheapest_split_missing = [p.name for p in baseline_picks if p.missing]

        per_card_per_shop = _build_per_card_per_shop(slots_by_card)

        active_shops = self._active_shops(shops, exclude_shops)
        per_shop_bundles = _build_shop_bundles(unique_entries, per_card_per_shop, active_shops)

        if strategy == "fewest_shops":
            # CPU-bound subset search: keep it off the event loop.
            cancel = threading.Event()
            try:
                picks, consolidated_total = await asyncio.to_thread(
                    _build_fewest_shops_picks,
                    unique_entries,
                    slots_by_card,
                    per_card_per_shop,
                    baseline_picks,
                    cheapest_split_total,
                    _consolidate_tolerance_pct(),
                    cancel,
                )
            except BaseException:
                cancel.set()  # stop the worker thread early
                raise
        else:
            picks = baseline_picks
            consolidated_total = None

        shopping_plan = _build_shopping_plan(picks)

        return DecklistOptimization(
            total_cards=parsed.total_cards,
            unique_cards=len(unique_entries),
            parser_errors=parsed.errors,
            strategy=strategy,
            picks=picks,
            cheapest_split_total_czk=cheapest_split_total,
            cheapest_split_missing=cheapest_split_missing,
            consolidated_total_czk=consolidated_total,
            shopping_plan=shopping_plan,
            per_shop_bundles=per_shop_bundles,
            shop_status=[
                ShopRunStatus(
                    shop=shop,
                    status=(
                        "unavailable" if "unavailable" in codes
                        else "error" if codes
                        else "success"
                    ),
                    failed_cards=len(codes),
                )
                for shop in shop_order
                for codes in [[f[shop] for f in card_failures.values() if shop in f]]
            ],
        )

    def _active_shops(
        self,
        shops: Iterable[ShopId] | None,
        exclude_shops: Iterable[ShopId] | None,
    ) -> list[ShopId]:
        target = set(shops) if shops else None
        deny = set(exclude_shops) if exclude_shops else set()
        return [
            s for s in self._aggregator.shop_ids
            if (target is None or s in target) and s not in deny
        ]


def _build_per_card_per_shop(
    slots_by_card: dict[str, list[_Slot]],
) -> dict[str, dict[ShopId, list[_Slot]]]:
    """For each card, each shop's own primary slots (in `_offer_score` order).
    Overflow slots are left out: a shop only covers what it surely has."""
    per_card_per_shop: dict[str, dict[ShopId, list[_Slot]]] = {}
    for name, slots in slots_by_card.items():
        by_shop: dict[ShopId, list[_Slot]] = {}
        for slot in slots:
            if not slot.overflow:
                by_shop.setdefault(slot.offer.shop, []).append(slot)
        per_card_per_shop[name] = by_shop
    return per_card_per_shop


def _build_shop_bundles(
    unique_entries: list[DecklistEntry],
    per_card_per_shop: dict[str, dict[ShopId, list[_Slot]]],
    active_shops: list[ShopId],
) -> list[ShopBundle]:
    total_unique = max(len(unique_entries), 1)
    bundles: list[ShopBundle] = []
    for shop in active_shops:
        covered = 0
        missing: list[str] = []
        total = 0.0
        used: dict[tuple, int] = {}
        for entry in unique_entries:
            slots = per_card_per_shop.get(entry.name.lower(), {}).get(shop, [])
            trial = dict(used)
            taken, left = _take(slots, entry.quantity, trial)
            if left > 0:
                missing.append(entry.name)
            else:
                used = trial
                covered += 1
                total += sum(o.price_czk * n for o, n in taken)
        bundles.append(
            ShopBundle(
                shop=shop,
                covered_cards=covered,
                missing_cards=missing,
                total_czk=_money(total),
                coverage_pct=round(covered / total_unique * 100, 1),
            )
        )

    # Sort bundles best-to-worst: highest coverage, then lowest total.
    bundles.sort(key=lambda b: (-b.coverage_pct, b.total_czk))
    return bundles


# The subset search is exponential in the number of shops. Beyond this many
# contributing shops only the best-covering ones are enumerated; anything they
# cannot supply still overflows to the remaining shops.
MAX_SUBSET_SHOPS = 12


@dataclass
class _SubsetCard:
    quantity: int
    # (shop bit, slot) lists, `_offer_score` order; bit 0 = shop not enumerated.
    primary: list[tuple[int, _Slot]]
    overflow: list[tuple[int, _Slot]]


def _build_fewest_shops_picks(
    unique_entries: list[DecklistEntry],
    slots_by_card: dict[str, list[_Slot]],
    per_card_per_shop: dict[str, dict[ShopId, list[_Slot]]],
    baseline_picks: list[CardPick],
    baseline_total: float,
    tolerance_pct: int,
    cancel: threading.Event | None = None,
) -> tuple[list[CardPick], float]:
    """Pick offers so the final shopping plan uses the fewest distinct shops,
    subject to staying within `tolerance_pct` of the cheapest-split total.

    Algorithm: enumerate every non-empty subset S of shops that have at least
    one offer in this query. For each subset, allocate every card from the
    primary slots of the shops in S first, then the primary slots of the other
    shops, then overflow slots (unknown-stock offers; in S first). Reject
    candidates over budget; among the rest, pick the one with the fewest
    *effective* shops in the plan, ties broken by lowest total.

    Candidates are compared by the key (missing copies, distinct shops, total);
    a plan never buys fewer copies than the baseline. With more than
    `MAX_SUBSET_SHOPS` contributing shops only the best-covering ones are
    enumerated.

    Returns (picks, total). Falls back to (baseline_picks, baseline_total) if
    no candidate fits: when there is nothing to consolidate (e.g. every card
    missing), or when more than `MAX_SUBSET_SHOPS` contributing shops leave no
    enumerated subset that fits the budget. CPU-bound: run it in a worker thread.
    """
    contributing_shops = sorted({
        s.offer.shop for slots in slots_by_card.values() for s in slots
    })
    if not contributing_shops or baseline_total <= 0:
        return baseline_picks, baseline_total

    if len(contributing_shops) > MAX_SUBSET_SHOPS:
        # Rank by the value a shop fully covers (so a shop selling a few
        # expensive cards is not lost behind shops selling many cheap ones).
        baseline_value = {p.name.lower(): p.chosen_total_czk or 0.0 for p in baseline_picks}
        rank: dict[ShopId, tuple[float, int, float]] = {}
        for shop in contributing_shops:
            value, covered, cost = 0.0, 0, 0.0
            for entry in unique_entries:
                key = entry.name.lower()
                taken, left = _take(
                    per_card_per_shop.get(key, {}).get(shop, []), entry.quantity
                )
                if taken and left == 0:
                    value += baseline_value[key]
                    covered += 1
                    cost += sum(o.price_czk * n for o, n in taken)
            rank[shop] = (-value, -covered, cost)
        contributing_shops = sorted(contributing_shops, key=lambda s: (rank[s], s))[
            :MAX_SUBSET_SHOPS
        ]
    n = len(contributing_shops)
    bit = {shop: 1 << i for i, shop in enumerate(contributing_shops)}

    cards: list[_SubsetCard] = []
    seen_keys: set[tuple] = set()
    shared = False  # one offer feeding several entries: stock must be shared
    for e in unique_entries:
        slots = slots_by_card[e.name.lower()]
        keys = {s.key for s in slots}
        shared = shared or not keys.isdisjoint(seen_keys)
        seen_keys |= keys
        # (shop bit, slot) in order; bit 0 = shop not enumerated.
        cards.append(_SubsetCard(
            e.quantity,
            [(bit.get(s.offer.shop, 0), s) for s in slots if not s.overflow],
            [(bit.get(s.offer.shop, 0), s) for s in slots if s.overflow],
        ))
    order = _constrained_order([slots_by_card[e.name.lower()] for e in unique_entries])
    baseline_missing = sum(p.missing_quantity for p in baseline_picks)

    def allocate(mask: int, card: _SubsetCard, used: dict[tuple, int]):
        """Allocate one card; returns ((offer, copies) pairs, copies left)."""
        taken: dict[tuple, list] = {}
        remaining = card.quantity
        for slots, in_subset in (
            (card.primary, True), (card.primary, False),
            (card.overflow, True), (card.overflow, False),
        ):
            for b, slot in slots:
                if remaining <= 0:
                    break
                if bool(b & mask) != in_subset:
                    continue
                k = remaining
                if slot.cap is not None:
                    k = min(slot.cap - used.get(slot.key, 0), remaining)
                    if k <= 0:
                        continue
                used[slot.key] = used.get(slot.key, 0) + k
                if slot.key in taken:
                    taken[slot.key][1] += k
                else:
                    taken[slot.key] = [slot.offer, k]
                remaining -= k
            if remaining <= 0:
                break
        return [(o, k) for o, k in taken.values()], remaining

    limit = _budget_limit(baseline_total, tolerance_pct)
    best_key: tuple[int, int, float] | None = None
    best_mask = 0

    # 2^n - 1 non-empty subsets; n <= MAX_SUBSET_SHOPS keeps this bounded.
    for mask in range(1, 1 << n):
        if cancel is not None and cancel.is_set():
            return baseline_picks, baseline_total
        total = 0.0
        missing = 0
        shops_used: set[ShopId] = set()
        over = False
        used: dict[tuple, int] = {}
        for i in order:
            if not shared:
                used = {}
            taken, left = allocate(mask, cards[i], used)
            missing += left
            for offer, k in taken:
                total += offer.price_czk * k
                shops_used.add(offer.shop)
            if total > limit or missing > baseline_missing:
                over = True
                break
        if over:
            continue
        # A plan must never buy fewer copies than the cheapest split does.
        key = (missing, len(shops_used), _money(total))
        if best_key is None or key < best_key:
            best_key = key
            best_mask = mask

    if best_key is None:
        return baseline_picks, baseline_total

    results: dict[int, tuple[list[tuple[Offer, int]], int]] = {}
    used = {}
    for i in order:
        if not shared:
            used = {}
        results[i] = allocate(best_mask, cards[i], used)
    picks = [
        _make_pick(entry, _allocations(results[i][0]), results[i][1], baseline_pick.alternatives)
        for i, (entry, baseline_pick) in enumerate(zip(unique_entries, baseline_picks, strict=False))
    ]
    return picks, best_key[2]


def _budget_limit(baseline_total: float, tolerance_pct: int) -> float:
    """Most a consolidated plan may cost; not truncated, with float slack."""
    return baseline_total * (100 + tolerance_pct) / 100 + 1e-9


def _build_shopping_plan(picks: list[CardPick]) -> list[ShoppingGroup]:
    """Regroup the `picks` allocations by shop for chart-friendly output."""
    by_shop: dict[ShopId, list[ShoppingLine]] = {}
    for p in picks:
        for a in p.allocations:
            line = ShoppingLine(
                quantity=a.quantity,
                name=p.name,
                edition=a.offer.edition,
                condition=a.offer.condition,
                foil=a.offer.foil,
                language=a.offer.language,
                stock_exact=getattr(a.offer, "stock_exact", True),
                unit_price_czk=a.offer.price_czk,
                subtotal_czk=a.subtotal_czk,
                url=a.offer.url,
                unit_price_native=a.offer.price_native if a.offer.currency != "CZK" else None,
                currency=a.offer.currency,
            )
            by_shop.setdefault(a.offer.shop, []).append(line)

    groups: list[ShoppingGroup] = []
    for shop, lines in by_shop.items():
        # Stable, readable order within a shop: cheapest first, then by name.
        lines.sort(key=lambda ln: (ln.unit_price_czk, ln.name.lower()))
        groups.append(
            ShoppingGroup(
                shop=shop,
                lines=lines,
                items_count=len(lines),
                cards_count=sum(ln.quantity for ln in lines),
                subtotal_czk=_money(sum(ln.subtotal_czk for ln in lines)),
            )
        )

    # Most cards / largest spend first — the "primary shop" surfaces at the top.
    groups.sort(key=lambda g: (-g.subtotal_czk, -g.cards_count, g.shop))
    return groups
