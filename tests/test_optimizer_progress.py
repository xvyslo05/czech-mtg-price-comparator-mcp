"""Progress callback, cancellation and concurrency env of DecklistOptimizer."""
from __future__ import annotations

import asyncio

import pytest

from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.models import SearchQuery
from cz_mtg_compare.optimizer import OPTIMIZE_CONCURRENCY_ENV, DecklistOptimizer

from ._factories import StubAdapter, make_offer


async def test_progress_called_once_per_card_in_order():
    adapter = StubAdapter("tolarie", table={"a": [make_offer(shop="tolarie")], "b": []})
    calls = []
    result = await DecklistOptimizer(Aggregator([adapter])).optimize(
        "1 A\n1 B", on_progress=lambda *args: calls.append(args)
    )
    assert result.unique_cards == 2
    assert [(d, t) for d, t, _, _ in calls] == [(1, 2), (2, 2)]
    assert sorted((n, o) for _, _, n, o in calls) == [("A", 1), ("B", 0)]


async def test_async_progress_callback_is_awaited():
    seen = []

    async def cb(done, total, name, offers):
        await asyncio.sleep(0)
        seen.append(done)

    await DecklistOptimizer(Aggregator([StubAdapter("tolarie", [])])).optimize(
        "1 A\n1 B\n1 C", on_progress=cb
    )
    assert seen == [1, 2, 3]


class _Blocking(StubAdapter):
    def __init__(self) -> None:
        super().__init__("tolarie", [])
        self.started = 0
        self.cancelled = 0
        self.gate = asyncio.Event()

    async def search(self, query: SearchQuery):
        self.started += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


async def test_cancelling_optimize_cancels_in_flight_searches():
    adapter = _Blocking()
    task = asyncio.create_task(
        DecklistOptimizer(Aggregator([adapter])).optimize("1 A\n1 B\n1 C")
    )
    for _ in range(50):
        if adapter.started == 3:
            break
        await asyncio.sleep(0.01)
    assert adapter.started == 3
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert adapter.cancelled == 3


async def test_concurrency_env(monkeypatch):
    monkeypatch.setenv(OPTIMIZE_CONCURRENCY_ENV, "2")
    adapter = StubAdapter("tolarie", [], delay_s=0.02, track_concurrency=True)
    await DecklistOptimizer(Aggregator([adapter])).optimize("\n".join(f"1 C{i}" for i in range(6)))
    assert adapter.peak_concurrency == 2


@pytest.mark.parametrize("value", ["0", "-1", "abc", ""])
def test_invalid_concurrency_env_raises(monkeypatch, value):
    monkeypatch.setenv(OPTIMIZE_CONCURRENCY_ENV, value)
    with pytest.raises(ValueError, match=OPTIMIZE_CONCURRENCY_ENV):
        DecklistOptimizer(Aggregator([StubAdapter("tolarie", [])]))


class _FastA_BlockRest(StubAdapter):
    def __init__(self) -> None:
        super().__init__("tolarie", [])
        self.cancelled = 0
        self.blocked = 0

    async def search(self, query: SearchQuery):
        if query.name == "A":
            while self.blocked < 2:  # let the siblings start first
                await asyncio.sleep(0)
            return []
        self.blocked += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


async def test_failing_progress_callback_cancels_sibling_searches():
    adapter = _FastA_BlockRest()

    def boom(*args):
        raise RuntimeError("boom")

    opt = DecklistOptimizer(Aggregator([adapter]))
    with pytest.raises(RuntimeError, match="boom"):
        await opt.optimize("1 A\n1 B\n1 C", on_progress=boom)
    assert adapter.cancelled == 2
