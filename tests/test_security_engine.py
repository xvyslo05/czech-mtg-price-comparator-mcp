"""Scryfall queue and backoff, name cleaning, breaker accounting, next-page check."""
from __future__ import annotations

import asyncio
import time

import httpx
import pytest
import respx

from cz_mtg_compare import scryfall
from cz_mtg_compare import service as service_mod
from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.decklist import parse_decklist
from cz_mtg_compare.http_client import HostPaused, pause_host
from cz_mtg_compare.models import SearchQuery
from cz_mtg_compare.optimizer import DecklistOptimizer, ResolvedName
from cz_mtg_compare.scryfall import CardInfo, ScryfallBusy, ScryfallClient
from cz_mtg_compare.service import CardCompareService

from ._factories import FakeScryfall, StubAdapter, fake_card, make_offer

SEARCH_URL = f"{scryfall.API_BASE}/cards/search"


class _Scryfall(FakeScryfall):
    """Resolve raises ``error`` (or hangs); ``cache`` is what ``cached`` knows."""

    def __init__(self, error: Exception | None = None, hang: bool = False, cache=None) -> None:
        super().__init__()
        self.error = error
        self.hang = hang
        self.cache = cache or {}

    def cached(self, name):
        return self.cache.get(name.lower())

    async def resolve(self, name, *, exact=False):
        self.resolve_calls.append(name)
        if self.hang:
            await asyncio.sleep(10)
        if self.error is not None:
            raise self.error


def _service(fake, adapter=None, **aggregator) -> CardCompareService:
    adapter = adapter or StubAdapter("tolarie", [])
    return CardCompareService(aggregator=Aggregator([adapter], **aggregator), scryfall=fake)


def _failing() -> StubAdapter:
    return StubAdapter("tolarie", raise_exc=httpx.ConnectError("down"))


# --- the request queue ------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.resolve("Sol Ring"),
        lambda c: c.exact_many(["Sol Ring"]),
        lambda c: c.autocomplete("Sol"),
    ],
)
async def test_full_queue_sends_nothing(tmp_path, call):
    client = ScryfallClient(cache_dir=tmp_path)
    client._next_request_at = time.monotonic() + 10
    with respx.mock(assert_all_called=False) as mock:
        with pytest.raises(ScryfallBusy):
            await call(client)
        assert not mock.calls


async def test_throttle_reserves_consecutive_slots(tmp_path):
    client = ScryfallClient(cache_dir=tmp_path)
    started = time.monotonic()
    await asyncio.gather(client._throttle(), client._throttle(), client._throttle())
    assert time.monotonic() - started >= 2 * scryfall.MIN_REQUEST_INTERVAL_S - 0.02


async def test_busy_printed_names_is_not_remembered(tmp_path):
    client = ScryfallClient(cache_dir=tmp_path)
    client._next_request_at = time.monotonic() + 10
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(SEARCH_URL).respond(200, json={"data": [{"printed_name": "Sluneční prsten"}]})
        with pytest.raises(ScryfallBusy):
            await client.printed_names("Sol Ring")
        client._next_request_at = 0.0
        assert await client.printed_names("Sol Ring") == {"Sluneční prsten"}
        assert route.call_count == 1


# --- backoff ------------------------------------------------------------------------


async def test_busy_queue_does_not_back_off():
    service = _service(_Scryfall(ScryfallBusy("full")))
    assert await service.resolve_card("Sol Ring") is None
    assert not service.scryfall_backing_off()


async def test_host_paused_printed_names_is_not_remembered_and_starts_no_backoff(tmp_path):
    client = ScryfallClient(cache_dir=tmp_path)
    service = _service(client)

    async def paused(name):
        raise HostPaused("wait")

    client._fetch_printed_names = paused
    assert await service._printed_names(CardInfo(name="Sol Ring")) == set()
    assert not client._is_miss("printed-names-failed", "Sol Ring")
    assert not service.scryfall_backing_off()


async def test_own_deadline_does_not_back_off(monkeypatch):
    monkeypatch.setattr(service_mod, "SCRYFALL_LOOKUP_TIMEOUT_S", 0.05)
    service = _service(_Scryfall(hang=True))
    assert await service.resolve_card("Sol Ring") is None
    assert not service.scryfall_backing_off()


async def test_failed_request_backs_off():
    service = _service(_Scryfall(httpx.ReadTimeout("slow")))
    assert await service.resolve_card("Sol Ring") is None
    assert service.scryfall_backing_off()


@pytest.mark.parametrize("error", [ScryfallBusy("full"), None])
async def test_exact_game_card_busy_or_deadline_does_not_back_off(monkeypatch, error):
    monkeypatch.setattr(service_mod, "SCRYFALL_LOOKUP_TIMEOUT_S", 0.05)
    service = _service(_Scryfall(error, hang=error is None))
    assert await service._exact_game_card("Sol Ring") is None
    assert not service.scryfall_backing_off()


async def test_cache_answers_during_backoff_and_with_cached_only():
    fake = _Scryfall(
        cache={
            "sol ring": fake_card("Sol Ring"),
            "sol rng": fake_card("Oathsworn Giant"),
            "goblin": fake_card("Goblin", layout="token"),
        }
    )
    service = _service(fake)
    assert (await service.resolve_card("Sol Ring", cached_only=True)).name == "Sol Ring"
    service.start_scryfall_backoff()
    assert (await service.resolve_card("Sol Ring")).name == "Sol Ring"
    assert await service.resolve_card("Sol Rng") is None  # implausible alias hit
    assert await service.resolve_card("Goblin") is None
    assert fake.resolve_calls == []


async def test_scryfall_cached_reads_exact_and_alias_files(tmp_path):
    client = ScryfallClient(cache_dir=tmp_path)
    client._write_cache(client._cache_path("exact", "Sol Ring"), {"name": "Sol Ring"})
    client._remember_alias("sol rin", "Sol Ring")
    assert client.cached("sol ring").name == "Sol Ring"
    assert client.cached("sol rin").name == "Sol Ring"
    assert client.cached("Counterspell") is None


# --- next_page ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"has_more": True, "next_page": "https://evil.example/cards/search?page=2"},
        {"has_more": True, "next_page": f"{scryfall.API_BASE}.evil.example/x"},
        {"has_more": True, "next_page": 2},
        {"has_more": False, "next_page": f"{SEARCH_URL}?page=2"},
    ],
)
def test_next_page_refused(body):
    assert scryfall._next_page(body) is None


def test_next_page_on_the_api_is_followed():
    url = f"{SEARCH_URL}?page=2"
    assert scryfall._next_page({"has_more": True, "next_page": url}) == url


async def test_printed_names_never_requests_a_foreign_next_page(tmp_path):
    with respx.mock(assert_all_called=False) as mock:
        foreign = mock.get("https://evil.example/page2").respond(200, json={"data": []})
        mock.get(SEARCH_URL).respond(
            200, json={"data": [], "has_more": True, "next_page": "https://evil.example/page2"}
        )
        await ScryfallClient(cache_dir=tmp_path).printed_names("Sol Ring")
        assert not foreign.called


# --- name cleaning -------------------------------------------------------------------


def test_search_query_collapses_whitespace():
    assert SearchQuery(name="Sol\tRing  ").name == "Sol Ring"
    assert SearchQuery(name="Sol Ring").name == "Sol Ring"


@pytest.mark.parametrize("name", ["Sol\x00Ring", "Sol\x7fRing", "  \t "])
def test_search_query_refuses_control_characters_and_blank(name):
    with pytest.raises(ValueError):
        SearchQuery(name=name)


def test_decklist_line_with_control_character_is_invalid():
    result = parse_decklist("1 Sol\x01Ring\n1 Counterspell")
    assert [e.name for e in result.entries] == ["Counterspell"]
    assert result.errors == ["line 1: invalid entry '1 Sol\\x01Ring'"]


# --- breaker: only confirmed names count -------------------------------------------


async def test_uncounted_failures_leave_the_breaker_closed():
    adapter = _failing()
    agg = Aggregator([adapter], failure_threshold=1, cooldown_s=1000)
    for i in range(4):
        result = await agg.search_with_status(SearchQuery(name=f"c{i}"), count_faults=False)
        assert result.shops[0].error.code == "adapter_error"
    assert adapter.call_count == 4


async def test_uncounted_success_resets_and_closes():
    agg = Aggregator([StubAdapter("tolarie", [])], failure_threshold=1, cooldown_s=0)
    breaker = agg._breakers["tolarie"]
    breaker.failures, breaker.opened_at = 1, agg._time()
    await agg.search_with_status(SearchQuery(name="x"), count_faults=False)
    assert breaker.failures == 0 and breaker.opened_at is None


async def test_uncounted_failed_trial_keeps_the_breaker_open_only_briefly():
    now = [0.0]
    adapter = _failing()
    agg = Aggregator([adapter], failure_threshold=1, cooldown_s=1000, time_func=lambda: now[0])
    await agg.search_with_status(SearchQuery(name="a"))
    now[0] = 1001.0
    results = await asyncio.gather(
        *(agg.search_with_status(SearchQuery(name=f"b{i}"), count_faults=False) for i in range(5))
    )
    codes = sorted(r.shops[0].error.code for r in results)
    assert codes == ["adapter_error"] + ["unavailable"] * 4  # one trial, nobody queues behind a dead shop
    assert adapter.call_count == 2
    now[0] += 61.0
    result = await agg.search_with_status(SearchQuery(name="c"))
    assert result.shops[0].error.code == "adapter_error"  # the next trial, long before 1000 s
    assert adapter.call_count == 3


async def test_paused_scryfall_fails_at_once_without_backoff(tmp_path):
    pause_host("api.scryfall.com", 30)
    service = _service(ScryfallClient(cache_dir=tmp_path))
    with respx.mock(assert_all_called=False) as mock:
        started = time.monotonic()
        assert await service.resolve_card("Sol Ring") is None
        assert time.monotonic() - started < 1
        assert not mock.calls
    assert not service.scryfall_backing_off()


async def test_two_lists_with_many_unknown_names_fit_the_queue(tmp_path, caplog):
    service = _service(ScryfallClient(cache_dir=tmp_path))
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{scryfall.API_BASE}/cards/collection").respond(200, json={"data": []})
        named = mock.get(f"{scryfall.API_BASE}/cards/named").respond(404, json={})
        mock.get(f"{scryfall.API_BASE}/cards/autocomplete").respond(200, json={"data": []})
        await asyncio.gather(
            *(service._resolve_decklist_names([f"{p} miss {i}" for i in range(25)]) for p in "ab")
        )
        assert named.call_count == 50
    assert "ScryfallBusy" not in caplog.text
    assert not service.scryfall_backing_off()


@pytest.mark.parametrize(
    "typed, card, opens",
    [
        ("Sol Ring", None, False),
        ("sol ring", fake_card("Sol Ring"), True),
        ("Sol  Ring", fake_card("Sol Ring"), True),
        ("Lim-Dul's Vault", fake_card("Lim-Dûl's Vault"), True),
        ("Delver of Secrets", CardInfo(name="Delver of Secrets // Insectile Aberration", layout="transform"), True),
    ],
)
async def test_compare_counts_only_confirmed_names(typed, card, opens):
    service = _service(FakeScryfall(), _failing(), failure_threshold=1, cooldown_s=1000)
    await service.compare_card(typed, card=card)
    assert (service.aggregator._breakers["tolarie"].opened_at is not None) is opens


@pytest.mark.parametrize("known, opens", [(False, False), (True, True)])
async def test_optimizer_counts_only_resolved_entries(known, opens):
    async def resolve(names):
        return {"sol ring": ResolvedName(search_name="Sol Ring", targets=["Sol Ring"])} if known else {}

    agg = Aggregator([_failing()], failure_threshold=1, cooldown_s=1000)
    await DecklistOptimizer(agg).optimize("1 Sol Ring", resolve_names=resolve)
    assert (agg._breakers["tolarie"].opened_at is not None) is opens


async def test_optimizer_without_resolver_counts_failures():
    agg = Aggregator(
        [StubAdapter("tolarie", [make_offer()], raise_exc=httpx.ConnectError("down"))],
        failure_threshold=1,
        cooldown_s=1000,
    )
    await DecklistOptimizer(agg).optimize("1 Sol Ring")
    assert agg._breakers["tolarie"].opened_at is not None
