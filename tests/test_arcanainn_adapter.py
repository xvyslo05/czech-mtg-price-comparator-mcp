from __future__ import annotations

import httpx
import pytest
import respx

from cz_mtg_compare import fx
from cz_mtg_compare.adapters.arcanainn import (
    SUGGEST_ENDPOINT,
    ArcanaInnAdapter,
)
from cz_mtg_compare.models import Condition, SearchQuery


@pytest.fixture
def adapter() -> ArcanaInnAdapter:
    return ArcanaInnAdapter(ron_to_czk=5.0)


@pytest.mark.asyncio
async def test_parses_plasma_bolt_foil_and_normal(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("arcanainn_plasma_bolt_suggest.json"),
        SearchQuery(name="Plasma Bolt", in_stock_only=False),
    )

    assert len(offers) == 2
    by_foil = {o.foil: o for o in offers}
    assert set(by_foil) == {True, False}
    normal = by_foil[False]
    assert normal.shop == "arcanainn"
    assert normal.card_name == "Plasma Bolt"
    assert normal.edition == "Edge of Eternities"
    assert normal.condition is Condition.NM
    assert normal.currency == "RON"
    assert normal.price_native == 2.49
    assert normal.price_czk == round(2.49 * 5.0, 2)
    assert normal.stock_qty == 1
    assert normal.url == "https://arcanainn.ro/products/plasma-bolt-152"
    assert by_foil[True].url == "https://arcanainn.ro/products/plasma-bolt-152-foil"


@pytest.mark.asyncio
async def test_fuzzy_results_without_exact_name_are_dropped(load_fixture, adapter):
    # Shopify predictive search returned 10 fuzzy hits, none named Lightning Bolt.
    offers = await adapter.parse(
        load_fixture("arcanainn_lightning_bolt_suggest.json"),
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )
    assert offers == []


@pytest.mark.asyncio
async def test_substring_name_match_strips_collector_number(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("arcanainn_lightning_bolt_suggest.json"),
        SearchQuery(name="Lightning", in_stock_only=False),
    )
    names = {o.card_name for o in offers}
    assert "Lightning Axe" in names
    assert "Electro's Bolt" not in names
    assert all(not n[-1].isdigit() for n in names)


@pytest.mark.asyncio
async def test_edition_filter(load_fixture, adapter):
    payload = load_fixture("arcanainn_lightning_bolt_suggest.json")
    hit = await adapter.parse(
        payload,
        SearchQuery(name="Lightning", edition="Jumpstart 2022", in_stock_only=False),
    )
    assert [o.card_name for o in hit] == ["Lightning Axe"]
    miss = await adapter.parse(
        payload,
        SearchQuery(name="Lightning", edition="Zendikar", in_stock_only=False),
    )
    assert miss == []


@pytest.mark.asyncio
async def test_in_stock_only_drops_unavailable(load_fixture, adapter):
    import json

    payload = json.loads(load_fixture("arcanainn_plasma_bolt_suggest.json"))
    payload["resources"]["results"]["products"][0]["available"] = False
    text = json.dumps(payload)
    in_stock = await adapter.parse(text, SearchQuery(name="Plasma Bolt"))
    everything = await adapter.parse(
        text, SearchQuery(name="Plasma Bolt", in_stock_only=False)
    )
    assert len(in_stock) == 1 and in_stock[0].stock_qty == 1
    assert len(everything) == 2
    assert sorted(o.stock_qty for o in everything) == [0, 1]


@pytest.mark.asyncio
async def test_empty_and_malformed_payloads(load_fixture, adapter):
    query = SearchQuery(name="Sol Ring")
    assert await adapter.parse(load_fixture("arcanainn_sol_ring_suggest.json"), query) == []
    assert await adapter.parse("", query) == []
    assert await adapter.parse("not json", query) == []
    assert await adapter.parse('{"resources": []}', query) == []


@pytest.mark.asyncio
async def test_non_mtg_or_non_singles_skipped(load_fixture, adapter):
    import json

    payload = json.loads(load_fixture("arcanainn_plasma_bolt_suggest.json"))
    products = payload["resources"]["results"]["products"]
    products[0]["type"] = "Sealed"
    products[1]["tags"] = [t for t in products[1]["tags"] if t != "mtg"]
    offers = await adapter.parse(
        json.dumps(payload), SearchQuery(name="Plasma Bolt", in_stock_only=False)
    )
    assert offers == []


@pytest.mark.asyncio
async def test_default_rate_when_fx_unknown():
    assert ArcanaInnAdapter()._ron_to_czk == fx.STATIC_DEFAULTS["RON"]  # noqa: SLF001


@pytest.mark.asyncio
@respx.mock
async def test_search_hits_suggest_endpoint(load_fixture, adapter):
    route = respx.get(SUGGEST_ENDPOINT).mock(
        return_value=httpx.Response(
            200, text=load_fixture("arcanainn_plasma_bolt_suggest.json")
        )
    )
    offers = await adapter.search(SearchQuery(name="Plasma Bolt"))

    assert route.call_count == 1
    params = route.calls.last.request.url.params
    assert params["q"] == "Plasma Bolt"
    assert params["resources[type]"] == "product"
    assert params["resources[limit]"] == "10"
    assert len(offers) == 2


@pytest.mark.asyncio
@respx.mock
async def test_search_raises_on_http_error(adapter):
    respx.get(SUGGEST_ENDPOINT).mock(return_value=httpx.Response(503))
    with pytest.raises(httpx.HTTPStatusError):
        await adapter.search(SearchQuery(name="Plasma Bolt"))
