"""Review fixes in the search core: aggregator, service, Scryfall, FX, normalize."""
from __future__ import annotations

import logging
import time
from pathlib import Path

import httpx
import pytest
import respx

from cz_mtg_compare import fx, scryfall
from cz_mtg_compare import service as service_mod
from cz_mtg_compare.adapters.base import ShopAdapter
from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.filters import filter_playable
from cz_mtg_compare.http_client import is_same_site
from cz_mtg_compare.models import Offer, SearchQuery
from cz_mtg_compare.normalize import is_stock_lower_bound
from cz_mtg_compare.scryfall import CardInfo, ScryfallClient
from cz_mtg_compare.service import CardCompareService

from ._factories import FakeScryfall, StubAdapter, make_offer

NAMED = "https://api.scryfall.com/cards/named"
SEARCH = "https://api.scryfall.com/cards/search"


@pytest.fixture(autouse=True)
def _no_throttle(monkeypatch):
    monkeypatch.setattr("cz_mtg_compare.scryfall.MIN_REQUEST_INTERVAL_S", 0)


# --- R1: include_non_playable is part of the cache key -----------------------


class _FilteringAdapter(ShopAdapter):
    shop_id = "tolarie"
    base_url = "https://example.com"

    def __init__(self, offers):
        self._offers = offers

    async def search(self, query: SearchQuery) -> list[Offer]:
        return self._offers if query.include_non_playable else filter_playable(self._offers)


async def test_cache_key_separates_include_non_playable():
    playable = make_offer("tolarie", "Lightning Bolt", 10)
    nonplayable = make_offer("tolarie", "Lightning Bolt (Art Series)", 5)
    assert len(filter_playable([playable, nonplayable])) == 1  # the stub's premise
    agg = Aggregator([_FilteringAdapter([playable, nonplayable])])

    default = await agg.search(SearchQuery(name="Lightning Bolt"))
    everything = await agg.search(SearchQuery(name="Lightning Bolt", include_non_playable=True))

    assert len(default) == 1
    assert len(everything) == 2


# --- R13: zero/negative prices are dropped centrally ----------------------------


async def test_non_positive_prices_are_dropped(caplog):
    caplog.set_level(logging.DEBUG, logger="cz_mtg_compare.aggregator")
    adapter = StubAdapter(
        "tolarie",
        [make_offer("tolarie", price=0), make_offer("tolarie", price=-3), make_offer("tolarie", price=7)],
    )
    offers = await Aggregator([adapter]).search(SearchQuery(name="Lightning Bolt"))

    assert [o.price_czk for o in offers] == [7]
    assert any("tolarie" in r.getMessage() and "price" in r.getMessage() for r in caplog.records)


# --- A10 + R11: offers must link to the shop's own site -----------------------------


async def test_offer_with_foreign_link_is_dropped_and_logged(caplog):
    caplog.set_level(logging.DEBUG, logger="cz_mtg_compare.aggregator")
    adapter = StubAdapter(
        "tolarie",
        [
            make_offer("tolarie", price=10, url="https://example.com/ok"),
            make_offer("tolarie", price=11, url="https://shop.example.com/sub"),
            make_offer("tolarie", price=12, url="https://evil.test/x"),
            make_offer("tolarie", price=13, url="http://example.com/plain-http"),
            make_offer("tolarie", price=14, url="javascript:alert(1)"),
            make_offer("tolarie", price=15).model_copy(update={"url": ""}),
        ],
    )
    offers = await Aggregator([adapter]).search(SearchQuery(name="Lightning Bolt"))

    assert [o.price_czk for o in offers] == [10, 11]
    assert any("tolarie" in r.getMessage() and "off-site" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "url, host, expected",
    [
        ("https://evil.co.uk/x", "magicmadhouse.co.uk", False),
        ("https://magicmadhouse.co.uk/x", "magicmadhouse.co.uk", True),
        ("https://www.magicmadhouse.co.uk/x", "magicmadhouse.co.uk", True),
        ("https://magicmadhouse.co.uk/x", "www.magicmadhouse.co.uk", True),
        ("https://cdn.magicmadhouse.co.uk/x", "magicmadhouse.co.uk", True),
        ("https://other.co.uk/x", "magicmadhouse.co.uk", False),
        ("https://notmagicmadhouse.co.uk/x", "magicmadhouse.co.uk", False),
        ("http://magicmadhouse.co.uk/x", "magicmadhouse.co.uk", False),
        ("https://x.cz/", "www.shop.cz", False),
        ("ftp://shop.cz/", "shop.cz", False),
        ("https://evil.example\\@magicmadhouse.co.uk/x", "magicmadhouse.co.uk", False),
        ("https://magicmadhouse.co.uk\\@evil.example/x", "magicmadhouse.co.uk", False),
    ],
)
def test_is_same_site(url, host, expected):
    assert is_same_site(url, host) is expected


# --- R2: no disk file per misspelling -----------------------------------------------


async def test_fuzzy_misspellings_write_only_the_canonical_file(tmp_path: Path):
    client = ScryfallClient(cache_dir=tmp_path)
    with respx.mock() as mock:
        route = mock.get(NAMED).respond(200, json={"name": "Lightning Bolt", "set": "lea"})
        for i in range(20):
            card = await client.resolve(f"lightnin bolt {i}")
            assert card is not None and card.name == "Lightning Bolt"
        calls = route.call_count
        # a repeated typo is answered from the in-memory alias + canonical file
        assert (await client.resolve("lightnin bolt 3")).name == "Lightning Bolt"
        assert route.call_count == calls
    assert len(list(tmp_path.iterdir())) == 1
    # the canonical exact lookup reuses that file
    with respx.mock(assert_all_called=False) as mock:
        exact = mock.get(NAMED).respond(500)
        assert (await client.resolve("Lightning Bolt", exact=True)).name == "Lightning Bolt"
        assert not exact.called


async def test_alias_map_is_bounded(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(scryfall, "ALIAS_CACHE_MAX", 3)
    client = ScryfallClient(cache_dir=tmp_path)
    for i in range(10):
        client._remember_alias(f"typo{i}", "Lightning Bolt")
    assert len(client._aliases) <= 3


async def test_printed_names_404_writes_no_file(tmp_path: Path):
    client = ScryfallClient(cache_dir=tmp_path)
    with respx.mock() as mock:
        route = mock.get(SEARCH).respond(404, json={})
        assert await client.printed_names("Nope") == set()
        assert await client.printed_names("Nope") == set()
    assert route.call_count == 1
    assert list(tmp_path.iterdir()) == []


# --- R3: disk-cache robustness ---------------------------------------------------------


async def test_unwritable_cache_dir_disables_disk_cache(tmp_path: Path, caplog):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with caplog.at_level(logging.WARNING, logger="cz_mtg_compare.scryfall"):
        client = ScryfallClient(cache_dir=blocker / "sub")
    assert any("disk cache disabled" in r.getMessage() for r in caplog.records)
    with respx.mock() as mock:
        mock.get(NAMED).respond(200, json={"name": "Sol Ring"})
        assert (await client.resolve("Sol Ring", exact=True)).name == "Sol Ring"
    assert list(tmp_path.iterdir()) == [blocker]


@pytest.mark.parametrize("content", ["[1, 2]", '"text"', "123", "null", "{not json", '{"name": 5}'])
async def test_invalid_cache_file_is_a_miss(tmp_path: Path, content):
    client = ScryfallClient(cache_dir=tmp_path)
    client._cache_path("exact", "Sol Ring").write_text(content, encoding="utf-8")
    with respx.mock() as mock:
        route = mock.get(NAMED).respond(200, json={"name": "Sol Ring"})
        assert (await client.resolve("Sol Ring", exact=True)).name == "Sol Ring"
    assert route.call_count == 1


# --- R16: printed-names failures are remembered briefly, in memory --------------------


async def test_printed_names_failure_is_not_retried_at_once(tmp_path: Path, monkeypatch):
    client = ScryfallClient(cache_dir=tmp_path)
    now = [1000.0]
    monkeypatch.setattr(scryfall.time, "monotonic", lambda: now[0])
    with respx.mock() as mock:
        route = mock.get(SEARCH).respond(500, json={})
        with pytest.raises(httpx.HTTPStatusError):
            await client.printed_names("Broken")
        assert await client.printed_names("Broken") == set()
        assert route.call_count == 1
        now[0] += scryfall.FAILURE_MEMORY_TTL_S + 1
        with pytest.raises(httpx.HTTPStatusError):
            await client.printed_names("Broken")
        assert route.call_count == 2
    assert list(tmp_path.iterdir()) == []


# --- R15: a failed CNB fetch is retried within an hour ---------------------------------


class _FxClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls = 0

    async def get(self, url, **kwargs):
        response = self.responses[self.calls]
        self.calls += 1
        if isinstance(response, Exception):
            raise response

        class _R:
            text = response

            def raise_for_status(self):
                return None

        return _R()


async def test_failed_cnb_fetch_is_retried_after_an_hour(monkeypatch, load_fixture):
    client = _FxClient([httpx.ConnectError("down"), load_fixture("cnb_denni_kurz.txt")])

    async def get_fake_client():
        return client

    monkeypatch.setattr(fx, "get_client", get_fake_client)

    assert await fx.rate_to_czk("EUR") == fx.STATIC_DEFAULTS["EUR"]  # failed: static rate
    assert client.calls == 1
    assert await fx.rate_to_czk("EUR") == fx.STATIC_DEFAULTS["EUR"]
    assert client.calls == 1  # remembered for now

    fx._memory_cached_at -= fx.FAILURE_RETRY_SECONDS + 1
    assert await fx.rate_to_czk("EUR") == pytest.approx(24.185)
    assert client.calls == 2


# --- R14: a failed sub-query in a multi-name search is visible --------------------------


class _PerNameAdapter(ShopAdapter):
    shop_id = "tolarie"
    base_url = "https://example.com"

    def __init__(self, table, failing):
        self._table = table
        self._failing = failing

    async def search(self, query: SearchQuery) -> list[Offer]:
        if query.name in self._failing:
            raise httpx.ConnectError("down")
        return self._table.get(query.name, [])


async def test_failed_part_with_empty_rest_reports_error_and_counts_toward_breaker():
    adapter = _PerNameAdapter({}, {"Back"})
    agg = Aggregator([adapter], failure_threshold=1, cooldown_s=1000)

    result = await agg.search_with_status(SearchQuery(name="Front"), extra_names=["Back"])

    shop = result.shops[0]
    assert shop.status == "error" and shop.error.code == "adapter_error"
    assert result.status == "failed"
    # the breaker saw a fault, not a success
    again = await agg.search_with_status(SearchQuery(name="Front"), extra_names=["Back"])
    assert again.shops[0].error.code == "unavailable"


async def test_failed_part_with_offers_from_the_rest_is_success():
    adapter = _PerNameAdapter({"Front": [make_offer("tolarie", url="https://example.com/a")]}, {"Back"})
    result = await Aggregator([adapter]).search_with_status(
        SearchQuery(name="Front"), extra_names=["Back"]
    )
    assert result.shops[0].status == "success"
    assert len(result.offers) == 1


# --- C11/R12: a blank edition means no edition -------------------------------------------


@pytest.mark.parametrize("edition", ["", "   ", "\t"])
async def test_blank_edition_is_no_edition(edition):
    svc = CardCompareService(aggregator=Aggregator([StubAdapter("tolarie", [make_offer("tolarie")])]))

    compared = await svc.compare_card("Lightning Bolt", edition=edition)
    searched = await svc.search_card("Lightning Bolt", edition=edition)

    assert len(compared.offers) == 1 and compared.status == "success"
    assert len(searched) == 1


# --- C10: _name_targets respects the Scryfall backoff ------------------------------------


def _card() -> CardInfo:
    return CardInfo(name="Lightning Bolt", layout="normal")


async def test_name_targets_skip_scryfall_while_backing_off():
    fake = FakeScryfall()
    svc = CardCompareService(aggregator=Aggregator([]), scryfall=fake)
    svc._scryfall_down_until = time.monotonic() + 60

    assert await svc._name_targets(_card()) == ["Lightning Bolt"]
    assert fake.printed_calls == []


# --- R7: the decklist resolve timeout keeps what was resolved -----------------------------


class _SlowScryfall(FakeScryfall):
    async def exact_many(self, names):
        return {"lightning bolt": _card()}

    async def resolve(self, name, *, exact=False):
        import asyncio

        await asyncio.sleep(60)


async def test_decklist_resolution_timeout_keeps_resolved_names(monkeypatch):
    monkeypatch.setattr(service_mod, "DECKLIST_RESOLVE_TIMEOUT_S", 0.2)
    svc = CardCompareService(aggregator=Aggregator([]), scryfall=_SlowScryfall())

    resolved = await svc._resolve_decklist_names(["Lightning Bolt", "Unknown Card"])

    assert set(resolved) == {"lightning bolt"}
    assert svc._scryfall_down_until > time.monotonic()


# --- C7: stock lower bound ---------------------------------------------------------------


@pytest.mark.parametrize("text", ["Skladem (>4 ks)", "5+ ks", "Skladem více než 5 ks"])
def test_stock_lower_bound_markers(text):
    assert is_stock_lower_bound(text)


@pytest.mark.parametrize("text", ["Skladem 4 ks", "", None])
def test_stock_exact_texts_are_not_lower_bounds(text):
    assert not is_stock_lower_bound(text)


# --- C12: the offline Scryfall stub has the whole client surface --------------------------


async def test_offline_scryfall_stub_has_prints_and_popular():
    svc = CardCompareService(aggregator=Aggregator([]))
    assert await svc.scryfall.prints("Lightning Bolt") == []
    assert await svc.scryfall.popular_containing("bolt") == []
