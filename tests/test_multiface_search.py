from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.scryfall import ScryfallClient
from cz_mtg_compare.service import CardCompareService

from ._factories import StubAdapter, make_offer

DFC = "Delver of Secrets // Insectile Aberration"
FRONT = "Delver of Secrets"
NAMED = "https://api.scryfall.com/cards/named"


def _service(tmp_path: Path, *adapters: StubAdapter) -> CardCompareService:
    return CardCompareService(
        aggregator=Aggregator(list(adapters)),
        scryfall=ScryfallClient(cache_dir=tmp_path),
    )


def _card(name: str, layout: str) -> httpx.Response:
    return httpx.Response(200, json={"object": "card", "name": name, "layout": layout})


@pytest.mark.asyncio
async def test_dfc_queries_both_names_merges_and_dedupes(tmp_path: Path):
    shared = make_offer("tolarie", DFC, 10, url="https://example.com/a")
    only_front = make_offer("tolarie", FRONT, 12, url="https://example.com/b")
    shop = StubAdapter(
        "tolarie",
        table={DFC: [shared], FRONT: [shared.model_copy(), only_front]},
    )
    service = _service(tmp_path, shop)
    with respx.mock:
        route = respx.get(NAMED).mock(return_value=_card(DFC, "transform"))
        result = await service.compare_card(DFC)
        legacy = await service.search_card(DFC)

    assert route.call_count == 1  # second lookup served by disk cache
    assert [o.price_czk for o in result.offers] == [10, 12]
    assert len(legacy) == 2
    assert result.query.name == DFC
    assert len(result.shops) == 1
    assert result.shops[0].status == "success"
    assert result.shops[0].offer_count == 2
    assert shop.call_count == 2  # full + front once; legacy call hits the TTL cache


@pytest.mark.asyncio
async def test_split_card_single_query(tmp_path: Path):
    shop = StubAdapter("tolarie", table={"Fire // Ice": [make_offer("tolarie", "Fire // Ice")]})
    service = _service(tmp_path, shop)
    with respx.mock:
        respx.get(NAMED).mock(return_value=_card("Fire // Ice", "split"))
        result = await service.compare_card("Fire // Ice")
    assert shop.call_count == 1
    assert len(result.offers) == 1


@pytest.mark.asyncio
async def test_scryfall_down_falls_back_to_single_query(tmp_path: Path):
    shop = StubAdapter("tolarie", table={DFC: [make_offer("tolarie", DFC)]})
    service = _service(tmp_path, shop)
    with respx.mock:
        respx.get(NAMED).mock(side_effect=httpx.ConnectError("down"))
        result = await service.compare_card(DFC)
    assert shop.call_count == 1
    assert len(result.offers) == 1


@pytest.mark.asyncio
async def test_unknown_card_falls_back_to_single_query(tmp_path: Path):
    shop = StubAdapter("tolarie", table={DFC: [make_offer("tolarie", DFC)]})
    service = _service(tmp_path, shop)
    with respx.mock:
        respx.get(NAMED).mock(return_value=httpx.Response(404, json={"object": "error"}))
        await service.compare_card(DFC)
    assert shop.call_count == 1


@pytest.mark.asyncio
async def test_plain_name_adds_no_front_face_query(tmp_path: Path):
    shop = StubAdapter("tolarie", table={"lightning bolt": [make_offer("tolarie")]})
    service = _service(tmp_path, shop)
    with respx.mock(assert_all_called=False) as router:
        route = router.get(NAMED).mock(return_value=_card("x", "transform"))
        await service.compare_card("Lightning Bolt")
        await service.search_card("Lightning Bolt")
    assert route.call_count == 1  # one exact lookup (name filter); second served by disk cache
    assert shop.call_count == 1  # no front-face sub-query; second call served by TTL cache


@pytest.mark.asyncio
async def test_status_one_row_per_shop_with_one_subquery_failing():
    class HalfBroken(StubAdapter):
        async def search(self, query):
            if query.name == FRONT:
                raise RuntimeError("boom")
            return await super().search(query)

    ok = StubAdapter("cernyrytir", table={DFC: [], FRONT: [make_offer("cernyrytir", FRONT, 5)]})
    half = HalfBroken("tolarie", table={DFC: [make_offer("tolarie", DFC, 7)]})
    dead = StubAdapter("manaleak", raise_exc=RuntimeError("x"))
    agg = Aggregator([ok, half, dead])
    from cz_mtg_compare.models import SearchQuery

    result = await agg.search_with_status(SearchQuery(name=DFC), extra_names=[FRONT])

    by_shop = {s.shop: s for s in result.shops}
    assert len(result.shops) == 3
    assert by_shop["cernyrytir"].status == "success"
    assert by_shop["cernyrytir"].offer_count == 1
    assert by_shop["tolarie"].status == "success"  # one sub-query succeeded
    assert by_shop["tolarie"].offer_count == 1
    assert by_shop["manaleak"].status == "error"  # all sub-queries failed
    assert by_shop["manaleak"].error is not None
    assert result.status == "partial"
    assert [o.price_czk for o in result.offers] == [5, 7]
