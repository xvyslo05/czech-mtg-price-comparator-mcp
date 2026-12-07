from __future__ import annotations

import json

import httpx
import pytest
import respx

from cz_mtg_compare.adapters import cernyrytir
from cz_mtg_compare.adapters.base import AccountFeatureNotSupported
from cz_mtg_compare.adapters.cernyrytir import CernyRytirAdapter
from cz_mtg_compare.models import Condition, SearchQuery

API_URL = "https://eshop-api.cernyrytir.eu/api/public/card/list"


@pytest.fixture
def adapter() -> CernyRytirAdapter:
    return CernyRytirAdapter()


@pytest.fixture
def api_json(load_fixture) -> str:
    # Real anonymous response: POST card/list?eshop_mode=STANDARD, cardName
    # "Lightning Bolt", sortBy NAME, rowsPerPage 100 (page 1 of 436 fuzzy rows).
    return load_fixture("cernyrytir_api_lightning_bolt.json")


@pytest.mark.asyncio
async def test_parses_api_fixture(api_json, adapter: CernyRytirAdapter):
    offers = await adapter.parse(api_json, SearchQuery(name="Lightning Bolt", in_stock_only=False))

    assert offers
    for o in offers:
        assert o.shop == "cernyrytir"
        assert "lightning bolt" in o.card_name.lower()
        assert o.price_czk > 0
        assert o.currency == "CZK"
        assert o.url.startswith("https://cernyrytir.cz/mtg/detail/")
        assert "?c_uid=" in o.url
        assert o.shop_ref
    # Fuzzy-tail rows (Ball Lightning, Lightning Elemental, ...) are dropped.
    assert not any("elemental" in o.card_name.lower() for o in offers)


@pytest.mark.asyncio
async def test_in_stock_filter_drops_zero(api_json, adapter: CernyRytirAdapter):
    all_offers = await adapter.parse(api_json, SearchQuery(name="Lightning Bolt", in_stock_only=False))
    in_stock = await adapter.parse(api_json, SearchQuery(name="Lightning Bolt", in_stock_only=True))
    assert in_stock
    assert all(o.stock_qty > 0 for o in in_stock)
    assert len(in_stock) < len(all_offers)
    assert any(o.stock_qty == 0 for o in all_offers)


@pytest.mark.asyncio
async def test_fields_mapped(api_json, adapter: CernyRytirAdapter):
    offers = await adapter.parse(api_json, SearchQuery(name="Lightning Bolt", in_stock_only=False))
    assert {Condition.NM, Condition.LP, Condition.PL} <= {o.condition for o in offers}
    assert any(o.foil for o in offers) and any(not o.foil for o in offers)
    assert any(o.language and o.language != "EN" for o in offers)
    assert all(o.edition for o in offers)
    assert any(o.set_code for o in offers)
    # Collector-number variants are folded into the plain card name.
    assert not any("(" in o.card_name and o.card_name != "Emeritus of Conflict // Lightning Bolt" for o in offers)
    assert "Lightning Bolt" in {o.card_name for o in offers}


@pytest.mark.asyncio
async def test_edition_filter(api_json, adapter: CernyRytirAdapter):
    offers = await adapter.parse(
        api_json, SearchQuery(name="Lightning Bolt", edition="Magic 2011", in_stock_only=False)
    )
    assert offers
    assert all(o.edition == "Magic 2011" for o in offers)


@pytest.mark.asyncio
async def test_item_mapping_synthetic(adapter: CernyRytirAdapter):
    payload = {
        "list": [
            {
                "name": "Sol Ring",
                "calculatedName": "KHC-U Sol Ring",
                "cardEditionName": "Commander KHM",
                "language": "EN",
                "eshopCardId": {"mtgCardId": 42, "internalCardsFoil": "ETCHED"},
                "internalCards": [
                    {
                        "productUid": "uid-1",
                        "foil": "ETCHED",
                        "condition": "LP",
                        "language": "JA",
                        "priceSell": 120.0,
                        "priceSellDiscounted": 99.0,
                        "availEshopQty": 3,
                        "availStoreQty": 5,
                    }
                ],
            }
        ]
    }
    (o,) = await adapter.parse(json.dumps(payload), SearchQuery(name="sol ring"))
    assert (o.card_name, o.set_code, o.edition) == ("Sol Ring", "KHC", "Commander KHM")
    assert (o.price_czk, o.stock_qty, o.condition, o.language, o.foil) == (99, 3, Condition.LP, "JA", True)
    assert o.url == "https://cernyrytir.cz/mtg/detail/42/ETCHED?c_uid=uid-1"
    assert o.shop_ref == "uid-1"


@pytest.mark.asyncio
async def test_empty_and_bad_payloads(adapter: CernyRytirAdapter):
    q = SearchQuery(name="Missing")
    assert await adapter.parse("", q) == []
    assert await adapter.parse("not json", q) == []
    assert await adapter.parse('{"list": [], "pagination": {"rowsNumber": 0}}', q) == []


@pytest.mark.asyncio
async def test_search_posts_expected_request(api_json):
    async with respx.mock(assert_all_called=True) as mock:
        route = mock.post(API_URL, params={"eshop_mode": "STANDARD"}).mock(
            return_value=httpx.Response(200, json=json.loads(api_json))
        )
        offers = await CernyRytirAdapter().search(SearchQuery(name="Lightning Bolt", in_stock_only=True))
    assert offers and all(o.stock_qty > 0 for o in offers)
    # Fixture page holds non-matching rows, so exactly one request is made.
    assert route.call_count == 1
    req = route.calls[0].request
    assert "authorization" not in req.headers  # anonymous
    body = json.loads(req.content)
    assert body["extendedFilter"]["cardName"] == "Lightning Bolt"
    assert body["extendedFilter"]["inStockOnly"] is True
    assert body["pagination"]["page"] == 1
    assert body["pagination"]["sortBy"] == "NAME"
    assert body["pagination"]["rowsPerPage"] == cernyrytir.API_PAGE_SIZE


@pytest.mark.asyncio
async def test_search_pages_until_fuzzy_tail():
    def card(name: str, uid: str) -> dict:
        return {
            "name": name,
            "calculatedName": "ABC-C " + name,
            "cardEditionName": "Alpha",
            "eshopCardId": {"mtgCardId": 1, "internalCardsFoil": "REGULAR"},
            "internalCards": [
                {"productUid": uid, "foil": "REGULAR", "condition": "NM", "language": "EN",
                 "priceSellDiscounted": 10.0, "availEshopQty": 1}
            ],
        }

    total = cernyrytir.API_PAGE_SIZE + 1
    pages = [
        {"list": [card("Sol Ring", f"a{i}") for i in range(cernyrytir.API_PAGE_SIZE)],
         "pagination": {"rowsNumber": total}},
        {"list": [card("Sol Ring", "b0")], "pagination": {"rowsNumber": total}},
    ]
    async with respx.mock(assert_all_called=True) as mock:
        route = mock.post(API_URL).mock(side_effect=[httpx.Response(200, json=p) for p in pages])
        offers = await CernyRytirAdapter().search(SearchQuery(name="Sol Ring"))
    assert route.call_count == 2
    assert len(offers) == cernyrytir.API_PAGE_SIZE + 1
    assert json.loads(route.calls[1].request.content)["pagination"]["page"] == 2


@pytest.mark.asyncio
async def test_search_http_error_propagates():
    async with respx.mock() as mock:
        mock.post(API_URL).mock(return_value=httpx.Response(500))
        with pytest.raises(httpx.HTTPStatusError):
            await CernyRytirAdapter().search(SearchQuery(name="Lightning Bolt"))


@pytest.mark.asyncio
async def test_account_features_not_supported(adapter: CernyRytirAdapter):
    assert (adapter.supports_login, adapter.supports_cart, adapter.supports_watchlist) == (False, False, False)
    with pytest.raises(AccountFeatureNotSupported):
        await adapter.login()
    with pytest.raises(AccountFeatureNotSupported):
        await adapter.add_to_cart("some-ref")
