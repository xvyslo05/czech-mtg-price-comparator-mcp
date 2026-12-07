from __future__ import annotations

import asyncio
import logging
import os
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Iterable, Literal

from pydantic import BaseModel, Field

from .aggregator import Aggregator
from .decklist import DeckSection, DecklistEntry, DecklistParseResult, parse_decklist
from .models import Condition, Offer, SearchQuery, ShopId
from .name_match import offer_matches

log = logging.getLogger(__name__)

Strategy = Literal["cheapest", "fewest_shops"]

# Cap how many per-card searches the optimizer fans out at once. Each card
# search internally fans out to all shops in parallel; without an outer cap a
# 100-card Commander deck enqueues ~400 HTTP requests through the per-host
# concurrency semaphore (3) at once, and most of them time out *waiting in
# the queue* before they ever execute. Six concurrent cards × 4 shops = 24
# requests in flight, comfortably under the per-host queue limit.
# Override via the CZ_MTG_OPTIMIZE_CONCURRENCY env var.
MAX_CONCURRENT_CARDS = 6
OPTIMIZE_CONCURRENCY_ENV = "CZ_MTG_OPTIMIZE_CONCURRENCY"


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
ProgressCallback = Callable[[int, int, str, int], "None | Awaitable[None]"]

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


class ShoppingGroup(BaseModel):
    """All cards to buy from a single shop, grouped from the cheapest split."""

    shop: ShopId
    lines: list[ShoppingLine]
    items_count: int   # number of distinct entries (lines)
    cards_count: int   # sum of quantities
    subtotal_czk: float  # sum of line subtotals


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


@dataclass(frozen=True)
class ResolvedName:
    """How to search one decklist name once Scryfall resolved it."""

    search_name: str  # the name shops list the card under
    targets: list[str]  # names an offer may carry (see name_match.offer_matches)
    extra_names: tuple[str, ...] = ()


# Resolves distinct decklist names; result keyed by lowercased name, missing
# keys are unresolved (searched as typed, offers not filtered).
NameResolver = Callable[[list[str]], Awaitable[dict[str, ResolvedName]]]


def _offer_score(offer: Offer) -> tuple[float, int, int]:
    """Sort key for picking the best offer for a card.

    Cheaper wins; ties broken by better condition; then non-foil preferred.
    """
    return (
        offer.price_czk,
        _CONDITION_RANK.get(offer.condition, 99),
        1 if offer.foil else 0,
    )


def _money(value: float) -> float:
    return round(value, 2)


@dataclass(frozen=True)
class _Slot:
    """An offer that can supply copies: at most `cap`, or any number when None."""

    offer: Offer
    cap: int | None


def _slots(offers: Iterable[Offer], in_stock_only: bool) -> list[_Slot]:
    """Offers in `_offer_score` order with their supply cap. Offers that supply
    nothing (exact stock 0 while `in_stock_only`) are dropped."""
    slots: list[_Slot] = []
    for offer in sorted(offers, key=_offer_score):
        if not getattr(offer, "stock_exact", True):
            slots.append(_Slot(offer, None))  # quantity unknown: assume enough
        elif offer.stock_qty > 0:
            slots.append(_Slot(offer, offer.stock_qty))
        elif not in_stock_only:
            slots.append(_Slot(offer, None))  # out-of-stock offer asked for
    return slots


def _take(
    slots: Iterable[_Slot], quantity: int
) -> tuple[list[tuple[Offer, int]], int]:
    """Walk `slots` in order taking up to `quantity` copies; returns
    ((offer, copies) pairs, copies left unsupplied)."""
    taken: list[tuple[Offer, int]] = []
    remaining = quantity
    for slot in slots:
        if remaining <= 0:
            break
        n = remaining if slot.cap is None else min(slot.cap, remaining)
        taken.append((slot.offer, n))
        remaining -= n
    return taken, remaining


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
        # survive. Unresolved names keep the raw name and no filtering.
        resolved: dict[str, ResolvedName] = {}
        if resolve_names is not None and unique_entries:
            resolved = await resolve_names([e.name for e in unique_entries])

        # Fan out one aggregator.search() per unique card, capped by an outer
        # concurrency limit so the per-host queue inside the aggregator stays
        # short enough that individual requests don't time out waiting their turn.
        sem = asyncio.Semaphore(self._concurrency)
        total = len(unique_entries)
        done = 0

        async def _search(entry: DecklistEntry) -> tuple[DecklistEntry, list[Offer]]:
            nonlocal done
            card = resolved.get(entry.name.lower())
            async with sem:
                offers = await self._aggregator.search(
                    SearchQuery(
                        name=card.search_name if card else entry.name,
                        in_stock_only=in_stock_only,
                        include_non_playable=include_non_playable,
                    ),
                    shops=shops,
                    exclude_shops=exclude_shops,
                    extra_names=card.extra_names if card else (),
                )
            if card is not None:
                offers = [o for o in offers if offer_matches(o.card_name, card.targets)]
            if min_condition is not None:
                limit = _CONDITION_RANK[min_condition]
                offers = [
                    o for o in offers if _CONDITION_RANK.get(o.condition, 99) <= limit
                ]
            if on_progress is not None:
                done += 1
                outcome = on_progress(done, total, entry.name, len(offers))
                if inspect.isawaitable(outcome):
                    await outcome
            return entry, offers

        # Explicit tasks: if one search (or the callback) fails, or we are
        # cancelled, gather alone leaves the siblings running.
        tasks = [asyncio.create_task(_search(e)) for e in unique_entries]
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        slots_by_card = {e.name.lower(): _slots(offers, in_stock_only) for e, offers in results}

        baseline_picks: list[CardPick] = []
        for entry, offers in results:
            taken, missing_qty = _take(slots_by_card[entry.name.lower()], entry.quantity)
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
            picks, consolidated_total = _build_fewest_shops_picks(
                unique_entries,
                slots_by_card,
                per_card_per_shop,
                baseline_picks,
                cheapest_split_total,
                _consolidate_tolerance_pct(),
            )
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
    """For each card, each shop's own slots (still in `_offer_score` order)."""
    per_card_per_shop: dict[str, dict[ShopId, list[_Slot]]] = {}
    for name, slots in slots_by_card.items():
        by_shop: dict[ShopId, list[_Slot]] = {}
        for slot in slots:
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
        for entry in unique_entries:
            slots = per_card_per_shop.get(entry.name.lower(), {}).get(shop, [])
            taken, left = _take(slots, entry.quantity)
            if left > 0:
                missing.append(entry.name)
            else:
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


def _build_fewest_shops_picks(
    unique_entries: list[DecklistEntry],
    slots_by_card: dict[str, list[_Slot]],
    per_card_per_shop: dict[str, dict[ShopId, list[_Slot]]],
    baseline_picks: list[CardPick],
    baseline_total: float,
    tolerance_pct: int,
) -> tuple[list[CardPick], float]:
    """Pick offers so the final shopping plan uses the fewest distinct shops,
    subject to staying within `tolerance_pct` of the cheapest-split total.

    Algorithm: enumerate every non-empty subset S of shops that have at least
    one offer in this query. For each subset, allocate every card from the
    offers of the shops in S first (respecting stock), then the remainder from
    the offers of the other shops (overflow). Reject candidates over budget;
    among the rest, pick the one with the fewest *effective* shops in the
    plan, ties broken by lowest total.

    Returns (picks, total). Falls back to (baseline_picks, baseline_total) if
    no candidate fits — only reachable when there is nothing to consolidate
    (e.g. every card missing).
    """
    contributing_shops = sorted({
        shop for by_shop in per_card_per_shop.values() for shop in by_shop
    })
    if not contributing_shops or baseline_total <= 0:
        return baseline_picks, baseline_total

    if len(contributing_shops) > MAX_SUBSET_SHOPS:
        coverage: dict[ShopId, tuple[int, float]] = {}
        for shop in contributing_shops:
            covered, cost = 0, 0.0
            for entry in unique_entries:
                taken, left = _take(
                    per_card_per_shop.get(entry.name.lower(), {}).get(shop, []),
                    entry.quantity,
                )
                if taken and left == 0:
                    covered += 1
                    cost += sum(o.price_czk * n for o, n in taken)
            coverage[shop] = (-covered, cost)
        contributing_shops = sorted(contributing_shops, key=lambda s: (coverage[s], s))[
            :MAX_SUBSET_SHOPS
        ]
    n = len(contributing_shops)
    bit = {shop: 1 << i for i, shop in enumerate(contributing_shops)}

    budget = baseline_total * (100 + tolerance_pct) / 100

    # Per card: (quantity, slots with their shop bit; 0 = shop never enumerated).
    cards = [
        (
            e.quantity,
            [(bit.get(s.offer.shop, 0), s) for s in slots_by_card[e.name.lower()]],
        )
        for e in unique_entries
    ]

    def allocate(mask: int, quantity: int, slots: list[tuple[int, _Slot]]):
        """In-subset slots first, then the rest; returns (taken, left)."""
        taken: list[tuple[Offer, int]] = []
        remaining = quantity
        for want_in_subset in (True, False):
            for b, slot in slots:
                if remaining <= 0:
                    break
                if bool(b & mask) != want_in_subset:
                    continue
                k = remaining if slot.cap is None else min(slot.cap, remaining)
                taken.append((slot.offer, k))
                remaining -= k
        return taken, remaining

    best_key: tuple[int, float] | None = None
    best_mask = 0

    # 2^n - 1 non-empty subsets; n <= MAX_SUBSET_SHOPS keeps this bounded.
    for mask in range(1, 1 << n):
        total = 0.0
        shops_used: set[ShopId] = set()
        over = False
        for quantity, slots in cards:
            taken, _left = allocate(mask, quantity, slots)
            for offer, k in taken:
                total += offer.price_czk * k
                shops_used.add(offer.shop)
            if total > budget + 1e-9:
                over = True
                break
        if over:
            continue
        key = (len(shops_used), _money(total))
        if best_key is None or key < best_key:
            best_key = key
            best_mask = mask

    if best_key is None:
        return baseline_picks, baseline_total

    picks: list[CardPick] = []
    for entry, (quantity, slots), baseline_pick in zip(unique_entries, cards, baseline_picks):
        taken, left = allocate(best_mask, quantity, slots)
        picks.append(
            _make_pick(entry, _allocations(taken), left, baseline_pick.alternatives)
        )
    return picks, best_key[1]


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
            )
            by_shop.setdefault(a.offer.shop, []).append(line)

    groups: list[ShoppingGroup] = []
    for shop, lines in by_shop.items():
        # Stable, readable order within a shop: cheapest first, then by name.
        lines.sort(key=lambda l: (l.unit_price_czk, l.name.lower()))
        groups.append(
            ShoppingGroup(
                shop=shop,
                lines=lines,
                items_count=len(lines),
                cards_count=sum(l.quantity for l in lines),
                subtotal_czk=_money(sum(l.subtotal_czk for l in lines)),
            )
        )

    # Most cards / largest spend first — the "primary shop" surfaces at the top.
    groups.sort(key=lambda g: (-g.subtotal_czk, -g.cards_count, g.shop))
    return groups
