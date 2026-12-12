"""Regression guard: every shop is queried with the project's honest
User-Agent, never a browser-like one (owner decision 2026-12-11)."""

from __future__ import annotations

import contextlib
from pathlib import Path

import httpx
import pytest
import respx

import cz_mtg_compare.adapters as adapters_pkg
from cz_mtg_compare.adapters.bazaargames import BazaarGamesAdapter
from cz_mtg_compare.adapters.magicmadhouse import MagicMadhouseAdapter
from cz_mtg_compare.adapters.traderonline import TraderOnlineAdapter
from cz_mtg_compare.http_client import USER_AGENT
from cz_mtg_compare.models import SearchQuery

_EXCLUDED: set[str] = set()


def test_user_agent_is_honest():
    assert USER_AGENT.startswith("CardTutor/")
    assert "Mozilla/" not in USER_AGENT


def test_no_adapter_module_contains_a_browser_user_agent():
    adapters_dir = Path(adapters_pkg.__file__).parent
    offenders = [
        path.name
        for path in sorted(adapters_dir.glob("*.py"))
        if path.name not in _EXCLUDED and "Mozilla/" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "adapter",
    [
        TraderOnlineAdapter(eur_to_czk=24.5),
        MagicMadhouseAdapter(gbp_to_czk=30.0),
        BazaarGamesAdapter(
            shop_id="bazaarofmagic",
            base_url="https://www.bazaarofmagic.eu",
            eur_to_czk=24.5,
            enrich_detail=False,
        ),
    ],
    ids=lambda a: a.shop_id,
)
async def test_search_request_carries_the_honest_user_agent(adapter):
    seen: list[str] = []

    def capture(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["user-agent"])
        return httpx.Response(200, text="<html></html>")

    async with respx.mock(assert_all_called=False) as mock:
        mock.route().mock(side_effect=capture)
        with contextlib.suppress(Exception):  # empty page may not parse; only the header matters
            await adapter.search(SearchQuery(name="Sol Ring", in_stock_only=False))

    assert seen
    assert set(seen) == {USER_AGENT}
