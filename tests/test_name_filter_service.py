from __future__ import annotations

import httpx
import pytest

from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.scryfall import CardInfo
from cz_mtg_compare.service import CardCompareService

from ._factories import StubAdapter, make_offer


class FakeScryfall:
    def __init__(self, card: CardInfo | None, printed: set[str] | Exception = frozenset()) -> None:
        self.card = card
        self.printed = printed
        self.resolve_calls = 0

    def cached(self, name):
        return None

    async def resolve(self, name, *, exact=False):
        self.resolve_calls += 1
        if isinstance(self.card, Exception):
            raise self.card
        return self.card

    async def printed_names(self, name):
        if isinstance(self.printed, Exception):
            raise self.printed
        return set(self.printed)


def _service(scryfall, *adapters) -> CardCompareService:
    return CardCompareService(aggregator=Aggregator(list(adapters)), scryfall=scryfall)


def _tundra_shops():
    good = make_offer("tolarie", "Tundra", 100)
    noise = make_offer("tolarie", "Tundra Wolves", 5, url="https://example.com/w")
    only_noise = make_offer("najada", "Tundra Fumarole (Extended Art)", 7)
    deco = make_offer("najada", "Tundra (GD)", 120, url="https://example.com/gd")
    return (
        StubAdapter("tolarie", offers=[good, noise]),
        StubAdapter("najada", offers=[only_noise, deco]),
        StubAdapter("manaleak", offers=[make_offer("manaleak", "Zootopia - Tundratown", 3)]),
    )


@pytest.mark.asyncio
async def test_exact_name_filters_and_recomputes_counts_and_status():
    svc = _service(FakeScryfall(CardInfo(name="Tundra", layout="normal")), *_tundra_shops())
    result = await svc.compare_card("Tundra")

    assert [o.card_name for o in result.offers] == ["Tundra", "Tundra (GD)"]
    by_shop = {s.shop: s for s in result.shops}
    assert by_shop["tolarie"].offer_count == 1
    assert by_shop["najada"].offer_count == 1
    assert by_shop["manaleak"].offer_count == 0
    assert by_shop["manaleak"].status == "success"
    assert result.status == "success"
    legacy = await svc.search_card("Tundra")
    assert [o.card_name for o in legacy] == ["Tundra", "Tundra (GD)"]


@pytest.mark.asyncio
async def test_everything_filtered_gives_no_results():
    shop = StubAdapter("tolarie", offers=[make_offer("tolarie", "Tundra Wolves")])
    svc = _service(FakeScryfall(CardInfo(name="Tundra")), shop)
    result = await svc.compare_card("Tundra")

    assert result.offers == []
    assert result.status == "no_results"
    assert result.shops[0].offer_count == 0


@pytest.mark.asyncio
async def test_failed_shop_keeps_partial_status_and_error_row():
    ok = StubAdapter("tolarie", offers=[make_offer("tolarie", "Tundra Wolves")])
    dead = StubAdapter("najada", raise_exc=RuntimeError("x"))
    svc = _service(FakeScryfall(CardInfo(name="Tundra")), ok, dead)
    result = await svc.compare_card("Tundra")

    assert result.status == "partial"
    assert {s.shop: s.status for s in result.shops} == {"tolarie": "success", "najada": "error"}


@pytest.mark.asyncio
async def test_unresolved_query_keeps_only_offers_with_the_typed_name():
    shop = StubAdapter(
        "tolarie",
        offers=[
            make_offer("tolarie", "Tundra Wolves"),
            make_offer("tolarie", "Tundr", url="https://example.com/t"),
        ],
    )
    svc = _service(FakeScryfall(None), shop)
    result = await svc.compare_card("tundr")

    assert [o.card_name for o in result.offers] == ["Tundr"]
    assert result.shops[0].offer_count == 1
    assert result.status == "success"


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [httpx.ConnectError("down"), TimeoutError()])
async def test_scryfall_failure_filters_by_typed_name(exc):
    shop = StubAdapter(
        "tolarie",
        offers=[
            make_offer("tolarie", "Tundra Wolves"),
            make_offer("tolarie", "Tundra", url="https://example.com/t"),
        ],
    )
    svc = _service(FakeScryfall(exc), shop)
    result = await svc.compare_card("Tundra")

    assert [o.card_name for o in result.offers] == ["Tundra"]


@pytest.mark.asyncio
async def test_printed_names_failure_falls_back_to_english_targets():
    shop = StubAdapter(
        "tolarie",
        offers=[make_offer("tolarie", "Lightning Bolt"), make_offer("tolarie", "Blitzschlag", url="https://example.com/b")],
    )
    svc = _service(FakeScryfall(CardInfo(name="Lightning Bolt"), httpx.ConnectError("down")), shop)
    result = await svc.compare_card("Lightning Bolt")

    assert [o.card_name for o in result.offers] == ["Lightning Bolt"]


@pytest.mark.asyncio
async def test_foreign_printed_name_is_kept():
    shop = StubAdapter(
        "tolarie",
        offers=[
            make_offer("tolarie", "Lightning Bolt"),
            make_offer("tolarie", "Blitzschlag", url="https://example.com/b"),
            make_offer("tolarie", "Lightning Axe", url="https://example.com/a"),
        ],
    )
    svc = _service(FakeScryfall(CardInfo(name="Lightning Bolt"), {"Blitzschlag"}), shop)
    result = await svc.compare_card("Lightning Bolt")

    assert sorted(o.card_name for o in result.offers) == ["Blitzschlag", "Lightning Bolt"]


@pytest.mark.asyncio
async def test_front_face_is_a_target_for_transform_cards():
    dfc = "Delver of Secrets // Insectile Aberration"
    shop = StubAdapter(
        "tolarie",
        table={
            dfc: [make_offer("tolarie", "Delver of Secrets (showcase)", 9)],
            "Delver of Secrets": [make_offer("tolarie", "Delver of Secrets", 8, url="https://example.com/f")],
        },
    )
    fake = FakeScryfall(CardInfo(name=dfc, layout="transform"))
    svc = _service(fake, shop)
    result = await svc.compare_card(dfc)

    assert sorted(o.card_name for o in result.offers) == ["Delver of Secrets", "Delver of Secrets (showcase)"]
    assert fake.resolve_calls == 1  # one resolve serves query expansion and filtering


@pytest.mark.asyncio
async def test_split_card_requires_full_name():
    shop = StubAdapter(
        "tolarie",
        offers=[make_offer("tolarie", "Fire // Ice"), make_offer("tolarie", "Fire", url="https://example.com/f")],
    )
    svc = _service(FakeScryfall(CardInfo(name="Fire // Ice", layout="split")), shop)
    result = await svc.compare_card("Fire // Ice")

    assert [o.card_name for o in result.offers] == ["Fire // Ice"]
