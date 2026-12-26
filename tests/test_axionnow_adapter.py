from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx

from cz_mtg_compare import fx
from cz_mtg_compare.adapters.axionnow import (
    MAX_HANDLES,
    SUGGEST_ENDPOINT,
    AxionNowAdapter,
)
from cz_mtg_compare.http_client import HostPaused
from cz_mtg_compare.models import Condition, SearchQuery


@pytest.fixture
def adapter() -> AxionNowAdapter:
    return AxionNowAdapter(gbp_to_czk=30.0)


@pytest.mark.asyncio
async def test_parses_lightning_bolt_variants(
    load_fixture,
    adapter: AxionNowAdapter,
):
    payload = load_fixture("axionnow_lightning_bolt_product.js.json")
    offers = await adapter.parse(
        payload,
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )

    assert len(offers) == 3
    for offer in offers:
        assert offer.shop == "axionnow"
        assert "lightning bolt" in offer.card_name.lower()
        assert offer.price_czk > 0
        assert offer.price_native is not None
        assert offer.currency == "GBP"
        assert offer.condition in Condition
        assert offer.url.startswith("https://axionnow.com/products/")


@pytest.mark.asyncio
async def test_in_stock_filter(load_fixture, adapter: AxionNowAdapter):
    payload = load_fixture("axionnow_lightning_bolt_product.js.json")
    all_offers = await adapter.parse(
        payload,
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )
    in_stock = await adapter.parse(
        payload,
        SearchQuery(name="Lightning Bolt", in_stock_only=True),
    )

    assert len(all_offers) == 3
    assert len(in_stock) == 1
    assert all(offer.stock_qty > 0 for offer in in_stock)


@pytest.mark.asyncio
async def test_foil_and_condition_parsed(
    load_fixture,
    adapter: AxionNowAdapter,
):
    payload = load_fixture("axionnow_lightning_bolt_product.js.json")
    offers = await adapter.parse(
        payload,
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )

    assert any(offer.foil and offer.condition is Condition.NM for offer in offers)
    assert any(
        not offer.foil and offer.condition is Condition.EX
        for offer in offers
    )


@pytest.mark.asyncio
async def test_set_code_from_title(load_fixture, adapter: AxionNowAdapter):
    payload = load_fixture("axionnow_lightning_bolt_product.js.json")
    offers = await adapter.parse(
        payload,
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )

    assert {offer.set_code for offer in offers} == {"CLB"}


@pytest.mark.asyncio
async def test_price_is_pence_gbp_converted(
    load_fixture,
    adapter: AxionNowAdapter,
):
    payload = load_fixture("axionnow_lightning_bolt_product.js.json")
    offers = await adapter.parse(
        payload,
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )
    by_ref = {offer.shop_ref: offer for offer in offers}

    assert by_ref["47592596996413"].price_czk == round(1.20 * 30.0, 2)
    assert by_ref["47592597029181"].price_czk == round(2.26 * 30.0, 2)


def test_suggest_maps_name_to_handles(
    load_fixture,
    adapter: AxionNowAdapter,
):
    payload = load_fixture("axionnow_lightning_bolt_suggest.json")
    products = adapter._parse_suggest(
        payload,
        SearchQuery(name="Lightning Bolt"),
    )

    assert len(products) == 9
    clb = next(
        product
        for product in products
        if product["handle"] == "mtg-singles-clb-lightningbolt-401"
    )
    assert clb["card_name"] == "Lightning Bolt"
    assert clb["set_code"] == "CLB"
    assert clb["edition"] == "Commander Legends: Battle for Baldur's Gate"
    assert all(not str(product["handle"]).startswith("lor-") for product in products)


@pytest.mark.asyncio
async def test_search_keeps_successful_products_after_one_fetch_fails(
    load_fixture,
    adapter: AxionNowAdapter,
):
    successful_handle = "mtg-singles-clb-lightningbolt-401"
    failed_handle = "broken-lightning-bolt"
    suggest_payload = json.dumps(
        {
            "resources": {
                "results": {
                    "products": [
                        {
                            "type": "singles",
                            "tags": ["Magic"],
                            "title": "Lightning Bolt (401) - CLB",
                            "handle": successful_handle,
                        },
                        {
                            "type": "singles",
                            "tags": ["Magic"],
                            "title": "Lightning Bolt (999) - TST",
                            "handle": failed_handle,
                        },
                    ]
                }
            }
        }
    )

    async with respx.mock:
        respx.get(
            "https://axionnow.com/search/suggest.json"
        ).mock(return_value=httpx.Response(200, text=suggest_payload))
        respx.get(
            f"https://axionnow.com/products/{successful_handle}.js"
        ).mock(
            return_value=httpx.Response(
                200,
                text=load_fixture(
                    "axionnow_lightning_bolt_product.js.json"
                ),
            )
        )
        respx.get(
            f"https://axionnow.com/products/{failed_handle}.js"
        ).mock(return_value=httpx.Response(503))
        offers = await adapter.search(
            SearchQuery(name="Lightning Bolt", in_stock_only=False)
        )

    assert len(offers) == 3
    assert all(offer.set_code == "CLB" for offer in offers)


def test_invalid_gbp_env_falls_back(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("CZ_MTG_GBP_TO_CZK", "not-a-number")
    adapter = AxionNowAdapter()
    assert adapter._gbp_to_czk == fx.STATIC_DEFAULTS["GBP"]


@respx.mock
async def test_429_with_long_retry_after_surfaces_at_once_and_stops_requests(monkeypatch, adapter):
    monkeypatch.setattr(fx, "rate_to_czk", lambda code: _rate())
    products = [
        {
            "title": f"Lightning Bolt (146) - M11 {i}",
            "handle": f"bolt-{i}",
            "type": "Singles",
            "tags": ["Magic"],
        }
        for i in range(MAX_HANDLES)
    ]
    suggest = respx.get(SUGGEST_ENDPOINT).respond(
        200, json={"resources": {"results": {"products": products}}}
    )
    product = respx.get(url__regex=r".*/products/.*\.js").respond(429, headers={"Retry-After": "60"})
    query = SearchQuery(name="Lightning Bolt")

    async with asyncio.timeout(2):  # no sleeping out the pause
        with pytest.raises(httpx.HTTPStatusError) as error:
            await adapter.search(query)
    assert error.value.response.status_code == 429
    sent = product.call_count
    assert 1 <= sent <= 3

    async with asyncio.timeout(2):
        with pytest.raises(HostPaused):
            await adapter.search(query)
    assert (suggest.call_count, product.call_count) == (1, sent)


async def _rate() -> float:
    return 30.0
