from __future__ import annotations

import pytest

from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.models import SearchQuery
from cz_mtg_compare.scryfall import CardInfo, CardPrint
from cz_mtg_compare.service import CardCompareService

from ._factories import StubAdapter, make_offer


class FakeScryfall:
    def __init__(self, card: CardInfo | None, prints=None) -> None:
        self.card = card
        self._prints = prints
        self.prints_calls = 0

    def cached(self, name):
        return None

    async def resolve(self, name, *, exact=False):
        if isinstance(self.card, Exception):
            raise self.card
        return self.card

    async def printed_names(self, name):
        return set()

    async def prints(self, name):
        self.prints_calls += 1
        if isinstance(self._prints, Exception):
            raise self._prints
        return list(self._prints or [])


class RecordingAdapter(StubAdapter):
    queries: list[SearchQuery]

    async def search(self, query):
        self.queries = [*getattr(self, "queries", []), query]
        return await super().search(query)


def _bolt_shops():
    return (
        RecordingAdapter(
            "bazaarofmagic",
            offers=[
                make_offer("bazaarofmagic", "Lightning Bolt", 900, edition="Revised"),
                make_offer("bazaarofmagic", "Lightning Bolt", 20, edition="Magic 2010", url="https://example.com/b2"),
            ],
        ),
        RecordingAdapter(
            "playin",
            offers=[
                make_offer("playin", "Lightning Bolt", 800, edition="Revised - 3th Edition", set_code="3ED"),
                make_offer("playin", "Lightning Bolt", 700, edition="Whatever", set_code="3ED", url="https://example.com/p2"),
            ],
        ),
        RecordingAdapter("faraos", offers=[make_offer("faraos", "Lightning Bolt", 30, edition="Unlimited Edition")]),
    )


def _service(scryfall, *adapters):
    return CardCompareService(aggregator=Aggregator(list(adapters)), scryfall=scryfall)


@pytest.mark.asyncio
async def test_edition_filtered_centrally_with_counts_and_status():
    shops = _bolt_shops()
    prints = [CardPrint(set_code="3ED", set_name="Revised Edition")]
    svc = _service(FakeScryfall(CardInfo(name="Lightning Bolt"), prints), *shops)
    result = await svc.compare_card("Lightning Bolt", edition="Revised Edition")

    assert sorted(o.price_czk for o in result.offers) == [700, 800, 900]
    counts = {s.shop: s.offer_count for s in result.shops}
    assert counts == {"bazaarofmagic": 1, "playin": 2, "faraos": 0}
    assert result.status == "success"
    # the shops never see the edition (shared aggregator cache with plain searches)
    assert all(q.edition is None for s in shops for q in s.queries)
    assert result.query.edition is None


@pytest.mark.asyncio
async def test_edition_nothing_left_gives_no_results():
    svc = _service(FakeScryfall(CardInfo(name="Lightning Bolt")), *_bolt_shops())
    result = await svc.compare_card("Lightning Bolt", edition="Fourth Edition")
    assert result.offers == [] and result.status == "no_results"
    assert [o.edition for o in await svc.search_card("Lightning Bolt", edition="Unlimited")] == ["Unlimited Edition"]


@pytest.mark.asyncio
async def test_set_codes_from_printings_match_offers_by_code():
    prints = [
        CardPrint(set_code="3ED", set_name="Revised Edition"),
        CardPrint(set_code="M10", set_name="Magic 2010"),
    ]
    shop = RecordingAdapter(
        "playin", offers=[make_offer("playin", "Lightning Bolt", 5, edition="Odd Label", set_code="3ED")]
    )
    scry = FakeScryfall(CardInfo(name="Lightning Bolt"), prints)
    result = await _service(scry, shop).compare_card("Lightning Bolt", edition="Revised Edition")
    assert [o.price_czk for o in result.offers] == [5]
    assert scry.prints_calls == 1


@pytest.mark.asyncio
async def test_prints_failure_fails_open_to_name_matching():
    shop = RecordingAdapter(
        "playin",
        offers=[
            make_offer("playin", "Lightning Bolt", 5, edition="Odd Label", set_code="3ED"),
            make_offer("playin", "Lightning Bolt", 6, edition="Revised", url="https://example.com/r"),
        ],
    )
    scry = FakeScryfall(CardInfo(name="Lightning Bolt"), TimeoutError())
    result = await _service(scry, shop).compare_card("Lightning Bolt", edition="Revised Edition")
    assert [o.price_czk for o in result.offers] == [6]


@pytest.mark.asyncio
async def test_no_edition_skips_prints_lookup():
    scry = FakeScryfall(CardInfo(name="Lightning Bolt"))
    await _service(scry, *_bolt_shops()).compare_card("Lightning Bolt")
    assert scry.prints_calls == 0


@pytest.mark.asyncio
async def test_unresolved_name_filters_offers_to_typed_name():
    shop = StubAdapter(
        "tolarie",
        offers=[
            make_offer("tolarie", "Chain Lightning", 1),
            make_offer("tolarie", "Ball Lightning", 2, url="https://example.com/2"),
            make_offer("tolarie", "Lightning", 3, url="https://example.com/3"),
        ],
    )
    svc = _service(FakeScryfall(None), shop)
    result = await svc.compare_card("lightning")
    assert [o.card_name for o in result.offers] == ["Lightning"]
    assert result.shops[0].offer_count == 1

    gone = await _service(FakeScryfall(None), StubAdapter("tolarie", offers=[make_offer("tolarie", "Chain Lightning")])).compare_card("lightning")
    assert gone.offers == [] and gone.status == "no_results"


@pytest.mark.asyncio
async def test_unresolved_exact_name_still_returns_its_offers():
    shop = StubAdapter(
        "tolarie",
        offers=[
            make_offer("tolarie", "Lightning Bolt", 5),
            make_offer("tolarie", "Lightning Bolt (GD)", 4, url="https://example.com/gd"),
            make_offer("tolarie", "Lightning Bolt Token", 1, url="https://example.com/t"),
        ],
    )
    result = await _service(FakeScryfall(RuntimeError("down")), shop).compare_card("Lightning Bolt")
    assert sorted(o.price_czk for o in result.offers) == [4, 5]


@pytest.mark.asyncio
async def test_shop_code_unknown_to_scryfall_does_not_veto_name_match():
    # Cerny rytir codes "Archenemy: Nicol Bolas" ANB, Scryfall's printing is E01.
    shop = RecordingAdapter(
        "cernyrytir",
        offers=[
            make_offer("cernyrytir", "Lightning Bolt", 40, edition="Archenemy: Nicol Bolas", set_code="ANB"),
            make_offer(
                "cernyrytir", "Lightning Bolt", 25, edition="Commander Legends: Battle for Baldur's Gate",
                set_code="CLB", url="https://example.com/clb",
            ),
        ],
    )
    prints = [
        CardPrint(set_code="E01", set_name="Archenemy: Nicol Bolas"),
        CardPrint(set_code="CLB", set_name="Commander Legends: Battle for Baldur's Gate"),
    ]
    svc = _service(FakeScryfall(CardInfo(name="Lightning Bolt"), prints), shop)
    offers = await svc.search_card("Lightning Bolt", edition="Archenemy: Nicol Bolas")
    assert [o.set_code for o in offers] == ["ANB"]
    offers = await svc.search_card("Lightning Bolt", edition="Commander Legends")
    assert offers == []  # CLB belongs to another printing of the card
