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

from ._factories import FakeScryfall, StubAdapter, fake_card, make_offer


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
async def test_concurrent_requests_during_trial_wait_and_go_through_after_success():
    clock = _Clock()
    state = {"raise": True}

    class _Var(StubAdapter):
        async def search(self, query):
            self.call_count += 1
            await asyncio.sleep(0.02)
            if state["raise"]:
                raise httpx.ConnectError("x")
            return [make_offer("tolarie", url=f"https://example.com/{query.name}")]

    adapter = _Var("tolarie")
    agg = _agg([adapter], clock)
    for i in range(3):
        await _search(agg, f"c{i}")
    clock.now += 901
    state["raise"] = False
    adapter.call_count = 0
    results = await asyncio.gather(*(_search(agg, f"p{i}") for i in range(5)))
    assert [r.shops[0].status for r in results] == ["success"] * 5
    assert adapter.call_count == 5  # one trial + four waiters, each asked once
    assert agg._breakers["tolarie"].opened_at is None


@pytest.mark.asyncio
async def test_waiters_are_skipped_after_failed_trial():
    clock = _Clock()
    adapter = StubAdapter("tolarie", raise_exc=httpx.ConnectError("x"), delay_s=0.01)
    agg = _agg([adapter], clock)
    for i in range(3):
        await _search(agg, f"c{i}")
    clock.now += 901
    results = await asyncio.gather(*(_search(agg, f"p{i}") for i in range(5)))
    assert adapter.call_count == 4  # waiters never reached the shop
    assert sorted(r.shops[0].error.code for r in results) == ["adapter_error"] + ["unavailable"] * 4
    skipped = [r.shops[0] for r in results if r.shops[0].error.code == "unavailable"]
    assert all(s.duration_ms == 0 for s in skipped)


@pytest.mark.asyncio
async def test_waiter_gives_up_after_trial_wait(monkeypatch):
    monkeypatch.setattr(aggregator_mod, "TRIAL_WAIT_S", 0.05)
    clock = _Clock()
    adapter = StubAdapter("tolarie", raise_exc=httpx.ConnectError("x"))
    agg = _agg([adapter], clock, threshold=1)
    await _search(agg, "a")  # opens
    clock.now += 901
    adapter._raise = None
    adapter._offers = []
    adapter._delay = 5
    trial = asyncio.create_task(_search(agg, "trial"))
    await asyncio.sleep(0.01)
    assert agg._breakers["tolarie"].trial_in_flight is True
    calls = adapter.call_count
    result = await _search(agg, "waiter")
    assert result.shops[0].error.code == "unavailable"
    assert result.shops[0].duration_ms == 0
    assert adapter.call_count == calls
    assert agg._breakers["tolarie"].trial_in_flight is True  # waiter left the trial alone
    trial.cancel()
    with pytest.raises(asyncio.CancelledError):
        await trial


@pytest.mark.asyncio
async def test_cancelled_trial_hands_over_to_one_waiter():
    clock = _Clock()
    adapter = StubAdapter("tolarie", raise_exc=httpx.ConnectError("x"))
    agg = _agg([adapter], clock, threshold=1)
    await _search(agg, "a")  # opens
    clock.now += 901
    adapter._raise = None
    adapter._offers = []
    adapter._delay = 5
    trial = asyncio.create_task(_search(agg, "trial"))
    await asyncio.sleep(0.01)
    waiters = [asyncio.create_task(_search(agg, f"w{i}")) for i in range(3)]
    await asyncio.sleep(0.01)
    assert adapter.call_count == 2  # the first failure and the trial
    adapter._delay = 0.05
    trial.cancel()
    with pytest.raises(asyncio.CancelledError):
        await trial
    await asyncio.sleep(0.01)  # the new trial is still sleeping
    assert adapter.call_count == 3  # exactly one waiter went to the shop
    results = await asyncio.gather(*waiters)
    # that waiter was the new trial; its success let the others through
    assert [r.shops[0].status for r in results] == ["success"] * 3
    assert adapter.call_count == 5
    assert agg._breakers["tolarie"].opened_at is None


@pytest.mark.asyncio
async def test_neutral_trial_hands_over_to_one_waiter():
    clock = _Clock()
    state = {"exc": httpx.ConnectError("x")}

    class _Var(StubAdapter):
        async def search(self, query):
            self.call_count += 1
            exc = state["exc"]  # the answer is decided when the call starts
            await asyncio.sleep(0.02)
            if exc is not None:
                raise exc
            return []

    adapter = _Var("tolarie")
    agg = _agg([adapter], clock, threshold=1)
    await _search(agg, "a")  # opens
    clock.now += 901
    state["exc"] = _status_error(404)  # neutral trial
    first = asyncio.create_task(_search(agg, "trial"))
    await asyncio.sleep(0.005)
    state["exc"] = None
    waiters = [asyncio.create_task(_search(agg, f"w{i}")) for i in range(3)]
    await first
    await asyncio.sleep(0.005)  # the new trial is still sleeping (0.02 s)
    assert adapter.call_count == 3  # failure, neutral trial, exactly one new trial
    results = await asyncio.gather(*waiters)
    assert [r.shops[0].status for r in results] == ["success"] * 3
    assert adapter.call_count == 5  # failure, neutral trial, new trial + two waiters
    assert agg._breakers["tolarie"].opened_at is None


@pytest.mark.asyncio
async def test_late_non_trial_success_closes_open_breaker():
    clock = _Clock()
    adapter = StubAdapter("tolarie", raise_exc=httpx.ConnectError("x"))
    agg = _agg([adapter], clock, threshold=1)
    await _search(agg, "a")  # opens
    breaker = agg._breakers["tolarie"]
    assert breaker.opened_at is not None
    agg._record("tolarie", "success", is_trial=False)
    assert breaker.opened_at is None
    assert breaker.failures == 0
    assert breaker.last_counted_at is None


@pytest.mark.asyncio
async def test_late_non_trial_fault_and_neutral_are_ignored_while_open():
    clock = _Clock()
    adapter = StubAdapter("tolarie", raise_exc=httpx.ConnectError("x"))
    agg = _agg([adapter], clock, threshold=1)
    await _search(agg, "a")  # opens
    breaker = agg._breakers["tolarie"]
    opened_at = breaker.opened_at
    clock.now += 10
    agg._record("tolarie", "fault", is_trial=False)
    agg._record("tolarie", "neutral", is_trial=False)
    assert breaker.opened_at == opened_at
    assert breaker.failures == 1


@pytest.mark.asyncio
async def test_late_success_wakes_waiters_and_keeps_trial_flag():
    clock = _Clock()
    adapter = StubAdapter("tolarie", raise_exc=httpx.ConnectError("x"))
    agg = _agg([adapter], clock, threshold=1)
    await _search(agg, "a")  # opens
    clock.now += 901
    adapter._raise = None
    adapter._offers = []
    adapter._delay = 0.2
    trial = asyncio.create_task(_search(agg, "trial"))
    await asyncio.sleep(0.01)
    adapter._delay = 0.01  # the trial keeps its long sleep; the waiter is quick
    waiter = asyncio.create_task(_search(agg, "waiter"))
    await asyncio.sleep(0.01)
    breaker = agg._breakers["tolarie"]
    agg._record("tolarie", "success", is_trial=False)  # a late request succeeded
    assert breaker.trial_in_flight is True
    result = await waiter  # woken at once, not after the trial
    assert result.shops[0].status == "success"
    assert not trial.done()
    await trial
    assert breaker.trial_in_flight is False
    assert breaker.opened_at is None


@pytest.mark.asyncio
async def test_incident_late_success_closes_breaker_for_in_flight_requests(monkeypatch):
    # Requests admitted before the breaker opened that succeed afterwards
    # close it instead of leaving it open for the whole cooldown.
    monkeypatch.setattr(aggregator_mod, "BREAKER_BURST_WINDOW_S", 5.0)
    clock = _Clock()
    adapter = StubAdapter("tolarie", raise_exc=httpx.ConnectError("x"))
    agg = _agg([adapter], clock)
    slow = StubAdapter("tolarie", [make_offer("tolarie")], delay_s=0.05)
    inflight = asyncio.create_task(agg._search_shop(slow, [SearchQuery(name="late")]))
    await asyncio.sleep(0.01)
    for i in range(3):
        await _search(agg, f"c{i}")
        clock.now += 5.5
    assert agg._breakers["tolarie"].opened_at is not None
    await inflight
    assert agg._breakers["tolarie"].opened_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("exc_factory", [
    lambda: httpx.ConnectTimeout("t"),
    lambda: httpx.ConnectError("e"),
])
async def test_local_outage_never_opens_breakers(exc_factory):
    adapters = [
        StubAdapter("tolarie", raise_exc=exc_factory()),
        StubAdapter("najada", raise_exc=exc_factory()),
    ]
    agg = _agg(adapters, _Clock(), threshold=1)
    for i in range(6):
        result = await _search(agg, f"c{i}")
        assert {s.error.code for s in result.shops} == {"adapter_error"}
    assert all(a.call_count == 6 for a in adapters)
    assert all(b.opened_at is None for b in agg._breakers.values())


@pytest.mark.asyncio
async def test_transport_error_counts_when_another_shop_answers_first():
    bad = StubAdapter("tolarie", raise_exc=httpx.ConnectTimeout("t"), delay_s=0.02)
    good = StubAdapter("najada", [make_offer("najada", "A")])
    agg = _agg([bad, good], _Clock(), threshold=1)
    await _search(agg, "A")
    assert agg._breakers["tolarie"].opened_at is not None
    assert agg._breakers["najada"].opened_at is None
    assert (await _search(agg, "B")).shops[0].error.code == "unavailable"


@pytest.mark.asyncio
async def test_http_5xx_from_all_shops_with_no_answer_counts():
    adapters = [
        StubAdapter("tolarie", raise_exc=_status_error(503)),
        StubAdapter("najada", raise_exc=_status_error(503)),
    ]
    agg = _agg(adapters, _Clock(), threshold=1)
    await _search(agg, "A")
    assert all(b.opened_at is not None for b in agg._breakers.values())


@pytest.mark.asyncio
async def test_single_shop_transport_errors_count():
    adapter = StubAdapter("tolarie", raise_exc=httpx.ConnectTimeout("t"))
    agg = _agg([adapter], _Clock(), threshold=1)
    await _search(agg, "A")
    assert agg._breakers["tolarie"].opened_at is not None


@pytest.mark.asyncio
async def test_transport_error_counts_when_shop_answered_during_request():
    # An answer received after the request went out shows the network works,
    # even a 404 from another shop.
    bad = StubAdapter("tolarie", raise_exc=httpx.ConnectTimeout("t"), delay_s=0.02)
    other = StubAdapter("najada", raise_exc=_status_error(404))
    agg = _agg([bad, other], _Clock(), threshold=1)
    await _search(agg, "A")
    assert agg._breakers["tolarie"].opened_at is not None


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
    # HTTP 503 answers: transport errors from every shop would be read as a
    # local network problem and never open the breakers.
    agg = _agg(
        [
            StubAdapter("tolarie", raise_exc=_status_error(503)),
            StubAdapter("najada", raise_exc=_status_error(503)),
        ],
        _Clock(),
        threshold=1,
    )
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
    calls = adapter.call_count
    trial = asyncio.create_task(_search(agg, "trial"))
    await asyncio.sleep(0.02)
    assert breaker.trial_in_flight is True
    # a request that was not the trial must not clear the flag
    agg._record("tolarie", "fault", is_trial=False)
    assert breaker.trial_in_flight is True
    # another request waits for the trial and only the trial hits the shop
    other = asyncio.create_task(_search(agg, "other"))
    await asyncio.sleep(0.02)
    assert adapter.call_count == calls + 1
    assert not other.done()
    await trial
    assert breaker.opened_at is None
    assert (await other).shops[0].status == "success"
    assert adapter.call_count == calls + 2


def test_v1_shops_reports_open_shop_over_http():
    adapter = StubAdapter("tolarie", raise_exc=httpx.ConnectError("https://secret.example/?token=abc"))
    agg = Aggregator([adapter], failure_threshold=1, cooldown_s=900.0)
    known = {name.lower(): fake_card(name) for name in ("Lightning Bolt", "Counterspell")}
    service = CardCompareService(aggregator=agg, scryfall=FakeScryfall(exact=known, resolvable=known))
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
async def test_429_with_recorded_pause_counts(monkeypatch):
    monkeypatch.setattr(aggregator_mod, "BREAKER_BURST_WINDOW_S", 5.0)
    monkeypatch.setattr(http_client, "_pause_until", {})
    monkeypatch.setattr(http_client, "_pause_recorded_at", {})
    http_client.pause_host("www.tolarie.cz", 5.0)
    adapter = StubAdapter("tolarie", raise_exc=_http_429())
    clock = _Clock()
    agg = _agg([adapter], clock)
    for i in range(3):
        clock.now += 6
        await _search(agg, f"c{i}")
    result = await _search(agg, "after")
    assert result.shops[0].error.code == "unavailable"
    assert adapter.call_count == 3


@pytest.mark.asyncio
async def test_host_paused_never_opens(monkeypatch):
    monkeypatch.setattr(aggregator_mod, "BREAKER_BURST_WINDOW_S", 5.0)
    adapter = StubAdapter("tolarie", raise_exc=http_client.HostPaused("wait"))
    clock = _Clock()
    agg = _agg([adapter], clock, threshold=1)
    for i in range(6):
        clock.now += 6
        result = await _search(agg, f"c{i}")
        assert result.shops[0].error.code == "adapter_error"
    assert adapter.call_count == 6


@pytest.mark.asyncio
async def test_read_timeout_has_its_own_message_and_counts():
    adapter = StubAdapter("tolarie", raise_exc=httpx.ReadTimeout("slow"))
    agg = _agg([adapter], _Clock(), threshold=1)
    result = await _search(agg, "a")
    assert result.shops[0].error.code == "adapter_error"
    assert result.shops[0].error.message == aggregator_mod.READ_TIMEOUT_MESSAGE
    assert agg.status()[0].last_error == "ReadTimeout"
    assert (await _search(agg, "b")).shops[0].error.code == "unavailable"


@pytest.mark.asyncio
async def test_connect_timeout_stays_adapter_error():
    agg = _agg([StubAdapter("tolarie", raise_exc=httpx.ConnectTimeout("t"))], _Clock())
    assert (await _search(agg, "a")).shops[0].error.code == "adapter_error"


@pytest.mark.asyncio
async def test_failure_log_line_has_status_and_host_but_no_path(caplog):
    agg = _agg([StubAdapter("tolarie", raise_exc=_http_429())], _Clock())
    await _search(agg, "Sol Ring")
    assert "adapter tolarie failed: HTTPStatusError 429 tolarie.cz" in caplog.messages
    assert "/x" not in caplog.text and "Sol Ring" not in caplog.text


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


_INCIDENT_CARDS = [
    "Basalt Monolith", "Training Grounds", "Isochron Scepter", "Pili-Pala", "Grand Architect",
    "Energy Refractor", "Rings of Brighthearth", "Walking Ballista", "Liquimetal Coating",
    "Liquimetal Torque", "Coldsteel Heart", "Fabricate", "Whir of Invention", "Tribute Mage",
    "Muddle the Mixture", "Lightning Greaves", "Pongify", "Reality Shift",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_pass", [False, True])
async def test_list_search_survives_short_network_outage(monkeypatch, retry_pass):
    """Incident: our outbound network was down for a moment, the breaker opened,
    and the next list search found one card (the rest waited out as "unavailable").
    Without the retry pass every card must still be asked exactly once: the
    waiters of the half-open trial go to the shop instead of being skipped."""
    from cz_mtg_compare import optimizer as optimizer_mod
    from cz_mtg_compare.optimizer import DecklistOptimizer

    if not retry_pass:
        monkeypatch.setattr(optimizer_mod, "RETRY_CODES", ())

    monkeypatch.setattr(aggregator_mod, "BREAKER_BURST_WINDOW_S", 5.0)
    table = {
        name.lower(): [
            make_offer(
                "tolarie", name, 10 + i,
                url=f"https://example.com/tolarie/{name.lower().replace(' ', '-')}",
            )
        ]
        for i, name in enumerate(_INCIDENT_CARDS)
    }
    adapter = StubAdapter("tolarie", table=table, delay_s=0.05, raise_exc=httpx.ConnectTimeout("t"))
    clock = _Clock()
    agg = _agg([adapter], clock)
    for i in range(3):  # three bursts of failures, spaced beyond the burst window
        await _search(agg, f"outage{i}")
        clock.now += 5.5
    assert agg._breakers["tolarie"].opened_at is not None

    adapter._raise = None  # the network is back
    clock.now += 901  # past the cooldown
    calls_before = adapter.call_count
    result = await DecklistOptimizer(agg).optimize(
        "\n".join(f"1 {n}" for n in _INCIDENT_CARDS), strategy="fewest_shops"
    )
    assert [p.name for p in result.picks if p.missing] == []
    assert len([p for p in result.picks if not p.missing]) == 18
    assert result.shop_status[0].status == "success"
    assert result.shop_status[0].failed_cards == 0
    if not retry_pass:
        assert adapter.call_count - calls_before == len(_INCIDENT_CARDS)


@pytest.mark.asyncio
async def test_stale_trial_event_does_not_freeze_the_loop(monkeypatch):
    """A late success closes the breaker while a trial is in flight; the breaker
    then re-opens and its cooldown passes before that trial ends. A new request
    waits for the trial without spinning and ends with the trial's outcome."""
    monkeypatch.setattr(aggregator_mod, "TRIAL_WAIT_S", 1.0)
    clock = _Clock()
    shop = StubAdapter("tolarie", raise_exc=httpx.ConnectError("x"))
    agg = _agg([shop], clock, threshold=1, cooldown=10.0)
    breaker = agg._breakers["tolarie"]
    late = StubAdapter("tolarie", [make_offer("tolarie")], delay_s=0.1)
    late_task = asyncio.create_task(agg._search_shop(late, [SearchQuery(name="late")]))
    await asyncio.sleep(0.01)
    await _search(agg, "f1")  # opens (threshold 1)
    assert breaker.opened_at is not None
    clock.now += 11  # cooldown over
    slow_trial = StubAdapter("tolarie", [], delay_s=0.3)
    trial = asyncio.create_task(agg._search_shop(slow_trial, [SearchQuery(name="t")]))
    await asyncio.sleep(0.01)
    assert breaker.trial_in_flight
    await late_task  # late success: closes, the trial keeps running
    assert breaker.opened_at is None and breaker.trial_in_flight
    # the still-running trial got a fresh, unset event for later waiters
    assert breaker.trial_event is not None and not breaker.trial_event.is_set()
    await _search(agg, "f2")  # closed again: the fault counts and re-opens
    assert breaker.opened_at is not None
    clock.now += 11  # cooldown over again while the old trial still runs
    shop._raise = None
    shop._offers = [make_offer("tolarie")]

    ticks = 0

    async def heartbeat():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.01)

    beat = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.03)
    before = ticks
    started = asyncio.get_running_loop().time()
    result = await _search(agg, "w")
    elapsed = asyncio.get_running_loop().time() - started
    beat.cancel()
    await asyncio.gather(beat, trial, return_exceptions=True)
    assert ticks - before >= 5  # the loop kept running while the request waited
    assert elapsed < 0.9  # ended with the trial, not by running out of patience
    assert result.shops[0].status == "success"  # the trial succeeded: pass
    assert breaker.opened_at is None and not breaker.trial_in_flight


def _real_clock():
    import time

    return time.monotonic()


@pytest.mark.asyncio
async def test_fast_failing_shop_opens_breaker_among_healthy_shops():
    # The dead shop fails before the healthy ones answer; its fault must still
    # count, because the decision waits for every shop of the search.
    dead = StubAdapter("tolarie", raise_exc=httpx.ConnectError("refused"))
    healthy = [
        StubAdapter(s, [make_offer(s, "A")], delay_s=0.02) for s in ("najada", "rishada")
    ]
    agg = Aggregator([dead, *healthy], failure_threshold=3, cooldown_s=900.0, time_func=_real_clock)
    for i in range(3):
        result = await _search(agg, f"A{i}")
        assert next(s for s in result.shops if s.shop == "tolarie").error.code == "adapter_error"
    assert agg._breakers["tolarie"].opened_at is not None
    assert all(agg._breakers[s].opened_at is None for s in ("najada", "rishada"))
    assert (await _search(agg, "A9")).shops[0].error.code == "unavailable"
    assert dead.call_count == 3


@pytest.mark.asyncio
async def test_cancelled_search_waiting_on_round_releases_trial():
    clock = _Clock()
    dead = StubAdapter("tolarie", raise_exc=httpx.ConnectError("refused"))
    hang = StubAdapter("najada", [], delay_s=30)
    agg = _agg([dead, hang], clock, threshold=1, cooldown=900.0)
    breaker = agg._breakers["tolarie"]
    breaker.opened_at = clock.now - 1000  # cooldown over: the next request is the trial
    search = asyncio.create_task(_search(agg, "A"))
    await asyncio.sleep(0.02)  # the trial failed fast and waits on the round
    assert dead.call_count == 1 and breaker.trial_in_flight
    search.cancel()
    with pytest.raises(asyncio.CancelledError):
        await search
    await asyncio.sleep(0)
    assert not breaker.trial_in_flight
    assert breaker.opened_at is not None and breaker.failures == 0  # nothing recorded
    assert [t for t in asyncio.all_tasks() if t is not asyncio.current_task()] == []


@pytest.mark.asyncio
async def test_shop_waiting_for_another_searchs_trial_does_not_hold_the_round():
    # Two searches could otherwise wait on each other (each one's trial waiting
    # for its round, each round waiting for the other search's trial). A shop
    # that waits for a trial leaves the round first, so the fast-failing shop
    # is judged at once, before the trial's later answer.
    clock = _Clock()
    dead = StubAdapter("tolarie", raise_exc=httpx.ConnectError("refused"))
    slow = StubAdapter("najada", [make_offer("najada", "A")], delay_s=0.2)
    agg = _agg([dead, slow], clock, threshold=1)
    agg._breakers["najada"].opened_at = clock.now - 1000  # half-open
    trial = asyncio.create_task(agg.search_with_status(SearchQuery(name="T"), shops=["najada"]))
    await asyncio.sleep(0.01)
    assert agg._breakers["najada"].trial_in_flight
    result = await _search(agg, "A")  # najada waits for the trial, tolarie fails fast
    await trial
    assert agg._breakers["tolarie"].opened_at is None
    assert agg._breakers["tolarie"].failures == 0
    assert next(s for s in result.shops if s.shop == "najada").status == "success"


class _ClockBumpingShop(StubAdapter):
    """Healthy shop whose answer arrives at a later clock reading."""

    def __init__(self, shop_id, offers, clock):
        super().__init__(shop_id, offers)
        self._clock = clock

    async def search(self, query):
        self._clock.now += 1
        return await super().search(query)


@pytest.mark.asyncio
async def test_old_answer_does_not_excuse_later_transport_faults():
    clock = _Clock()
    adapters = [StubAdapter("tolarie", [make_offer("tolarie", "A")]),
                StubAdapter("najada", [make_offer("najada", "A")])]
    agg = _agg(adapters, clock, threshold=1)
    await _search(agg, "A")  # everyone answers at the current time
    clock.now += 10
    for adapter in adapters:
        adapter._raise = httpx.ConnectError("x")
    await _search(agg, "B")  # the answers predate this request: our own network
    assert all(b.opened_at is None for b in agg._breakers.values())


@pytest.mark.asyncio
async def test_answer_after_request_was_sent_makes_transport_faults_count():
    clock = _Clock()
    dead = StubAdapter("tolarie", raise_exc=httpx.ConnectError("x"))
    healthy = _ClockBumpingShop("najada", [make_offer("najada", "A")], clock)
    agg = _agg([dead, healthy], clock, threshold=1)
    await _search(agg, "A")
    assert agg._breakers["tolarie"].opened_at is not None
    assert agg._breakers["najada"].opened_at is None
