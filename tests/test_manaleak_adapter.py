from __future__ import annotations

import httpx
import pytest
import respx

from cz_mtg_compare.adapters.manaleak import ManaleakAdapter
from cz_mtg_compare.models import Condition, Offer, SearchQuery

SEARCH = "https://www.manaleak.com/index.php"


@pytest.fixture
def adapter() -> ManaleakAdapter:
    return ManaleakAdapter(gbp_to_czk=30.0)


def _all(name: str) -> SearchQuery:
    return SearchQuery(name=name, in_stock_only=False, include_non_playable=True)


@pytest.mark.asyncio
async def test_lightning_bolt_all_rows_out_of_stock(load_fixture, adapter):
    html = load_fixture("manaleak_search_lightning_bolt.html")
    offers = await adapter.parse(html, _all("Lightning Bolt"))
    assert len(offers) == 58
    assert all(o.stock_qty == 0 for o in offers)
    assert await adapter.parse(html, SearchQuery(name="Lightning Bolt")) == []


@pytest.mark.asyncio
async def test_row_mapping_foil_edition_price(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("manaleak_search_lightning_bolt.html"),
        _all("Lightning Bolt"),
    )
    alpha = next(o for o in offers if o.edition == "Alpha" and not o.foil)
    assert alpha.card_name == "Lightning Bolt"
    assert alpha.price_native == 411.30
    assert alpha.price_czk == round(411.30 * 30, 2)
    assert alpha.currency == "GBP"
    assert alpha.condition == Condition.UNKNOWN
    assert alpha.shop == "manaleak"
    assert alpha.url.startswith("https://www.manaleak.com/index.php?route=product/product&product_id=")
    assert alpha.shop_ref and alpha.shop_ref in alpha.url

    foil = next(
        o for o in offers if o.edition == "Magic 2010" and o.foil
    )
    assert foil.card_name == "Lightning Bolt"
    assert foil.price_native == 9.90

    etched = next(o for o in offers if "(Foil Etched)" in o.card_name and "JP" not in o.card_name)
    assert etched.foil is True
    assert etched.card_name == "Lightning Bolt (Foil Etched)"


@pytest.mark.asyncio
async def test_description_only_matches_are_dropped(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("manaleak_search_counterspell.html"),
        _all("Counterspell"),
    )
    assert len(offers) == 69
    assert all("counterspell" in o.card_name.casefold() for o in offers)


@pytest.mark.asyncio
async def test_in_stock_filter_and_edition_filter(load_fixture, adapter):
    html = load_fixture("manaleak_search_counterspell.html")
    offers = await adapter.parse(html, SearchQuery(name="Counterspell"))
    assert [(o.card_name, o.edition, o.foil, o.stock_qty) for o in offers] == [
        ("Counterspell", "Promos", True, 1)
    ]
    none = await adapter.parse(html, _all("Counterspell").model_copy(update={"edition": "Kaldheim"}))
    assert none == []


@pytest.mark.asyncio
async def test_empty_results_marker_returns_empty(load_fixture, adapter):
    assert await adapter.parse(load_fixture("manaleak_search_empty.html"), _all("zzqq")) == []


@pytest.mark.asyncio
async def test_unrecognised_layout_raises(adapter):
    with pytest.raises(RuntimeError, match="search layout changed"):
        await adapter.parse("<html><body><h1>Maintenance</h1></body></html>", _all("x"))


def test_parse_product_in_stock_conditions(load_fixture):
    listing = Offer(
        shop="manaleak", card_name="Annul", edition="Kaldheim",
        price_czk=5, price_native=0.15, currency="GBP", stock_qty=1,
        url="https://www.manaleak.com/index.php?route=product/product&product_id=79535",
    )
    variants = ManaleakAdapter.parse_product(
        load_fixture("manaleak_product_annul.html"), listing, 30.0
    )
    assert [(v.condition, v.stock_qty, v.price_native) for v in variants] == [
        (Condition.NM, 3, 0.15),
        (Condition.LP, 4, 0.15),
    ]


def test_parse_product_nm_out_of_stock_only_lp(load_fixture):
    listing = Offer(
        shop="manaleak", card_name="Counterspell", foil=True,
        price_czk=654, price_native=21.79, currency="GBP", stock_qty=1,
        url="https://www.manaleak.com/index.php?route=product/product&product_id=62605",
    )
    variants = ManaleakAdapter.parse_product(
        load_fixture("manaleak_product_counterspell_foil.html"), listing, 30.0
    )
    assert len(variants) == 1
    assert variants[0].condition == Condition.LP
    assert variants[0].stock_qty == 2
    assert variants[0].price_native == 19.61
    assert variants[0].price_czk == round(19.61 * 30, 2)
    assert variants[0].foil is True


@pytest.mark.asyncio
async def test_search_paginates_restricts_category_and_enriches(load_fixture, adapter):
    async with respx.mock(assert_all_called=True) as mock:
        route = mock.get(SEARCH)
        route.side_effect = [
            httpx.Response(200, text=load_fixture("manaleak_search_sol_ring_p1.html")),
            httpx.Response(200, text=load_fixture("manaleak_search_sol_ring_p2.html")),
            httpx.Response(200, text="<html></html>"),  # detail: no options -> fallback
        ]
        offers = await adapter.search(SearchQuery(name="Sol Ring"))

    calls = route.calls
    assert len(calls) == 3
    q1 = dict(calls[0].request.url.params)
    assert q1["route"] == "product/search"
    assert q1["category_id"] == "416" and q1["sub_category"] == "true"
    assert q1["limit"] == "100" and "page" not in q1
    assert calls[1].request.url.params["page"] == "2"
    assert calls[2].request.url.params["product_id"] == "67607"
    assert len(offers) == 1
    assert offers[0].card_name == "Sol Ring" and offers[0].foil is True
    assert offers[0].condition == Condition.UNKNOWN  # detail fallback
    assert offers[0].price_native == 12.0


@pytest.mark.asyncio
async def test_search_enrichment_uses_detail_conditions(load_fixture, adapter):
    async with respx.mock() as mock:
        route = mock.get(SEARCH)
        route.side_effect = [
            httpx.Response(200, text=load_fixture("manaleak_search_counterspell.html")),
            httpx.Response(200, text=load_fixture("manaleak_search_lightning_bolt.html")),
            httpx.Response(200, text=load_fixture("manaleak_product_counterspell_foil.html")),
        ]
        offers = await adapter.search(SearchQuery(name="Counterspell"))
    assert [(o.condition, o.stock_qty, o.price_native) for o in offers] == [
        (Condition.LP, 2, 19.61)
    ]


@pytest.mark.asyncio
async def test_search_http_error_propagates(adapter):
    async with respx.mock() as mock:
        mock.get(SEARCH).mock(return_value=httpx.Response(503))
        with pytest.raises(httpx.HTTPStatusError):
            await adapter.search(SearchQuery(name="Sol Ring"))
