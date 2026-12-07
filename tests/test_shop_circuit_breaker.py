from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from cz_mtg_compare import aggregator as aggregator_mod
from cz_mtg_compare import http_client
from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.models import SearchQuery
from cz_mtg_compare.service import CardCompareService
from cz_mtg_compare.web.app import create_app

from ._factories import StubAdapter, make_offer


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _no_burst_window(monkeypatch):
    # The older tests below count every failure with a frozen clock; burst
    # handling has its own tests, which restore the real window.
    monkeypatch.setattr(aggregator_mod, "BREAKER_BURST_WINDOW_S", 0.0)


def _agg(adapters, clock, threshold=3, cooldown=900.0):
    return Aggregator(adapters, failure_threshold=threshold, cooldown_s=cooldown, time_func=clock)


async def _search(agg, name):
    return await agg.search_with_status(SearchQuery(name=name))


def _failing(shop="tolarie"):
    return StubAdapter(shop, raise_exc=httpx.ConnectError("boom"))


@pytest.mark.asyncio
async def test_opens_after_threshold_and_skips_adapter():
    adapter = _failing()
    agg = _agg([adapter], _Clock())
    for i in range(3):
        result = await _search(agg, f"c{i}")
        assert result.shops[0].error.code == "adapter_error"
    assert adapter.call_count == 3

    result = await _search(agg, "c4")
    assert adapter.call_count == 3
    shop = result.shops[0]
    assert shop.status == "error"
    assert shop.offer_count == 0
    assert shop.duration_ms == 0
    assert shop.error.code == "unavailable"
    assert shop.error.message == "Shop temporarily unavailable"
    assert result.status == "failed"


@pytest.mark.asyncio
async def test_success_resets_counter():
    state = {"raise": True}

    class _Flaky(StubAdapter):
        async def search(self, query):
            if state["raise"]:
                self.call_count += 1
                raise httpx.ConnectError("x")
            return await super().search(query)

    adapter = _Flaky("tolarie", [make_offer("tolarie")])
    agg = _agg([adapter], _Clock())
    await _search(agg, "a")
    await _search(agg, "b")
    state["raise"] = False
    await _search(agg, "c")  # success resets
    state["raise"] = True
    await _search(agg, "d")
    await _search(agg, "e")
    result = await _search(agg, "f")  # 3rd failure after reset, still queried
    assert result.shops[0].error.code == "adapter_error"
    result = await _search(agg, "g")
    assert result.shops[0].error.code == "unavailable"


@pytest.mark.asyncio
async def test_half_open_trial_success_closes():
    clock = _Clock()
    state = {"raise": True}

    class _Flaky(StubAdapter):
        async def search(self, query):
            self.call_count += 1
            if state["raise"]:
                raise httpx.ConnectError("x")
            return [make_offer("tolarie")]

    adapter = _Flaky("tolarie")
    agg = _agg([adapter], clock)
    for i in range(3):
        await _search(agg, f"c{i}")
    clock.now += 899
    assert (await _search(agg, "x")).shops[0].error.code == "unavailable"
    assert adapter.call_count == 3

    clock.now += 2
    state["raise"] = False
    result = await _search(agg, "y")
    assert adapter.call_count == 4
    assert result.shops[0].status == "success"
    # closed again: calls go through
    await _search(agg, "z")
    assert adapter.call_count == 5
    assert agg.status()[0].ok is True


@pytest.mark.asyncio
async def test_half_open_trial_failure_reopens():
    clock = _Clock()
    adapter = _failing()
    agg = _agg([adapter], clock)
    for i in range(3):
        await _search(agg, f"c{i}")
    clock.now += 901
    result = await _search(agg, "trial")
    assert adapter.call_count == 4
    assert result.shops[0].error.code == "adapter_error"
    # reopened for a full cooldown
    result = await _search(agg, "after")
    assert adapter.call_count == 4
    assert result.shops[0].error.code == "unavailable"
    clock.now += 901
    await _search(agg, "trial2")
    assert adapter.call_count == 5


@pytest.mark.asyncio
async def test_concurrent_requests_during_trial_hit_shop_once():
    clock = _Clock()
    adapter = StubAdapter("tolarie", raise_exc=httpx.ConnectError("x"), delay_s=0.01)
    agg = _agg([adapter], clock)
    for i in range(3):
        await _search(agg, f"c{i}")
    clock.now += 901
    results = await asyncio.gather(*(_search(agg, f"p{i}") for i in range(5)))
    assert adapter.call_count == 4
    codes = sorted(r.shops[0].error.code for r in results)
    assert codes == ["adapter_error"] + ["unavailable"] * 4


@pytest.mark.asyncio
async def test_skipped_shop_does_not_make_search_partial():
    bad = _failing("tolarie")
    good = StubAdapter("najada", [make_offer("najada", "A")])
    agg = _agg([bad, good], _Clock(), threshold=1)
    first = await _search(agg, "A")
    assert first.status == "partial"
    second = await _search(agg, "A2")
    assert second.status == "success"
    by_shop = {s.shop: s for s in second.shops}
    assert by_shop["tolarie"].error.code == "unavailable"
    assert by_shop["najada"].status == "success"
    assert bad.call_count == 1


@pytest.mark.asyncio
async def test_skipped_shop_with_no_offers_is_no_results():
    bad = _failing("tolarie")
    good = StubAdapter("najada", [])
    agg = _agg([bad, good], _Clock(), threshold=1)
    await _search(agg, "A")
    result = await _search(agg, "B")
    assert result.status == "no_results"


@pytest.mark.asyncio
async def test_all_shops_skipped_is_failed():
    agg = _agg([_failing("tolarie"), _failing("najada")], _Clock(), threshold=1)
    await _search(agg, "A")
    result = await _search(agg, "B")
    assert {s.error.code for s in result.shops} == {"unavailable"}
    assert result.status == "failed"


@pytest.mark.asyncio
async def test_status_reports_open_shop_without_details():
    adapter = _failing()
    agg = _agg([adapter], _Clock(), threshold=1)
    await _search(agg, "A")
    await _search(agg, "B")
    status = agg.status()[0]
    assert status.ok is False
    assert status.last_error == "Unavailable: Shop temporarily unavailable"
    assert "http" not in status.last_error


@pytest.mark.asyncio
async def test_extra_names_count_as_one_failure():
    adapter = _failing()
    agg = _agg([adapter], _Clock(), threshold=2)
    await agg.search_with_status(SearchQuery(name="A"), extra_names=["B", "C"])
    assert adapter.call_count == 3
    result = await agg.search_with_status(SearchQuery(name="A2"), extra_names=["B2"])
    assert result.shops[0].error.code == "adapter_error"  # only 1 failure counted before this
    result = await agg.search_with_status(SearchQuery(name="A3"), extra_names=["B3"])
    assert result.shops[0].error.code == "unavailable"


def test_env_defaults(monkeypatch):
    monkeypatch.delenv("CZ_MTG_SHOP_FAILURE_THRESHOLD", raising=False)
    monkeypatch.delenv("CZ_MTG_SHOP_COOLDOWN_S", raising=False)
    agg = Aggregator([])
    assert agg._failure_threshold == 3
    assert agg._cooldown_s == 900.0


def test_env_overrides(monkeypatch):
    monkeypatch.setenv("CZ_MTG_SHOP_FAILURE_THRESHOLD", "5")
    monkeypatch.setenv("CZ_MTG_SHOP_COOLDOWN_S", "30.5")
    agg = Aggregator([])
    assert agg._failure_threshold == 5
    assert agg._cooldown_s == 30.5


@pytest.mark.parametrize("value", ["0", "-1", "abc", "1.5", ""])
def test_invalid_threshold_fails(monkeypatch, value):
    monkeypatch.setenv("CZ_MTG_SHOP_FAILURE_THRESHOLD", value)
    with pytest.raises(ValueError, match="CZ_MTG_SHOP_FAILURE_THRESHOLD"):
        Aggregator([])


@pytest.mark.parametrize("value", ["0", "-5", "abc", "inf", "nan", ""])
def test_invalid_cooldown_fails(monkeypatch, value):
    monkeypatch.setenv("CZ_MTG_SHOP_COOLDOWN_S", value)
    with pytest.raises(ValueError, match="CZ_MTG_SHOP_COOLDOWN_S"):
        Aggregator([])


def _status_error(code):
    request = httpx.Request("GET", "https://shop.example/search")
    return httpx.HTTPStatusError("bad", request=request, response=httpx.Response(code, request=request))


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [
    httpx.ReadTimeout("slow"),
    httpx.ConnectError("down"),
    _status_error(503),
    _status_error(429),
])
async def test_shop_faults_count(exc):
    adapter = StubAdapter("tolarie", raise_exc=exc)
    agg = _agg([adapter], _Clock(), threshold=2)
    await _search(agg, "a")
    await _search(agg, "b")
    assert (await _search(agg, "c")).shops[0].error.code == "unavailable"
    assert adapter.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [
    _status_error(403),
    _status_error(404),
    RuntimeError("manaleak search layout changed"),
    ValueError("bad json"),
])
async def test_neutral_errors_never_open(exc):
    adapter = StubAdapter("tolarie", raise_exc=exc)
    agg = _agg([adapter], _Clock(), threshold=1)
    for i in range(4):
        result = await _search(agg, f"q{i}")
        assert result.shops[0].error.code == "adapter_error"
    assert adapter.call_count == 4


@pytest.mark.asyncio
async def test_wrapped_httpx_cause_is_recognised():
    try:
        try:
            raise httpx.ReadTimeout("slow")
        except httpx.ReadTimeout as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as wrapped:
        exc = wrapped
    agg = _agg([StubAdapter("tolarie", raise_exc=exc)], _Clock(), threshold=1)
    await _search(agg, "a")
    assert (await _search(agg, "b")).shops[0].error.code == "unavailable"


@pytest.mark.asyncio
async def test_outer_timeout_is_neutral(monkeypatch):
    import cz_mtg_compare.aggregator as agg_mod

    monkeypatch.setattr(agg_mod, "PER_SHOP_TIMEOUT_S", 0.01)
    adapter = StubAdapter("tolarie", [make_offer("tolarie")], delay_s=0.5)
    agg = _agg([adapter], _Clock(), threshold=1)
    for i in range(3):
        result = await _search(agg, f"q{i}")
        assert result.shops[0].error.code == "timeout"
    assert adapter.call_count == 3


@pytest.mark.asyncio
async def test_neutral_does_not_reset_counter():
    state = {"exc": httpx.ConnectError("x")}

    class _Var(StubAdapter):
        async def search(self, query):
            self.call_count += 1
            raise state["exc"]

    adapter = _Var("tolarie")
    agg = _agg([adapter], _Clock(), threshold=2)
    await _search(agg, "a")  # fault 1
    state["exc"] = _status_error(404)
    await _search(agg, "b")  # neutral: no reset
    state["exc"] = httpx.ConnectError("x")
    await _search(agg, "c")  # fault 2 -> open
    assert (await _search(agg, "d")).shops[0].error.code == "unavailable"


@pytest.mark.asyncio
async def test_any_success_among_subqueries_wins_over_fault():
    adapter = StubAdapter("tolarie", [make_offer("tolarie")])
    orig = adapter.search

    async def search(query):
        if query.name.startswith("B"):
            adapter.call_count += 1
            raise httpx.ConnectError("x")
        return await orig(query)

    adapter.search = search
    agg = _agg([adapter], _Clock(), threshold=1)
    for i in range(3):
        result = await agg.search_with_status(SearchQuery(name=f"A{i}"), extra_names=[f"B{i}"])
        assert result.shops[0].status == "success"
    # one sub-query succeeded each time; breaker never opened
    assert agg._breakers["tolarie"].opened_at is None


@pytest.mark.asyncio
async def test_neutral_trial_releases_without_recording():
    clock = _Clock()
    state = {"exc": httpx.ConnectError("x")}

    class _Var(StubAdapter):
        async def search(self, query):
            self.call_count += 1
            raise state["exc"]

    adapter = _Var("tolarie")
    agg = _agg([adapter], clock, threshold=1)
    await _search(agg, "a")  # open
    clock.now += 901
    state["exc"] = _status_error(404)
    result = await _search(agg, "trial")
    assert result.shops[0].error.code == "adapter_error"
    assert agg._breakers["tolarie"].trial_in_flight is False
    # still open; the next request becomes a new trial immediately
    state["exc"] = httpx.ConnectError("x")
    await _search(agg, "trial2")
    assert adapter.call_count == 3
    assert (await _search(agg, "after")).shops[0].error.code == "unavailable"


@pytest.mark.asyncio
async def test_cancelled_trial_releases_flag():
    clock = _Clock()
    adapter = StubAdapter("tolarie", raise_exc=httpx.ConnectError("x"))
    agg = _agg([adapter], clock, threshold=1)
    await _search(agg, "a")
    clock.now += 901
    adapter._raise = None
    adapter._offers = []
    adapter._delay = 5
    task = asyncio.create_task(_search(agg, "trial"))
    await asyncio.sleep(0.05)
    assert agg._breakers["tolarie"].trial_in_flight is True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    breaker = agg._breakers["tolarie"]
    assert breaker.trial_in_flight is False
    assert breaker.opened_at is not None and breaker.failures == 1


@pytest.mark.asyncio
async def test_cache_hit_does_not_reset_counter():
    state = {"raise": False}

    class _Var(StubAdapter):
        async def search(self, query):
            self.call_count += 1
            if state["raise"]:
                raise httpx.ConnectError("x")
            return [make_offer("tolarie")]

    adapter = _Var("tolarie")
    agg = _agg([adapter], _Clock(), threshold=2)
    await _search(agg, "cached")  # success, cached
    state["raise"] = True
    await _search(agg, "f1")  # fault 1
    await _search(agg, "cached")  # cache hit: must not reset
    result = await _search(agg, "f2")  # fault 2 -> open
    assert result.shops[0].error.code == "adapter_error"
    assert (await _search(agg, "f3")).shops[0].error.code == "unavailable"


@pytest.mark.asyncio
async def test_trial_served_from_cache_does_not_close_breaker():
    clock = _Clock()
    state = {"raise": False}

    class _Var(StubAdapter):
        async def search(self, query):
            self.call_count += 1
            if state["raise"]:
                raise httpx.ConnectError("x")
            return [make_offer("tolarie")]

    adapter = _Var("tolarie")
    agg = _agg([adapter], clock, threshold=1)
    await _search(agg, "cached")
    state["raise"] = True
    await _search(agg, "f1")  # open
    clock.now += 901
    result = await _search(agg, "cached")  # cache hit after cooldown
    assert result.shops[0].status == "success"
    breaker = agg._breakers["tolarie"]
    assert breaker.opened_at is not None
    assert breaker.trial_in_flight is False
    assert adapter.call_count == 2


@pytest.mark.asyncio
async def test_cached_offers_served_while_open():
    state = {"raise": False}

    class _Var(StubAdapter):
        async def search(self, query):
            self.call_count += 1
            if state["raise"]:
                raise httpx.ConnectError("x")
            return [make_offer("tolarie")]

    adapter = _Var("tolarie")
    agg = _agg([adapter], _Clock(), threshold=1)
    await _search(agg, "cached")
    state["raise"] = True
    await _search(agg, "f1")  # open
    assert (await _search(agg, "f2")).shops[0].error.code == "unavailable"
    result = await _search(agg, "cached")
    assert result.shops[0].status == "success"
    assert len(result.offers) == 1
    assert adapter.call_count == 2


@pytest.mark.asyncio
async def test_non_trial_finishing_does_not_release_trial():
    clock = _Clock()
    adapter = StubAdapter("tolarie", raise_exc=httpx.ConnectError("x"), delay_s=0.05)
    agg = _agg([adapter], clock, threshold=2)
    # Two slow requests admitted while closed; the first failure is counted
    # when both finish. Open the breaker, then start a trial and let a late
    # non-trial request finish during it.
    late = asyncio.create_task(_search(agg, "late"))
    await asyncio.sleep(0.01)
    await _search(agg, "a")
    await _search(agg, "b")  # opens (2 faults)
    await late  # non-trial result arrives while open: ignored
    breaker = agg._breakers["tolarie"]
    assert breaker.opened_at is not None
    clock.now += 901
    adapter._raise = None
    adapter._offers = []
    adapter._delay = 0.2
    trial = asyncio.create_task(_search(agg, "trial"))
    await asyncio.sleep(0.02)
    assert breaker.trial_in_flight is True
    # a request that was not the trial must not clear the flag
    agg._record("tolarie", "fault", is_trial=False)
    assert breaker.trial_in_flight is True
    assert (await _search(agg, "other")).shops[0].error.code == "unavailable"
    await trial
    assert breaker.opened_at is None


def test_v1_shops_reports_open_shop_over_http():
    adapter = StubAdapter("tolarie", raise_exc=httpx.ConnectError("https://secret.example/?token=abc"))
    agg = Aggregator([adapter], failure_threshold=1, cooldown_s=900.0)
    service = CardCompareService(aggregator=agg)
    with TestClient(create_app(service)) as client:
        first = client.get("/v1/cards/compare", params={"name": "Lightning Bolt"})
        assert first.json()["shops"][0]["error"]["code"] == "adapter_error"
        second = client.get("/v1/cards/compare", params={"name": "Counterspell"})
        assert second.json()["shops"][0]["error"]["code"] == "unavailable"
        response = client.get("/v1/shops")
    assert response.status_code == 200
    row = next(r for r in response.json() if r["shop"] == "tolarie") if isinstance(response.json(), list) else None
    assert row is not None
    assert row["ok"] is False
    assert row["last_error"] == "Unavailable: Shop temporarily unavailable"
    assert "secret" not in response.text


@pytest.mark.asyncio
async def test_burst_of_failures_counts_once(monkeypatch):
    monkeypatch.setattr(aggregator_mod, "BREAKER_BURST_WINDOW_S", 5.0)
    adapter = _failing()
    clock = _Clock()
    agg = _agg([adapter], clock)
    await asyncio.gather(*(_search(agg, f"c{i}") for i in range(6)))
    assert adapter.call_count == 6
    # still closed: one wave counted as a single failure
    result = await _search(agg, "next")
    assert result.shops[0].error.code == "adapter_error"
    assert adapter.call_count == 7


@pytest.mark.asyncio
async def test_failures_spaced_beyond_window_open_breaker(monkeypatch):
    monkeypatch.setattr(aggregator_mod, "BREAKER_BURST_WINDOW_S", 5.0)
    adapter = _failing()
    clock = _Clock()
    agg = _agg([adapter], clock)
    for i in range(3):
        await _search(agg, f"c{i}")
        clock.now += 5.5
    result = await _search(agg, "after")
    assert adapter.call_count == 3
    assert result.shops[0].error.code == "unavailable"


@pytest.mark.asyncio
async def test_success_resets_burst_tracking(monkeypatch):
    monkeypatch.setattr(aggregator_mod, "BREAKER_BURST_WINDOW_S", 5.0)
    state = {"raise": True}

    class _Flaky(StubAdapter):
        async def search(self, query):
            self.call_count += 1
            if state["raise"]:
                raise httpx.ConnectError("x")
            return [make_offer("tolarie")]

    adapter = _Flaky("tolarie")
    clock = _Clock()
    agg = _agg([adapter], clock)
    await _search(agg, "a")
    clock.now += 6
    state["raise"] = False
    await _search(agg, "b")
    state["raise"] = True
    # immediately after the success: counts as a fresh failure, not a burst member
    for i in range(3):
        clock.now += 6
        await _search(agg, f"d{i}")
    assert (await _search(agg, "x")).shops[0].error.code == "unavailable"


def _http_429(host="tolarie.cz"):
    request = httpx.Request("GET", f"https://{host}/x")
    response = httpx.Response(429, request=request)
    return httpx.HTTPStatusError("429", request=request, response=response)


@pytest.mark.asyncio
async def test_429_with_recorded_pause_does_not_count(monkeypatch):
    monkeypatch.setattr(aggregator_mod, "BREAKER_BURST_WINDOW_S", 5.0)
    monkeypatch.setattr(http_client, "_pause_until", {})
    monkeypatch.setattr(http_client, "_pause_recorded_at", {})
    http_client.pause_host("www.tolarie.cz", 5.0)
    adapter = StubAdapter("tolarie", raise_exc=_http_429())
    clock = _Clock()
    agg = _agg([adapter], clock)
    for i in range(6):
        clock.now += 6
        await _search(agg, f"c{i}")
    assert adapter.call_count == 6
    result = await _search(agg, "after")
    assert result.shops[0].error.code == "adapter_error"


@pytest.mark.asyncio
async def test_429_without_recorded_pause_still_counts(monkeypatch):
    monkeypatch.setattr(aggregator_mod, "BREAKER_BURST_WINDOW_S", 5.0)
    monkeypatch.setattr(http_client, "_pause_until", {})
    monkeypatch.setattr(http_client, "_pause_recorded_at", {})
    adapter = StubAdapter("tolarie", raise_exc=_http_429())
    clock = _Clock()
    agg = _agg([adapter], clock)
    for i in range(3):
        clock.now += 6
        await _search(agg, f"c{i}")
    result = await _search(agg, "after")
    assert result.shops[0].error.code == "unavailable"
