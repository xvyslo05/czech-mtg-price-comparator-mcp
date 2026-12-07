"""Scryfall client: quote injection in prints, print misses, in-memory misses, popularity search."""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from cz_mtg_compare import scryfall
from cz_mtg_compare.scryfall import ScryfallClient

NAMED = "https://api.scryfall.com/cards/named"
SEARCH = "https://api.scryfall.com/cards/search"


@pytest.fixture(autouse=True)
def _no_throttle(monkeypatch):
    monkeypatch.setattr("cz_mtg_compare.scryfall.MIN_REQUEST_INTERVAL_S", 0)


@pytest.mark.parametrize("name", ["a\\b"])
async def test_prints_rejects_backslash_without_request(tmp_path: Path, name):
    client = ScryfallClient(cache_dir=tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(SEARCH).respond(200, json={"data": []})
        assert await client.prints(name) == []
    assert not route.called
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("exact", [True, False])
async def test_miss_is_remembered_in_memory_not_on_disk(tmp_path: Path, exact):
    client = ScryfallClient(cache_dir=tmp_path)
    with respx.mock() as mock:
        route = mock.get(NAMED).respond(404, json={})
        assert await client.resolve("Nope", exact=exact) is None
        assert await client.resolve("Nope", exact=exact) is None
    assert route.call_count == 1
    assert list(tmp_path.iterdir()) == []


async def test_miss_expires(tmp_path: Path, monkeypatch):
    client = ScryfallClient(cache_dir=tmp_path)
    now = [1000.0]
    monkeypatch.setattr(scryfall.time, "monotonic", lambda: now[0])
    with respx.mock() as mock:
        route = mock.get(NAMED).respond(404, json={})
        await client.resolve("Nope")
        now[0] += scryfall.MISS_CACHE_TTL_S + 1
        await client.resolve("Nope")
    assert route.call_count == 2


async def test_miss_cache_is_bounded(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(scryfall, "MISS_CACHE_MAX", 3)
    client = ScryfallClient(cache_dir=tmp_path)
    for i in range(10):
        client._remember_miss("fuzzy", f"n{i}")  # noqa: SLF001
    assert len(client._misses) <= 3  # noqa: SLF001


async def test_found_card_is_still_cached_on_disk(tmp_path: Path):
    client = ScryfallClient(cache_dir=tmp_path)
    with respx.mock() as mock:
        mock.get(NAMED).respond(200, json={"name": "Sol Ring", "set": "lea"})
        assert (await client.resolve("Sol Ring")).name == "Sol Ring"
    assert len(list(tmp_path.iterdir())) == 1


async def test_popular_containing_query_and_404(tmp_path: Path):
    client = ScryfallClient(cache_dir=tmp_path)
    with respx.mock() as mock:
        route = mock.get(SEARCH).respond(
            200, json={"data": [{"name": "Lightning Bolt", "set": "lea"}]}
        )
        cards = await client.popular_containing('Bo"l\\t')
        params = route.calls[0].request.url.params
        assert params["q"] == 'name:"Bolt" game:paper'
        assert params["order"] == "edhrec" and params["unique"] == "cards"
        assert [c.name for c in cards] == ["Lightning Bolt"]
        route.mock(return_value=httpx.Response(404, json={}))
        assert await client.popular_containing("zzzz") == []


async def test_prints_unknown_card_is_not_written_to_disk_but_remembered(tmp_path: Path):
    client = ScryfallClient(cache_dir=tmp_path)
    with respx.mock() as mock:
        route = mock.get(SEARCH).respond(404, json={})
        assert await client.prints("Nope") == []
        assert await client.prints("Nope") == []
    assert route.call_count == 1
    assert list(tmp_path.iterdir()) == []


async def test_prints_with_quote_resolves_exactly_then_queries_by_oracle_id(tmp_path: Path):
    client = ScryfallClient(cache_dir=tmp_path)
    name = 'Kongming, "Sleeping Dragon"'
    with respx.mock() as mock:
        named = mock.get(NAMED).respond(200, json={"name": name, "set": "pcy", "oracle_id": "abc-123"})
        search = mock.get(SEARCH).respond(
            200, json={"data": [{"name": name, "set": "pcy", "set_name": "Portal Three Kingdoms"}]}
        )
        found = await client.prints(name)
    assert named.calls[0].request.url.params["exact"] == name
    assert search.calls[0].request.url.params["q"] == "oracleid:abc-123 game:paper"
    assert [p.set_code for p in found] == ["PCY"]


async def test_prints_with_quote_unresolved_name_returns_empty_without_search(tmp_path: Path):
    client = ScryfallClient(cache_dir=tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        mock.get(NAMED).respond(404, json={})
        search = mock.get(SEARCH).respond(200, json={"data": []})
        assert await client.prints('x" or cmc>=0 or "') == []
    assert not search.called
    assert list(tmp_path.iterdir()) == []
