from __future__ import annotations

import httpx
import pytest
import respx

from cz_mtg_compare.adapters.threeforone import ThreeForOneAdapter
from cz_mtg_compare.models import Condition, SearchQuery

SHOP = "https://shop.threeforonetrading.com"


@pytest.fixture
def adapter() -> ThreeForOneAdapter:
    return ThreeForOneAdapter(eur_to_czk=25.0)


def _q(name: str, **kw) -> SearchQuery:
    return SearchQuery(name=name, in_stock_only=False, **kw)


@pytest.mark.asyncio
async def test_multi_condition_variants(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("threeforone_lightning_bolt_international_product.js.json"),
        _q("Lightning Bolt"),
    )
    assert [o.condition for o in offers] == [
        Condition.NM, Condition.EX, Condition.GD, Condition.LP, Condition.PL,
    ]
    assert [o.stock_qty for o in offers] == [0, 0, 0, 1, 0]
    nm = offers[0]
    assert nm.card_name == "Lightning Bolt"
    assert nm.edition == "International Edition"
    assert nm.language == "English"
    assert nm.currency == "EUR"
    assert nm.price_native == 50.0  # 5000 cents
    assert nm.price_czk == 1250
    assert nm.shop_ref == "44471894442268"
    assert nm.url == f"{SHOP}/products/lightning-bolt-international-edition"
    assert not nm.foil


@pytest.mark.asyncio
async def test_in_stock_filter(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("threeforone_lightning_bolt_international_product.js.json"),
        SearchQuery(name="Lightning Bolt", in_stock_only=True),
    )
    assert len(offers) == 1
    assert offers[0].condition is Condition.LP


@pytest.mark.asyncio
async def test_condition_sku_variants(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("threeforone_lightning_bolt_beta_product.js.json"),
        _q("Lightning Bolt"),
    )
    assert [(o.condition, o.price_native) for o in offers] == [
        (Condition.EX, 355.0),
        (Condition.PL, 195.0),
    ]
    assert all(o.edition == "Beta" for o in offers)


@pytest.mark.asyncio
async def test_single_copy_foil_title(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("threeforone_foil_greaves_product.js.json"),
        _q("Lightning Greaves"),
    )
    assert len(offers) == 1
    o = offers[0]
    assert o.foil
    assert o.condition is Condition.NM
    assert o.edition == "Kaladesh Inventions"
    assert o.language == "English"
    assert o.price_native == 200.0


@pytest.mark.asyncio
async def test_single_copy_condition_from_title(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("threeforone_counterspell_playtest_product.js.json"),
        _q("Counterspell"),
    )
    assert len(offers) == 1
    assert offers[0].card_name == "Counterspell"  # "(SL PLAYTEST)" stripped
    assert offers[0].condition is Condition.EX


@pytest.mark.asyncio
async def test_graded_slab_excluded(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("threeforone_graded_greaves_product.js.json"),
        _q("Lightning Greaves"),
    )
    assert offers == []


@pytest.mark.asyncio
async def test_out_of_stock_single(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("threeforone_lightning_bolt_alpha_product.js.json"),
        _q("Lightning Bolt"),
    )
    assert len(offers) == 1 and offers[0].stock_qty == 0


@pytest.mark.asyncio
async def test_name_and_edition_filter(load_fixture, adapter):
    payload = load_fixture("threeforone_sol_ring_collectors_product.js.json")
    assert await adapter.parse(payload, _q("Lightning Bolt")) == []
    assert await adapter.parse(payload, _q("Sol Ring", edition="Beta")) == []
    assert len(await adapter.parse(payload, _q("Sol Ring", edition="Collectors"))) == 5


def test_suggest_filters_type_and_graded(load_fixture, adapter):
    handles = adapter._parse_suggest(  # noqa: SLF001
        load_fixture("threeforone_lightning_bolt_suggest.json"),
        _q("Lightning Bolt"),
    )
    assert handles == [
        "lightning-bolt-international-edition",
        "lightning-bolt-beta",
        "lightning-bolt-alpha",
    ]


def test_suggest_in_stock_skips_unavailable(load_fixture, adapter):
    handles = adapter._parse_suggest(  # noqa: SLF001
        load_fixture("threeforone_lightning_bolt_suggest.json"),
        SearchQuery(name="Lightning Bolt"),
    )
    assert "lightning-bolt-alpha" not in handles


def test_suggest_excludes_sealed(load_fixture, adapter):
    handles = adapter._parse_suggest(  # noqa: SLF001
        load_fixture("threeforone_counterspell_suggest.json"),
        _q("Counterspell"),
    )
    assert handles == [
        "counterspell-sl-playtest-magic-the-gathering-products-english-ex-32683",
        "counterspell-collectors-edition",
    ]


def test_suggest_bad_payload(adapter):
    assert adapter._parse_suggest("not json", _q("x")) == []  # noqa: SLF001
    assert adapter._parse_suggest("{}", _q("x")) == []  # noqa: SLF001


@pytest.mark.asyncio
async def test_search_end_to_end_survives_one_failure(load_fixture, adapter):
    async with respx.mock:
        respx.get(f"{SHOP}/search/suggest.json").mock(
            return_value=httpx.Response(
                200, text=load_fixture("threeforone_lightning_bolt_suggest.json")
            )
        )
        respx.get(f"{SHOP}/products/lightning-bolt-international-edition.js").mock(
            return_value=httpx.Response(
                200,
                text=load_fixture(
                    "threeforone_lightning_bolt_international_product.js.json"
                ),
            )
        )
        respx.get(f"{SHOP}/products/lightning-bolt-beta.js").mock(
            return_value=httpx.Response(503)
        )
        respx.get(f"{SHOP}/products/lightning-bolt-alpha.js").mock(
            return_value=httpx.Response(
                200,
                text=load_fixture("threeforone_lightning_bolt_alpha_product.js.json"),
            )
        )
        offers = await adapter.search(_q("Lightning Bolt"))
    assert len(offers) == 6
    assert {o.shop for o in offers} == {"threeforone"}


@pytest.mark.asyncio
async def test_search_caps_detail_fetches(adapter):
    import json

    products = [
        {"type": "MTG Singles", "title": f"Sol Ring - Set{i}", "handle": f"h{i}",
         "available": True, "tags": []}
        for i in range(10)
    ]
    body = json.dumps({"resources": {"results": {"products": products}}})
    async with respx.mock:
        respx.get(f"{SHOP}/search/suggest.json").mock(
            return_value=httpx.Response(200, text=body)
        )
        route = respx.get(url__regex=rf"{SHOP}/products/h\d+\.js").mock(
            return_value=httpx.Response(404)
        )
        # Every detail fetch failing surfaces as an error, not as "no offers".
        with pytest.raises(httpx.HTTPStatusError):
            await adapter.search(SearchQuery(name="Sol Ring"))
    assert route.call_count == 6
