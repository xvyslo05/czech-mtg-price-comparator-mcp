"""Regression tests for the second code review of the review-fix branch."""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest
import respx

from cz_mtg_compare import service as service_mod
from cz_mtg_compare.adapters import base
from cz_mtg_compare.adapters.cardmarket import CardmarketAdapter
from cz_mtg_compare.adapters.faraos import ENDPOINT, FaraosAdapter
from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.http_client import is_same_site
from cz_mtg_compare.models import SearchQuery
from cz_mtg_compare.scryfall import CardInfo, ScryfallClient
from cz_mtg_compare.service import CardCompareService
from cz_mtg_compare.web.quota import QuotaSettings

from ._factories import FakeScryfall, StubAdapter, make_offer
from ._web_env import Env

FIXTURES = Path(__file__).parent / "fixtures"
NAMED = "https://api.scryfall.com/cards/named"


@pytest.fixture(autouse=True)
def _no_throttle(monkeypatch):
    async def no_wait(self) -> None:  # noqa: ANN001
        return None

    monkeypatch.setattr(ScryfallClient, "_throttle", no_wait)


# --- a malformed offer URL is a "no", never an exception ---------------------------


def test_is_same_site_rejects_malformed_hosts():
    assert not is_same_site("https://[x]/a", "shop.example")
    assert not is_same_site("https://host[abc/x", "shop.example")


async def test_malformed_offer_url_does_not_fail_the_search():
    bad = make_offer(shop="tolarie", url="https://[x]/a")
    good = make_offer(shop="tolarie", url="https://tolarie.cz/p/1")
    adapter = StubAdapter("tolarie", offers=[bad, good])
    adapter.base_url = "https://tolarie.cz"
    result = await Aggregator([adapter]).search_with_status(SearchQuery(name="Lightning Bolt"))
    assert [o.url for o in result.offers] == ["https://tolarie.cz/p/1"]
    assert result.shops[0].status == "success"


# --- fuzzy lookups answer from the exact disk cache --------------------------------


async def test_fuzzy_resolve_uses_the_exact_disk_entry(tmp_path: Path):
    payload = {"name": "Sol Ring", "set": "c21", "layout": "normal"}
    with respx.mock() as mock:
        mock.get(NAMED).respond(200, json=payload)
        await ScryfallClient(cache_dir=tmp_path).resolve("Sol Ring", exact=True)
    restarted = ScryfallClient(cache_dir=tmp_path)  # a new process: no alias map
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(NAMED).respond(500)
        card = await restarted.resolve("sol ring")  # fuzzy
        assert card is not None and card.name == "Sol Ring"
        assert not route.called


# --- Cardmarket links are absolute -------------------------------------------------


def test_cardmarket_relative_website_becomes_absolute():
    adapter = CardmarketAdapter(None, eur_to_czk=25.0)
    payload = {
        "product": [
            {
                "enName": "Lightning Bolt",
                "name": "Lightning Bolt",
                "priceGuide": {"TREND": 1.0},
                "website": "/en/Magic/Products/Singles/Magic-2010/Lightning-Bolt",
            }
        ]
    }
    offers = adapter._parse_find_payload(payload, SearchQuery(name="Lightning Bolt"))  # noqa: SLF001
    assert offers[0].url == "https://www.cardmarket.com/en/Magic/Products/Singles/Magic-2010/Lightning-Bolt"
    assert is_same_site(offers[0].url, "www.cardmarket.com")


# --- Faraos marks a result with a failed sub-page as partial -----------------------


@pytest.mark.asyncio
@respx.mock
async def test_faraos_failed_subpage_marks_the_result_partial():
    pages = {
        0: (FIXTURES / "faraos_lightning_bolt_sub0.json").read_text(encoding="utf-8"),
        1: (FIXTURES / "faraos_lightning_bolt_sub1.json").read_text(encoding="utf-8"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        sub = json.loads(request.content)["subPage"]
        return httpx.Response(500) if sub == 2 else httpx.Response(200, text=pages[sub])

    respx.post(ENDPOINT).mock(side_effect=handler)
    marker = base.PartialMarker()
    token = base.partial_marker.set(marker)
    try:
        offers = await FaraosAdapter(dkk_to_czk=3.5).search(SearchQuery(name="Lightning Bolt", in_stock_only=False))
    finally:
        base.partial_marker.reset(token)
    assert offers
    assert marker.partial is True


# --- a timeout during the collection request keeps the disk hits ------------------


class _HangingCollection(FakeScryfall):
    async def exact_many(self, names):
        import asyncio

        await asyncio.sleep(60)


async def test_resolution_timeout_in_collection_keeps_cached_names(monkeypatch):
    monkeypatch.setattr(service_mod, "DECKLIST_RESOLVE_TIMEOUT_S", 0.2)
    fake = _HangingCollection(exact={"lightning bolt": CardInfo(name="Lightning Bolt", layout="normal")})
    svc = CardCompareService(aggregator=Aggregator([]), scryfall=fake)
    resolved = await svc._resolve_decklist_names(["Lightning Bolt", "Unknown Card"])  # noqa: SLF001
    assert set(resolved) == {"lightning bolt"}
    assert svc._scryfall_down_until > time.monotonic()  # noqa: SLF001


# --- during the backoff, cached cards are still answered --------------------------


class _CachedOnlyScryfall:
    def __init__(self) -> None:
        self.calls = 0

    def exact_cached(self, names):
        card = CardInfo(name="Sol Ring", layout="normal")
        return {n.lower(): card for n in names if n.lower() == "sol ring"}

    async def resolve(self, name, *, exact=False):
        self.calls += 1
        raise httpx.ConnectError("down")


async def test_lookup_during_backoff_answers_from_the_disk_cache(tmp_path):
    scryfall = _CachedOnlyScryfall()
    service = CardCompareService(aggregator=Aggregator(adapters=[StubAdapter("cernyrytir", offers=[])]), scryfall=scryfall)
    service.start_scryfall_backoff()
    async with Env(tmp_path, service=service, quota=QuotaSettings(enabled=False)) as env:
        c = env.client()
        r = await c.get("/v1/cards/lookup", params={"name": "Sol Ring"})
        assert r.status_code == 200 and r.json()["name"] == "Sol Ring"
        r = await c.get("/v1/cards/lookup", params={"name": "Island"})
        assert r.status_code == 502
    assert scryfall.calls == 0


async def test_check_during_backoff_verifies_cached_names(tmp_path):
    service = CardCompareService(
        aggregator=Aggregator(adapters=[StubAdapter("cernyrytir", offers=[])]),
        scryfall=_CachedOnlyScryfall(),
    )
    service.start_scryfall_backoff()
    async with Env(tmp_path, service=service, quota=QuotaSettings(enabled=False)) as env:
        free, _ = await env.user()
        r = await free.post("/v1/decklists/check", json={"decklist": "1 sol ring\n1 Island"})
    assert r.status_code == 200
    entries = {e["name"]: e for e in r.json()["entries"]}
    assert entries["sol ring"]["card"] == "Sol Ring"
    assert entries["Island"]["card"] == "Island"  # uncached: passes unverified
