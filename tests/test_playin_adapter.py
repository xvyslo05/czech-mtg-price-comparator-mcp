from __future__ import annotations

import httpx
import pytest
import respx

from cz_mtg_compare.adapters.playin import DEFAULT_ACTION_ID, PlayinAdapter
from cz_mtg_compare.models import Condition, SearchQuery

QUERY = SearchQuery(name="Lightning Bolt", in_stock_only=False)


@pytest.fixture
def adapter() -> PlayinAdapter:
    return PlayinAdapter(eur_to_czk=25.0)


def test_parse_search_cards(load_fixture):
    cards = PlayinAdapter.parse_search(load_fixture("playin_search_lightning_bolt.txt"))
    assert len(cards) == 50
    assert cards[0]["_id"] == 2337
    assert cards[0]["englishName"] == "Lightning Bolt"


def test_pick_cards_exact_first(load_fixture):
    cards = PlayinAdapter.parse_search(load_fixture("playin_search_lightning_bolt.txt"))
    picked = PlayinAdapter._pick_cards(cards, QUERY)  # noqa: SLF001
    assert picked[0]["_id"] == 2337
    assert all("lightning bolt" in c["englishName"].lower() for c in picked)


@pytest.mark.asyncio
async def test_parse_card_page(load_fixture, adapter: PlayinAdapter):
    offers = await adapter.parse(load_fixture("playin_card_2337_lightning_bolt.html"), QUERY)
    assert len(offers) == 28
    assert len({o.shop_ref for o in offers}) == 28
    for o in offers:
        assert o.shop == "playin"
        assert o.currency == "EUR"
        assert o.card_name == "Lightning Bolt"
        assert o.price_czk == round(o.price_native * 25.0)
    assert any(o.foil for o in offers) and any(not o.foil for o in offers)
    assert {o.language for o in offers} == {"EN", "FR"}
    assert {o.condition for o in offers} == {Condition.NM, Condition.EX, Condition.PL}
    by_ref = {o.shop_ref: o for o in offers}
    o = by_ref["430334"]
    assert (o.set_code, o.price_native, o.stock_qty, o.language) == ("2X2E", 4.5, 4, "FR")
    assert o.price_czk == 112 or o.price_czk == 113  # 4.5 * 25 = 112.5


@pytest.mark.asyncio
async def test_edition_filter(load_fixture, adapter: PlayinAdapter):
    q = SearchQuery(name="Lightning Bolt", edition="MM2", in_stock_only=False)
    offers = await adapter.parse(load_fixture("playin_card_2337_lightning_bolt.html"), q)
    assert offers and all(o.set_code == "MM2" for o in offers)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["", "<html></html>", "self.__next_f.push([1,\"x\"])"])
async def test_empty_or_garbage(adapter: PlayinAdapter, body: str):
    assert await adapter.parse(body, QUERY) == []


@pytest.mark.asyncio
async def test_search_end_to_end(load_fixture, adapter: PlayinAdapter):
    async with respx.mock(assert_all_called=False) as mock:
        action = mock.post(url__regex=r"https://www\.play-in\.com/en/recherche.*").mock(
            return_value=httpx.Response(
                200, text=load_fixture("playin_search_lightning_bolt.txt")
            )
        )
        mock.get(url__regex=r"https://www\.play-in\.com/en/carte/\d+/.*").mock(
            return_value=httpx.Response(
                200, text=load_fixture("playin_card_2337_lightning_bolt.html")
            )
        )
        offers = await adapter.search(QUERY)
    req = action.calls[0].request
    assert req.headers["next-action"] == DEFAULT_ACTION_ID
    assert b'"searchTerms": "Lightning Bolt"' in req.content
    assert offers
    assert all(o.url.startswith("https://www.play-in.com/en/carte/") for o in offers)


@pytest.mark.asyncio
async def test_action_id_rediscovered(load_fixture, adapter: PlayinAdapter):
    chunk = 'x=createServerReference)("40' + "ab" * 20 + '",r.callServer,void 0,r.f,"fetchSearchResults")'
    new_id = "40" + "ab" * 20
    async with respx.mock(assert_all_called=False) as mock:
        def post(request: httpx.Request) -> httpx.Response:
            if request.headers["next-action"] == new_id:
                return httpx.Response(200, text=load_fixture("playin_search_lightning_bolt.txt"))
            return httpx.Response(400, headers={"x-nextjs-action-not-found": "1"}, text="Invalid")

        mock.post(url__regex=r"https://www\.play-in\.com/en/recherche.*").mock(side_effect=post)
        mock.get(url__regex=r"https://www\.play-in\.com/en/recherche.*").mock(
            return_value=httpx.Response(200, text='<script src="/_next/static/chunks/abc.js">')
        )
        mock.get("https://www.play-in.com/_next/static/chunks/abc.js").mock(
            return_value=httpx.Response(200, text=chunk)
        )
        mock.get(url__regex=r"https://www\.play-in\.com/en/carte/\d+/.*").mock(
            return_value=httpx.Response(
                200, text=load_fixture("playin_card_2337_lightning_bolt.html")
            )
        )
        offers = await adapter.search(QUERY)
    assert offers and adapter._action_id == new_id  # noqa: SLF001
