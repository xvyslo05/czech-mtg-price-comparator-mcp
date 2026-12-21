"""The decklist optimizer asks once more for cards a shop failed on while it
answered for other cards of the same list (a brief cut-off of our own network)."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import httpx
import pytest

from cz_mtg_compare import aggregator as aggregator_mod
from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.models import Offer, SearchQuery
from cz_mtg_compare.optimizer import DecklistOptimizer

from ._factories import StubAdapter, make_offer

Handler = Callable[[str, int], Awaitable[list[Offer]]]


class _Scripted(StubAdapter):
    """Shop whose answer per card name is decided by ``handler(name, attempt)``
    (attempt counts the calls for that name, starting at 1)."""

    def __init__(self, shop_id: str, handler: Handler) -> None:
        super().__init__(shop_id)
        self._handler = handler
        self.attempts: dict[str, int] = {}

    async def search(self, query: SearchQuery) -> list[Offer]:
        self.call_count += 1
        attempt = self.attempts[query.name] = self.attempts.get(query.name, 0) + 1
        return await self._handler(query.name, attempt)


def _offers(shop: str, name: str) -> list[Offer]:
    slug = name.lower().replace(" ", "-")
    return [make_offer(shop, name, 10, url=f"https://example.com/{shop}/{slug}")]


def _deck(*names: str) -> str:
    return "\n".join(f"1 {n}" for n in names)


def _status(result, shop):
    return next(s for s in result.shop_status if s.shop == shop)


async def test_failed_card_is_retried_and_found():
    async def handler(name, attempt):
        if name == "Alpha" and attempt == 1:
            raise httpx.ConnectTimeout("t")
        return _offers("tolarie", name)

    adapter = _Scripted("tolarie", handler)
    result = await DecklistOptimizer(Aggregator([adapter])).optimize(_deck("Alpha", "Beta", "Gamma"))
    assert all(not p.missing for p in result.picks)
    assert adapter.attempts["Alpha"] == 2
    assert adapter.attempts["Beta"] == 1
    status = _status(result, "tolarie")
    assert status.status == "success"
    assert status.failed_cards == 0


async def test_retry_only_asks_the_shops_that_failed_and_answered():
    async def flaky(name, attempt):
        if name == "Alpha" and attempt == 1:
            raise httpx.ConnectTimeout("t")
        return _offers("tolarie", name)

    async def broken(name, attempt):
        raise RuntimeError("layout changed")

    good = _Scripted("tolarie", flaky)
    bad = _Scripted("najada", broken)
    result = await DecklistOptimizer(Aggregator([good, bad])).optimize(_deck("Alpha", "Beta"))
    assert good.attempts["Alpha"] == 2
    assert bad.call_count == 2  # never answered: not retried
    assert _status(result, "tolarie").failed_cards == 0
    assert _status(result, "najada").status == "error"
    assert _status(result, "najada").failed_cards == 2


async def test_shop_failing_for_every_card_is_not_retried():
    async def handler(name, attempt):
        raise httpx.ConnectTimeout("t")

    adapter = _Scripted("tolarie", handler)
    result = await DecklistOptimizer(Aggregator([adapter])).optimize(_deck("A", "B", "C", "D"))
    assert adapter.call_count == 4
    status = _status(result, "tolarie")
    assert status.status == "error"
    assert status.failed_cards == 4


async def test_timeout_is_not_retried(monkeypatch):
    monkeypatch.setattr(aggregator_mod, "PER_SHOP_TIMEOUT_S", 0.02)

    async def handler(name, attempt):
        if name == "Slow":
            await asyncio.sleep(1)
        return _offers("tolarie", name)

    adapter = _Scripted("tolarie", handler)
    result = await DecklistOptimizer(Aggregator([adapter])).optimize(_deck("Slow", "Beta", "Gamma"))
    assert adapter.attempts["Slow"] == 1
    status = _status(result, "tolarie")
    assert status.status == "error"
    assert status.failed_cards == 1


async def test_second_failure_counts_once():
    async def handler(name, attempt):
        if name == "Alpha":
            raise httpx.ConnectTimeout("t")
        return _offers("tolarie", name)

    adapter = _Scripted("tolarie", handler)
    result = await DecklistOptimizer(Aggregator([adapter])).optimize(_deck("Alpha", "Beta", "Gamma"))
    assert adapter.attempts["Alpha"] == 2
    status = _status(result, "tolarie")
    assert status.status == "error"
    assert status.failed_cards == 1


async def test_retried_offers_are_filtered_like_the_main_pass():
    async def handler(name, attempt):
        if name == "Alpha" and attempt == 1:
            raise httpx.ConnectTimeout("t")
        if name == "Alpha":
            # a different card among the results: dropped by name identity
            return _offers("tolarie", "Alpha") + _offers("tolarie", "Alphabet Soup")
        return _offers("tolarie", name)

    adapter = _Scripted("tolarie", handler)

    async def resolve(names):
        from cz_mtg_compare.optimizer import ResolvedName

        return {n.lower(): ResolvedName(search_name=n, targets=[n]) for n in names}

    result = await DecklistOptimizer(Aggregator([adapter])).optimize(
        _deck("Alpha", "Beta"), resolve_names=resolve
    )
    alpha = next(p for p in result.picks if p.name == "Alpha")
    assert alpha.chosen.card_name == "Alpha"
    assert [o.card_name for o in alpha.alternatives] == ["Alpha"]


async def test_progress_is_reported_once_per_name_despite_retry():
    async def handler(name, attempt):
        if name == "Alpha" and attempt == 1:
            raise httpx.ConnectTimeout("t")
        return _offers("tolarie", name)

    events: list[tuple[int, int, str]] = []

    def on_progress(done, total, name, count):
        events.append((done, total, name))

    adapter = _Scripted("tolarie", handler)
    await DecklistOptimizer(Aggregator([adapter])).optimize(
        _deck("Alpha", "Beta", "Gamma"), on_progress=on_progress
    )
    assert adapter.attempts["Alpha"] == 2
    assert sorted(name for _, _, name in events) == ["Alpha", "Beta", "Gamma"]
    assert events[-1][0] == events[-1][1] == 3
    assert [d for d, _, _ in events] == [1, 2, 3]


async def test_cancellation_during_retry_cancels_retry_tasks():
    retry_started = asyncio.Event()
    cancelled: list[str] = []

    async def handler(name, attempt):
        if name == "Alpha" and attempt == 1:
            raise httpx.ConnectTimeout("t")
        if name == "Alpha":
            retry_started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(name)
                raise
        return _offers("tolarie", name)

    adapter = _Scripted("tolarie", handler)
    task = asyncio.create_task(
        DecklistOptimizer(Aggregator([adapter])).optimize(_deck("Alpha", "Beta"))
    )
    await asyncio.wait_for(retry_started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled == ["Alpha"]


async def test_slow_shop_is_not_retried(monkeypatch, caplog):
    import logging

    monkeypatch.setattr(aggregator_mod, "PER_SHOP_TIMEOUT_S", 0.02)

    async def handler(name, attempt):
        if name == "Alpha":
            raise RuntimeError("layout changed")
        if name.startswith("Slow"):
            await asyncio.sleep(1)
        return _offers("tolarie", name)

    adapter = _Scripted("tolarie", handler)
    with caplog.at_level(logging.INFO, logger="cz_mtg_compare.optimizer"):
        result = await DecklistOptimizer(Aggregator([adapter])).optimize(
            _deck("Alpha", "Slow1", "Slow2", "Beta")
        )
    # the shop is skipped for the rest of the run: no retry, Alpha keeps its code
    assert adapter.attempts["Alpha"] == 1
    assert not [r for r in caplog.records if "retrying" in r.getMessage()]
    assert _status(result, "tolarie").failed_cards == 3
