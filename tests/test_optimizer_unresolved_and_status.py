"""Unresolved bulk names (tokens, short names, Scryfall outage) and per-shop run status."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from cz_mtg_compare import optimizer as optimizer_mod
from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.http_client import HostPaused
from cz_mtg_compare.models import SearchQuery
from cz_mtg_compare.name_match import unresolved_offer_matches
from cz_mtg_compare.optimizer import DecklistOptimizer
from cz_mtg_compare.service import CardCompareService

from ._factories import FakeScryfall as _FakeScryfall
from ._factories import StubAdapter, make_offer
from ._factories import fake_card as _card


@pytest.mark.parametrize(
    ("offer", "typed", "expected"),
    [
        ("Ragavan, Nimble Pilferer", "Ragavan", True),
        ("Ragavan Token (R 2/1) // Treasure Token", "Ragavan", False),
        ("Treasure Token", "Treasure", False),
        ("Jace's Ingenuity", "Jace", False),
        ("Wall of Swords", "swords", False),
        ("Fire // Ice", "Fire", True),
        ("Fire // Ice", "ice", False),  # back faces never match
        ("Fire // Ice (V.2)", "fire // ice", True),
        ("Lightning Bolt [Foil]", "lightning bolt", True),
        ("Lightning Bolt Token", "Lightning Bolt", False),
        ("Lightning Bolts", "Lightning Bolt", False),
        ("anything", "", False),
        ("Emeritus of Conflict // Lightning Bolt", "Lightning Bolt", False),
        ("Delver of Secrets", "Delver of Secrets // Insectile Aberration", True),
        ("Delver of Secrets // Insectile Aberration", "Delver of Secrets", True),
        ("Fire // Flood", "Fire // Ice", False),
        ("Jace, the Mind Sculptor", "Jace the Mind Sculptor", True),
        ("Urza's Saga", "Urzas Saga", True),
        ("Lightning Bolt", "Lightning Bolt [M11]", True),
    ],
)
def test_unresolved_offer_matches(offer, typed, expected):
    assert unresolved_offer_matches(offer, typed) is expected


def _svc(table, scry):
    return CardCompareService(aggregator=Aggregator([StubAdapter("tolarie", table=table)]), scryfall=scry)


async def test_unresolved_short_names_buy_the_card_never_a_token_or_another_card():
    table = {
        "Ragavan": [
            make_offer(name="Ragavan Token (R 2/1) // Treasure Token", price=5),
            make_offer(name="Ragavan, Nimble Pilferer", price=1000),
        ],
        "Jace": [make_offer(name="Jace's Ingenuity", price=9)],
        "swords": [make_offer(name="Wall of Swords", price=1)],
    }
    # Scryfall resolves "Ragavan" to a token only: unresolved in the bulk search.
    scry = _FakeScryfall(exact={"ragavan": _card("Ragavan", "token")})
    result = await _svc(table, scry).optimize_decklist("4 Ragavan\n1 Jace\n1 swords")
    picks = {p.name: p for p in result.picks}
    assert picks["Ragavan"].chosen.card_name == "Ragavan, Nimble Pilferer"
    assert picks["Ragavan"].chosen_total_czk == 1000  # stub stock is 1
    assert picks["Jace"].missing and picks["swords"].missing


async def test_scryfall_outage_still_finds_full_names():
    table = {
        "Lightning Bolt": [make_offer(name="Lightning Bolt", price=12), make_offer(name="Lightning Bolt Token", price=1)],
        "Fire // Ice": [make_offer(name="Fire // Ice", price=20)],
    }
    scry = _FakeScryfall(fail_collection=True)
    result = await _svc(table, scry).optimize_decklist("1 Lightning Bolt\n1 Fire // Ice")
    assert [p.chosen.card_name for p in result.picks] == ["Lightning Bolt", "Fire // Ice"]
    assert result.cheapest_split_total_czk == 32


async def test_optimizer_without_resolver_keeps_offers_unfiltered():
    agg = Aggregator([StubAdapter("tolarie", table={"A": [make_offer(name="Something Else", price=3)]})])
    result = await DecklistOptimizer(agg).optimize("1 A")
    assert result.picks[0].chosen.card_name == "Something Else"


# --- shop_status -------------------------------------------------------------

class _FailsFor(StubAdapter):
    """Raises for the named queries, answers the others."""

    def __init__(self, shop, fail_names):
        super().__init__(shop, offers=[make_offer(shop=shop, name="A"), make_offer(shop=shop, name="B")])
        self._fail = fail_names
        self.asked: list[str] = []

    async def search(self, query: SearchQuery):
        self.asked.append(query.name)
        if query.name in self._fail:
            raise httpx.ConnectError("down")
        return [o for o in await super().search(query) if o.card_name == query.name]


async def test_shop_status_success_error_and_failed_cards():
    agg = Aggregator([StubAdapter("tolarie", offers=[make_offer(name="A"), make_offer(name="B")]), _FailsFor("najada", {"B"})])
    result = await DecklistOptimizer(agg).optimize("1 A\n1 B")
    status = {s.shop: s for s in result.shop_status}
    assert status["tolarie"].status == "success" and status["tolarie"].failed_cards == 0
    assert status["najada"].status == "error" and status["najada"].failed_cards == 1
    assert [s.shop for s in result.shop_status] == ["tolarie", "najada"]


async def test_shop_status_unavailable_when_breaker_skipped_the_shop():
    broken = StubAdapter("najada", raise_exc=httpx.ConnectError("down"))
    agg = Aggregator([StubAdapter("tolarie", offers=[make_offer(name="A")]), broken], failure_threshold=1)
    await agg.search_with_status(SearchQuery(name="warm"))  # opens najada's breaker
    result = await DecklistOptimizer(agg).optimize("1 A\n1 B")
    status = {s.shop: s for s in result.shop_status}
    assert status["najada"].status == "unavailable" and status["najada"].failed_cards == 2
    assert status["tolarie"].status == "success"


class _SlowFor(StubAdapter):
    """Sleeps past the patched per-shop timeout for the named queries."""

    def __init__(self, shop, slow_names):
        super().__init__(shop, offers=[make_offer(shop=shop, name=n, url=f"https://example.com/{shop}/{n}") for n in "ABCDEF"])
        self._slow = slow_names
        self.asked: list[str] = []

    async def search(self, query: SearchQuery):
        self.asked.append(query.name)
        if query.name in self._slow:
            await asyncio.sleep(1)
        return [o for o in await super().search(query) if o.card_name == query.name]


DECK = "\n".join(f"1 {n}" for n in "ABCDEF")


async def test_slow_shop_is_skipped_for_the_rest_of_the_list(monkeypatch):
    import cz_mtg_compare.aggregator as agg_mod

    monkeypatch.setattr(agg_mod, "PER_SHOP_TIMEOUT_S", 0.05)
    monkeypatch.setenv("CZ_MTG_OPTIMIZE_CONCURRENCY", "1")  # cards in deck order
    slow = _SlowFor("najada", set("ABCDEF"))
    fast = _SlowFor("tolarie", set())
    result = await DecklistOptimizer(Aggregator([fast, slow])).optimize(DECK)
    assert slow.asked == ["A", "B"]  # SLOW_SHOP_TIMEOUTS = 2, then never asked again
    assert fast.asked == list("ABCDEF")
    status = {s.shop: s for s in result.shop_status}
    assert status["najada"].status == "error" and status["najada"].failed_cards == 6
    assert status["tolarie"].status == "success"
    assert result.unique_cards == 6 and not result.cheapest_split_missing


async def test_two_read_timeouts_cut_the_shop_off_without_a_retry(monkeypatch):
    class _ReadTimesOut(StubAdapter):
        def __init__(self):
            super().__init__("najada")
            self.asked = []

        async def search(self, query):
            self.asked.append(query.name)
            if query.name != "A":  # answered once, so other errors would be retried
                raise httpx.ReadTimeout("slow")
            return [make_offer("najada", query.name)]

    monkeypatch.setenv("CZ_MTG_OPTIMIZE_CONCURRENCY", "1")
    slow = _ReadTimesOut()
    aggregator = Aggregator([_SlowFor("tolarie", set()), slow], failure_threshold=99)
    result = await DecklistOptimizer(aggregator).optimize(DECK)
    assert slow.asked == ["A", "B", "C"]
    status = {s.shop: s for s in result.shop_status}
    assert status["najada"].failed_cards == 5


async def test_one_stall_of_all_requests_in_flight_does_not_cut_healthy_shops_off():
    """Six cards run at once; a stall hits them all, everything later answers."""

    class _Stalls(StubAdapter):
        def __init__(self, shop):
            super().__init__(shop)
            self.asked = 0

        async def search(self, query):
            self.asked += 1
            if self.asked <= 6:
                await asyncio.sleep(0.02)
                raise httpx.ReadTimeout("stalled")
            return [make_offer(self.shop_id, query.name)]

    deck = "\n".join(f"1 {n}" for n in "ABCDEFGHIJKL")
    result = await DecklistOptimizer(Aggregator([_Stalls("najada"), _Stalls("tolarie")])).optimize(deck)
    assert {s.shop: s.failed_cards for s in result.shop_status} == {"najada": 0, "tolarie": 0}


@pytest.mark.parametrize(("pause", "waited", "failed"), [(6.0, 6.0, 0), (30.0, 0.0, 4)])
async def test_retry_waits_out_a_short_429_pause(monkeypatch, pause, waited, failed):
    now = [1000.0]
    slept = []
    real_sleep = asyncio.sleep

    async def sleep(seconds):
        if seconds:
            slept.append(seconds)
            now[0] += seconds
        await real_sleep(0)

    class _Paused(StubAdapter):
        until = None

        async def search(self, query):
            if query.name in "AB":
                return [make_offer("najada", query.name)]
            if self.until is None:
                self.until = now[0] + pause
            if now[0] < self.until:
                raise HostPaused("wait", self.until - now[0])
            return [make_offer("najada", query.name)]

    monkeypatch.setenv("CZ_MTG_OPTIMIZE_CONCURRENCY", "1")
    monkeypatch.setattr(optimizer_mod.asyncio, "sleep", sleep)
    aggregator = Aggregator([_SlowFor("tolarie", set()), _Paused("najada")], time_func=lambda: now[0])
    result = await DecklistOptimizer(aggregator).optimize(DECK)
    assert sum(slept) == pytest.approx(waited)
    assert {s.shop: s.failed_cards for s in result.shop_status}["najada"] == failed


async def test_one_timeout_or_other_errors_keep_the_shop_in_the_list(monkeypatch):
    import cz_mtg_compare.aggregator as agg_mod

    monkeypatch.setattr(agg_mod, "PER_SHOP_TIMEOUT_S", 0.05)
    monkeypatch.setenv("CZ_MTG_OPTIMIZE_CONCURRENCY", "1")
    once = _SlowFor("najada", {"B"})
    failing = _FailsFor("tolarie", set("ABCDEF"))  # connection errors are not timeouts
    result = await DecklistOptimizer(Aggregator([once, failing], failure_threshold=99)).optimize(DECK)
    assert once.asked == list("ABCDEF")
    assert failing.asked == list("ABCDEF")
    status = {s.shop: s for s in result.shop_status}
    assert status["najada"].failed_cards == 1
    assert status["tolarie"].failed_cards == 6


async def test_slow_shop_still_answers_from_the_cache(monkeypatch):
    import cz_mtg_compare.aggregator as agg_mod

    monkeypatch.setattr(agg_mod, "PER_SHOP_TIMEOUT_S", 0.05)
    monkeypatch.setenv("CZ_MTG_OPTIMIZE_CONCURRENCY", "1")
    slow = _SlowFor("najada", {"A", "B"})
    agg = Aggregator([_SlowFor("tolarie", set()), slow])
    for name in "CDEF":  # earlier searches (other users) filled the shared cache
        await agg.search_with_status(SearchQuery(name=name, in_stock_only=True), shops=["najada"])
    result = await DecklistOptimizer(agg).optimize(DECK)
    assert slow.asked == ["C", "D", "E", "F", "A", "B"]
    status = {s.shop: s for s in result.shop_status}
    assert status["najada"].failed_cards == 2
    bundle = next(b for b in result.per_shop_bundles if b.shop == "najada")
    assert bundle.covered_cards == 4


async def test_slow_shop_cutoff_with_an_allow_list_of_only_that_shop(monkeypatch):
    import cz_mtg_compare.aggregator as agg_mod

    monkeypatch.setattr(agg_mod, "PER_SHOP_TIMEOUT_S", 0.05)
    monkeypatch.setenv("CZ_MTG_OPTIMIZE_CONCURRENCY", "1")
    slow = _SlowFor("najada", set("ABCDEF"))
    result = await DecklistOptimizer(Aggregator([_SlowFor("tolarie", set()), slow])).optimize(DECK, shops=["najada"])
    assert slow.asked == ["A", "B"]
    assert [(s.shop, s.failed_cards) for s in result.shop_status] == [("najada", 6)]


async def test_shop_status_respects_shop_filters_and_empty_list_means_all():
    agg = Aggregator([StubAdapter("tolarie", offers=[]), StubAdapter("najada", offers=[])])
    only = await DecklistOptimizer(agg).optimize("1 A", shops=["najada"])
    assert [s.shop for s in only.shop_status] == ["najada"]
    denied = await DecklistOptimizer(agg).optimize("1 A", exclude_shops=["najada"])
    assert [s.shop for s in denied.shop_status] == ["tolarie"]
    everything = await DecklistOptimizer(agg).optimize("1 A", shops=[])
    assert {s.shop for s in everything.shop_status} == {"tolarie", "najada"}


# --- ambiguous legend shorthand ---------------------------------------------

async def test_ambiguous_shorthand_buys_nothing_single_shorthand_still_buys():
    table = {
        "Jace": [
            make_offer(name="Jace, the Mind Sculptor", price=800),
            make_offer(name="Jace, Cunning Castaway", price=5),
        ],
        "Atraxa": [
            make_offer(name="Atraxa, Grand Unifier", price=90),
            make_offer(name="Atraxa, Praetors' Voice", price=60),
        ],
        "Ragavan": [make_offer(name="Ragavan, Nimble Pilferer", price=1000)],
        "Fire": [make_offer(name="Fire // Ice", price=20), make_offer(name="Fire, Something", price=1)],
    }
    result = await _svc(table, _FakeScryfall()).optimize_decklist("1 Jace\n1 Atraxa\n1 Ragavan\n1 Fire")
    picks = {p.name: p for p in result.picks}
    assert picks["Jace"].missing and picks["Atraxa"].missing
    assert picks["Ragavan"].chosen.card_name == "Ragavan, Nimble Pilferer"
    assert picks["Fire"].chosen.card_name == "Fire // Ice"  # exact beats shorthand


async def test_outage_does_not_buy_the_back_face_card():
    table = {"Lightning Bolt": [
        make_offer(name="Emeritus of Conflict // Lightning Bolt", price=5),
        make_offer(name="Lightning Bolt", price=12),
    ]}
    result = await _svc(table, _FakeScryfall(fail_collection=True)).optimize_decklist("1 Lightning Bolt")
    assert result.picks[0].chosen.price_czk == 12


# --- traderonline token listings, bulk legend shorthand ----------------------

@pytest.mark.parametrize(
    "listing",
    ["Ragavan // Schatz", "Ragavan // Treasure", "Ragavan / Schatz - Spielstein",
     "Ragavan Jeton", "Ragavan Gettone", "Ragavan Ficha", "Ragavan Žeton"],
)
def test_token_listings_in_other_languages_never_match(listing):
    assert unresolved_offer_matches(listing, "Ragavan") is False


def test_back_face_rule_needs_the_typed_front_face():
    assert unresolved_offer_matches("Ragavan // Treasure", "Ragavan") is False
    assert unresolved_offer_matches("Fire // Ice", "Fire") is True


async def test_bulk_shorthand_resolves_token_name_to_the_legend():
    table = {"Ragavan, Nimble Pilferer": [
        make_offer(name="Ragavan, Nimble Pilferer", price=999),
        make_offer(name="Ragavan // Treasure", price=48),
        make_offer(name="Ragavan", price=1),
    ]}
    scry = _FakeScryfall(
        exact={"ragavan": _card("Ragavan", "token")},
        completions={"Ragavan": ["Ragavan Token", "Ragavan, Nimble Pilferer"]},
        resolvable={"ragavan, nimble pilferer": _card("Ragavan, Nimble Pilferer")},
    )
    result = await _svc(table, scry).optimize_decklist("1 Ragavan")
    assert result.picks[0].chosen.card_name == "Ragavan, Nimble Pilferer"
    assert result.picks[0].chosen.price_czk == 999


async def test_bulk_does_not_guess_ambiguous_or_non_shorthand_names():
    table = {"Jace": [make_offer(name="Jace's Ingenuity", price=9)]}
    scry = _FakeScryfall(
        completions={"Jace": ["Jace, the Mind Sculptor", "Jace, Cunning Castaway", "Jace's Ingenuity"],
                     "swords": ["Swords to Plowshares"]},
        resolvable={"swords to plowshares": _card("Swords to Plowshares")},
    )
    svc = _svc(table, scry)
    out = await svc._resolve_decklist_names(["Jace", "swords"])
    assert out == {}
    assert scry.autocomplete_calls == ["Jace", "swords"]  # no typo prefix lookups
    failing = _svc(table, _FakeScryfall(autocomplete_error=RuntimeError("429")))
    assert await failing._resolve_decklist_names(["Jace"]) == {}
