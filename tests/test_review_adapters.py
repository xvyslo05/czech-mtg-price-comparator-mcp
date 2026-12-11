"""Review fixes of the shop adapters: bounded follow-ups, partial results, off-loop credentials."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
import respx

from cz_mtg_compare.adapters import base, blacklotus, cernyrytir, faraos, magicstore, rishada
from cz_mtg_compare.adapters.base import Deadline
from cz_mtg_compare.adapters.blacklotus import BlackLotusAdapter
from cz_mtg_compare.adapters.cardmarket import CardmarketAdapter
from cz_mtg_compare.adapters.cernyrytir import CernyRytirAdapter
from cz_mtg_compare.adapters.faraos import ENDPOINT, FaraosAdapter
from cz_mtg_compare.adapters.magicstore import MagicStoreAdapter
from cz_mtg_compare.adapters.rishada import RishadaAdapter
from cz_mtg_compare.models import Condition, Offer, SearchQuery

from ._factories import make_offer


def _fx(name: str) -> str:
    from pathlib import Path

    return (Path(__file__).parent / "fixtures" / name).read_text(encoding="utf-8")


# --- R4 Black Lotus ----------------------------------------------------------


def _bl_offers(n: int) -> list[Offer]:
    return [
        Offer(
            shop="blacklotus",
            card_name="Lightning Bolt",
            condition=Condition.UNKNOWN,
            price_czk=10,
            stock_qty=1,
            url=f"https://www.blacklotus.cz/bolt-{i}/",
        )
        for i in range(n)
    ]


class _DetailClient:
    def __init__(self, html: str, on_get=None) -> None:
        self.html = html
        self.urls: list[str] = []
        self.on_get = on_get

    async def get(self, url, **kwargs):
        self.urls.append(url)
        if self.on_get:
            self.on_get()

        class _R:
            text = self.html

            def raise_for_status(self) -> None:
                pass

        return _R()


@pytest.mark.asyncio
async def test_blacklotus_detail_fetches_are_capped(monkeypatch):
    client = _DetailClient(_fx("blacklotus_detail_lightning-bolt-7.html"))

    async def _get_client():
        return client

    monkeypatch.setattr(blacklotus, "get_client", _get_client)
    offers = _bl_offers(blacklotus.MAX_DETAIL_FETCHES + 5)
    await BlackLotusAdapter()._enrich_offers(offers)  # noqa: SLF001
    assert len(client.urls) == blacklotus.MAX_DETAIL_FETCHES
    assert len(offers) == blacklotus.MAX_DETAIL_FETCHES + 5  # un-enriched ones are kept
    assert sum(o.condition is not Condition.UNKNOWN for o in offers) == blacklotus.MAX_DETAIL_FETCHES


@pytest.mark.asyncio
async def test_blacklotus_stops_detail_fetches_after_deadline(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(base, "_now", lambda: now[0])
    client = _DetailClient(
        _fx("blacklotus_detail_lightning-bolt-7.html"),
        on_get=lambda: now.__setitem__(0, now[0] + base.SOFT_DEADLINE_S + 1),
    )

    async def _get_client():
        return client

    monkeypatch.setattr(blacklotus, "get_client", _get_client)
    offers = _bl_offers(5)
    await BlackLotusAdapter()._enrich_offers(offers, None, Deadline())  # noqa: SLF001
    assert len(client.urls) == 1  # the first fetch spent the budget, no new one starts
    assert len(offers) == 5
    assert offers[0].condition is not Condition.UNKNOWN  # already fetched: kept


# --- R5 Magic Store -----------------------------------------------------------


class _SlowScryfall:
    async def resolve(self, name, *, exact=False):
        await asyncio.sleep(30)

    async def printed_names(self, name):
        return []


@pytest.mark.asyncio
async def test_magicstore_known_names_times_out_to_literal_name(monkeypatch):
    monkeypatch.setattr(magicstore, "SCRYFALL_TIMEOUT_S", 0.05)
    adapter = MagicStoreAdapter(eur_to_czk=25.0, scryfall=_SlowScryfall())  # type: ignore[arg-type]
    start = time.monotonic()
    keys, canonical = await adapter._known_names(SearchQuery(name="Sol Ring"))  # noqa: SLF001
    assert time.monotonic() - start < 2
    assert keys == {"sol ring"} and canonical == "Sol Ring"


# --- R9 Faraos ----------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_faraos_failing_subpage_keeps_the_working_ones():
    pages = {0: _fx("faraos_lightning_bolt_sub0.json"), 1: _fx("faraos_lightning_bolt_sub1.json")}

    def handler(request: httpx.Request) -> httpx.Response:
        sub = json.loads(request.content)["subPage"]
        if sub == 2:
            return httpx.Response(500)
        return httpx.Response(200, text=pages[sub])

    respx.post(ENDPOINT).mock(side_effect=handler)
    offers = await FaraosAdapter(dkk_to_czk=3.5).search(SearchQuery(name="Lightning Bolt", in_stock_only=False))
    assert len(offers) > 8


@pytest.mark.asyncio
@respx.mock
async def test_faraos_raises_when_every_later_page_fails_and_nothing_found(monkeypatch):
    # first page parses to no offers, the rest fail -> error surfaces
    monkeypatch.setattr(FaraosAdapter, "_parse_payload", lambda self, p, q, r: [])

    def handler(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["subPage"] == 0:
            return httpx.Response(200, text=_fx("faraos_sol_ring_sub0.json"))
        return httpx.Response(500)

    respx.post(ENDPOINT).mock(side_effect=handler)
    with pytest.raises(httpx.HTTPStatusError):
        await FaraosAdapter(dkk_to_czk=3.5).search(SearchQuery(name="Sol Ring"))
    assert faraos.MAX_SUBPAGES == 3


# --- R10 Cardmarket -----------------------------------------------------------


def test_cardmarket_filters_by_name_before_slicing():
    adapter = CardmarketAdapter(None, eur_to_czk=25.0, max_results=2)

    def product(name: str) -> dict:
        return {"enName": name, "name": name, "priceGuide": {"TREND": 1.0}, "website": f"https://x/{name}"}

    payload = {
        "product": [product("Bolt Token"), product("Bolt Sticker"), product("Lightning Bolt"),
                    product("Lightning Bolt (Foil)"), product("Lightning Bolt (3rd)")]
    }
    offers = adapter._parse_find_payload(payload, SearchQuery(name="Lightning Bolt"))  # noqa: SLF001
    assert [o.card_name for o in offers] == ["Lightning Bolt", "Lightning Bolt (Foil)"]


# --- A11 Cerny rytir ----------------------------------------------------------


@pytest.mark.asyncio
async def test_cernyrytir_non_json_200_is_a_clear_error():
    async with respx.mock() as mock:
        mock.post(cernyrytir.CARD_LIST_URL).mock(return_value=httpx.Response(200, text="<html>maintenance</html>"))
        with pytest.raises(ValueError, match="cernyrytir: response is not JSON"):
            await CernyRytirAdapter().search(SearchQuery(name="Sol Ring"))


@pytest.mark.asyncio
async def test_cernyrytir_non_object_json_is_a_clear_error():
    async with respx.mock() as mock:
        mock.post(cernyrytir.CARD_LIST_URL).mock(return_value=httpx.Response(200, json=[1]))
        with pytest.raises(ValueError, match="not a JSON object"):
            await CernyRytirAdapter().search(SearchQuery(name="Sol Ring"))


# --- C9/R8 Rishada ------------------------------------------------------------


class _Creds:
    username = "u"
    password = "p"


@pytest.fixture
def rishada_env(monkeypatch):
    monkeypatch.setenv("CZ_MTG_RISHADA_USER", "u")
    monkeypatch.setenv("CZ_MTG_RISHADA_PASS", "p")


@pytest.mark.asyncio
async def test_rishada_credentials_resolved_off_the_event_loop(monkeypatch):
    import threading

    seen: list[int] = []

    def fake(shop_id):
        seen.append(threading.get_ident())
        return None

    monkeypatch.setattr(rishada, "credentials_for", fake)
    with pytest.raises(rishada.CredentialError):
        await RishadaAdapter().login()
    assert seen and seen[0] != threading.get_ident()


@pytest.mark.asyncio
async def test_rishada_failed_login_is_remembered_and_search_goes_anonymous(rishada_env, monkeypatch):
    logins: list[int] = []

    def fake(shop_id):
        logins.append(1)
        raise rishada.CredentialError("op not signed in")

    monkeypatch.setattr(rishada, "credentials_for", fake)
    adapter = RishadaAdapter()
    html = _fx("rishada_lightning_bolt.html")
    async with respx.mock() as mock:
        mock.get(url__startswith=f"{rishada.BASE}/kusovky/").mock(return_value=httpx.Response(200, text=html))
        first = await adapter.search(SearchQuery(name="Lightning Bolt", in_stock_only=False))
        second = await adapter.search(SearchQuery(name="Lightning Bolt", in_stock_only=False))
    assert first and second
    assert len(logins) == 1  # the second search did not retry the login

    # after the retry window the login is attempted again
    adapter._login_retry_at = time.monotonic() - 1  # noqa: SLF001
    async with respx.mock() as mock:
        mock.get(url__startswith=f"{rishada.BASE}/kusovky/").mock(return_value=httpx.Response(200, text=html))
        await adapter.search(SearchQuery(name="Lightning Bolt", in_stock_only=False))
    assert len(logins) == 2


# --- further instances: Bazaar of Magic / Magic Madhouse follow-ups -----------


@pytest.mark.asyncio
async def test_bazaargames_detail_fetches_stop_after_deadline(monkeypatch, load_fixture):
    from cz_mtg_compare.adapters import bazaargames
    from cz_mtg_compare.adapters.bazaargames import BazaarGamesAdapter

    now = [1000.0]
    monkeypatch.setattr(base, "_now", lambda: now[0])
    client = _DetailClient(
        "<html></html>", on_get=lambda: now.__setitem__(0, now[0] + base.SOFT_DEADLINE_S + 1)
    )

    async def _get_client():
        return client

    monkeypatch.setattr(bazaargames, "get_client", _get_client)
    adapter = BazaarGamesAdapter(
        shop_id="bazaarofmagic", base_url="https://www.bazaarofmagic.eu", eur_to_czk=25.0, enrich_detail=True
    )  # type: ignore[arg-type]
    offers = await adapter.parse(
        load_fixture("bazaarofmagic_lightning_bolt_singles.html"),
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )
    assert len(offers) > 1
    await adapter._enrich_offers(offers, 25.0, Deadline())  # noqa: SLF001
    assert len(client.urls) == 1


@pytest.mark.asyncio
async def test_magicmadhouse_enrichment_past_deadline_keeps_listing_offers(monkeypatch, load_fixture):
    from cz_mtg_compare.adapters.magicmadhouse import MagicMadhouseAdapter

    adapter = MagicMadhouseAdapter(gbp_to_czk=30.0)
    offer = Offer(shop="magicmadhouse", card_name="X", price_czk=1, stock_qty=1, url="https://www.magicmadhouse.co.uk/x")
    called: list[int] = []

    async def fake_enrich(self, fallback, gbp_to_czk=None):
        called.append(1)
        return [fallback]

    monkeypatch.setattr(MagicMadhouseAdapter, "_enrich_product", fake_enrich)
    monkeypatch.setattr(base, "SOFT_DEADLINE_S", 0.0)
    out = await adapter._enrich_offers([(offer, {"has_options": True})], 30.0, Deadline())  # noqa: SLF001
    assert out == [offer] and not called


@pytest.mark.asyncio
async def test_blacklotus_cap_prefers_unverified_offers() -> None:
    """Unverified offers are dropped without a detail page, so the capped
    fetches go to them before offers that only miss condition or edition."""
    from cz_mtg_compare.adapters import blacklotus as bl

    adapter = bl.BlackLotusAdapter()
    plain = [
        make_offer(shop="blacklotus", url=f"https://www.blacklotus.cz/p{i}", condition=Condition.UNKNOWN)
        for i in range(bl.MAX_DETAIL_FETCHES)
    ]
    unverified = [
        make_offer(shop="blacklotus", url=f"https://www.blacklotus.cz/u{i}", condition=Condition.UNKNOWN)
        for i in range(2)
    ]
    fetched: list[str] = []

    async def fake_get(url, **_kwargs):
        fetched.append(url)
        raise httpx.ConnectError("offline")

    class FakeClient:
        get = staticmethod(fake_get)

    async def fake_get_client():
        return FakeClient()

    import unittest.mock as mock

    with mock.patch.object(bl, "get_client", fake_get_client):
        await adapter._enrich_offers(plain + unverified, unverified)  # noqa: SLF001
    assert {u.url for u in unverified} <= set(fetched)
    assert len(fetched) == bl.MAX_DETAIL_FETCHES
