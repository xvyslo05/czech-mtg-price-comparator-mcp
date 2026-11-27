from __future__ import annotations

import json

import httpx
import pytest
import respx

from cz_mtg_compare.adapters import faraos as faraos_mod
from cz_mtg_compare.adapters.faraos import ENDPOINT, FaraosAdapter
from cz_mtg_compare.models import Condition, SearchQuery


def _fx(name: str) -> str:
    from pathlib import Path

    return (Path(__file__).parent / "fixtures" / name).read_text(encoding="utf-8")


@pytest.fixture
def adapter() -> FaraosAdapter:
    return FaraosAdapter(dkk_to_czk=3.5)


@pytest.mark.asyncio
async def test_parse_lightning_bolt(adapter: FaraosAdapter):
    offers = await adapter.parse(
        _fx("faraos_lightning_bolt_sub0.json"),
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )
    assert offers
    assert all(o.shop == "faraos" and o.currency == "DKK" for o in offers)
    assert all("lightning bolt" in o.card_name.lower() for o in offers)
    assert all(o.url.startswith("https://www.faraos.dk/games/kortspil/magicenkeltkort/") for o in offers)
    # 4th Edition: single Moderately Played row, 10 DKK, 1 in stock.
    fourth = [o for o in offers if o.edition == "4th Edition"]
    assert len(fourth) == 1
    o = fourth[0]
    assert o.condition is Condition.PL
    assert o.price_native == 10.0
    assert o.price_czk == 35
    assert o.stock_qty == 1
    assert o.foil is False
    assert o.shop_ref == "984449"
    assert o.url.endswith("/4thedition/red/lightning-bolt-4th-edition")


@pytest.mark.asyncio
async def test_condition_mapping_and_whitespace(adapter: FaraosAdapter):
    offers = await adapter.parse(
        _fx("faraos_lightning_bolt_sub0.json"),
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )
    revised = {o.condition for o in offers if o.edition == "Revised Edition"}
    # "Slightly Played\n" (trailing newline in the API) maps to LP.
    assert revised == {Condition.PL, Condition.LP}
    assert all(o.condition is not Condition.UNKNOWN for o in offers)


@pytest.mark.asyncio
async def test_in_stock_filter(adapter: FaraosAdapter):
    raw = _fx("faraos_lightning_bolt_sub0.json")
    everything = await adapter.parse(raw, SearchQuery(name="Lightning Bolt", in_stock_only=False))
    stocked = await adapter.parse(raw, SearchQuery(name="Lightning Bolt", in_stock_only=True))
    assert 0 < len(stocked) < len(everything)
    assert all(o.stock_qty > 0 for o in stocked)


@pytest.mark.asyncio
async def test_foil_and_variant_note(adapter: FaraosAdapter):
    offers = await adapter.parse(
        _fx("faraos_lightning_bolt_sub0.json"),
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )
    cl = [o for o in offers if (o.edition or "").startswith("Commander Legends")]
    assert any(o.foil for o in cl)
    assert any(o.edition and o.edition.endswith("(Showcase)") for o in cl)
    assert any(o.edition and "(" not in o.edition for o in cl)


@pytest.mark.asyncio
async def test_non_mtg_and_name_mismatch_filtered(adapter: FaraosAdapter):
    # sub1 contains a Harry Potter jewellery row matched by the search engine.
    raw = _fx("faraos_lightning_bolt_sub1.json")
    names = {i["displayName"] for i in json.loads(raw)["items"]}
    assert any("Lynet" in n for n in names)
    offers = await adapter.parse(raw, SearchQuery(name="Lightning Bolt", in_stock_only=False))
    assert offers
    assert all("lightning bolt" in o.card_name.lower() for o in offers)


@pytest.mark.asyncio
async def test_negative_available_clamped(adapter: FaraosAdapter):
    raw = _fx("faraos_counterspell_sub0.json")
    data = json.loads(raw)
    assert any(
        u["available"] < 0 for i in data["items"] for u in i["usedConditions"] or []
    )
    offers = await adapter.parse(raw, SearchQuery(name="Counterspell", in_stock_only=False))
    assert offers and all(o.stock_qty >= 0 for o in offers)


@pytest.mark.asyncio
async def test_edition_filter(adapter: FaraosAdapter):
    offers = await adapter.parse(
        _fx("faraos_lightning_bolt_sub0.json"),
        SearchQuery(name="Lightning Bolt", edition="revised", in_stock_only=False),
    )
    assert offers and all(o.edition == "Revised Edition" for o in offers)


@pytest.mark.asyncio
async def test_sol_ring_and_bad_payload(adapter: FaraosAdapter):
    offers = await adapter.parse(
        _fx("faraos_sol_ring_sub0.json"), SearchQuery(name="Sol Ring", in_stock_only=False)
    )
    assert offers and all(o.card_name.lower().startswith("sol ring") or "sol ring" in o.card_name.lower() for o in offers)
    q = SearchQuery(name="Sol Ring")
    assert await adapter.parse("", q) == []
    assert await adapter.parse("not json", q) == []
    assert await adapter.parse("[]", q) == []


@pytest.mark.asyncio
@respx.mock
async def test_search_paginates_until_short_page(monkeypatch):
    adapter = FaraosAdapter(dkk_to_czk=3.5)
    pages = {
        0: _fx("faraos_lightning_bolt_sub0.json"),
        1: _fx("faraos_lightning_bolt_sub1.json"),
        2: _fx("faraos_lightning_bolt_sub2.json"),
    }
    empty = _fx("faraos_lightning_bolt_sub3.json")
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["searchString"] == "Lightning Bolt"
        seen.append(body["subPage"])
        return httpx.Response(200, text=pages.get(body["subPage"], empty))

    route = respx.post(ENDPOINT).mock(side_effect=handler)
    offers = await adapter.search(SearchQuery(name="Lightning Bolt", in_stock_only=False))
    # A full first page fetches all remaining subPages concurrently.
    assert route.call_count == faraos_mod.MAX_SUBPAGES
    assert seen[0] == 0 and sorted(seen) == list(range(faraos_mod.MAX_SUBPAGES))
    assert len(offers) > 10
    assert len({o.url for o in offers}) >= 10


@pytest.mark.asyncio
@respx.mock
async def test_search_stops_on_empty_and_caps(monkeypatch):
    adapter = FaraosAdapter(dkk_to_czk=3.5)
    full = _fx("faraos_sol_ring_sub0.json")
    empty = _fx("faraos_lightning_bolt_sub3.json")
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(200, text=full))
    await adapter.search(SearchQuery(name="Sol Ring"))
    assert route.call_count == faraos_mod.MAX_SUBPAGES

    respx.reset()
    route = respx.post(ENDPOINT).mock(return_value=httpx.Response(200, text=empty))
    assert await adapter.search(SearchQuery(name="Sol Ring")) == []
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_search_http_error_raises():
    respx.post(ENDPOINT).mock(return_value=httpx.Response(500))
    with pytest.raises(httpx.HTTPStatusError):
        await FaraosAdapter(dkk_to_czk=3.5).search(SearchQuery(name="Sol Ring"))
