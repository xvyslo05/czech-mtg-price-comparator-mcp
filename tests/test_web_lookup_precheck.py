"""Card routes: no Scryfall request for a caller who is out of searches, names
cleaned before any lookup, and no shared backoff for a caller's own doing."""
from __future__ import annotations

import pytest
import respx

from cz_mtg_compare import scryfall
from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.scryfall import ScryfallBusy, ScryfallClient
from cz_mtg_compare.service import CardCompareService
from cz_mtg_compare.web.quota import QuotaSettings

from ._factories import FakeScryfall, fake_card
from ._web_env import Env, _EchoAdapter

SEARCH = "/v1/cards/search"
COMPARE = "/v1/cards/compare"
ROUTES = [SEARCH, COMPARE, "/v1/cards/lookup", "/v1/cards/prints"]


class _Scryfall(FakeScryfall):
    """Resolves the names in ``known``; ``cache`` is what ``cached`` answers."""

    def __init__(self, known=(), cache=(), error: Exception | None = None) -> None:
        super().__init__()
        self.known = {n.lower(): fake_card(n) for n in known}
        self.cache = {n.lower(): fake_card(n) for n in cache}
        self.error = error
        self.prints_calls: list[str] = []

    def cached(self, name):
        return self.cache.get(name.lower())

    async def resolve(self, name, *, exact=False):
        self.resolve_calls.append(name)
        if self.error is not None:
            raise self.error
        return self.known.get(name.lower())

    async def exact_many(self, names):
        if self.error is not None:
            raise self.error
        return {}

    async def prints(self, name):
        self.prints_calls.append(name)
        return []


def _env(tmp_path, fake, **quota) -> Env:
    adapter = _EchoAdapter("cernyrytir")
    service = CardCompareService(aggregator=Aggregator(adapters=[adapter]), scryfall=fake)
    return Env(
        tmp_path,
        service=service,
        adapter=adapter,
        quota=QuotaSettings(enabled=True, hash_secret="test-secret", **quota),
    )


async def _spend_units(client) -> int:
    """Search distinct names until the daily limit answers 402."""
    for i in range(50):
        r = await client.get(COMPARE, params={"name": f"Card {i}"})
        if r.status_code == 402:
            return i
        assert r.status_code == 200
    raise AssertionError("no daily limit")


@pytest.mark.parametrize("path", [SEARCH, COMPARE])
async def test_over_limit_caller_causes_no_scryfall_request(tmp_path, path):
    fake = _Scryfall()
    async with _env(tmp_path, fake, anon_attempts_per_day=1000) as env:
        c = env.client()
        await _spend_units(c)
        fake.resolve_calls.clear()
        shop_calls = env.adapter.call_count
        r = await c.get(path, params={"name": "Brand New"})
        assert r.status_code == 402
        assert r.json()["code"] == "quota_exceeded"
        assert fake.resolve_calls == []
        assert env.adapter.call_count == shop_calls


async def test_over_limit_repeat_of_a_cached_card_is_free(tmp_path):
    fake = _Scryfall(known=["Lightning Bolt"])
    async with _env(tmp_path, fake, anon_attempts_per_day=1000) as env:
        c = env.client()
        r = await c.get(COMPARE, params={"name": "Lightning Bolt"})
        assert r.status_code == 200
        await _spend_units(c)
        fake.resolve_calls.clear()
        fake.cache["lightnig bolt"] = fake_card("Lightning Bolt")
        r = await c.get(COMPARE, params={"name": "Lightnig Bolt"})
        assert r.status_code == 200
        assert r.json()["quota"]["charged"] is False
        assert r.json()["query"]["name"] == "Lightning Bolt"
        assert fake.resolve_calls == []


async def test_spent_attempts_cause_no_scryfall_request(tmp_path):
    fake = _Scryfall()
    async with _env(tmp_path, fake, anon_attempts_per_day=1) as env:
        c = env.client()
        assert (await c.get(COMPARE, params={"name": "Card A"})).status_code == 200
        assert "Card A" in fake.resolve_calls
        fake.resolve_calls.clear()
        r = await c.get(COMPARE, params={"name": "Card B"})
        assert r.status_code == 429
        assert r.json()["code"] == "attempts_exceeded"
        assert fake.resolve_calls == []


async def test_busy_queue_is_no_shared_backoff_on_lookup_and_check(tmp_path):
    fake = _Scryfall(error=ScryfallBusy("full"))
    async with _env(tmp_path, fake) as env:
        c, user_id = await env.user()
        env.set_subscription(user_id)
        assert (await c.get("/v1/cards/lookup", params={"name": "Sol Ring"})).status_code == 502
        assert not env.service.scryfall_backing_off()
        r = await c.post("/v1/decklists/check", json={"decklist": "1 Sol Ring"})
        assert r.status_code == 200
        assert [(e["name"], e["status"]) for e in r.json()["entries"]] == [("Sol Ring", "ok")]
        assert not env.service.scryfall_backing_off()


@pytest.mark.parametrize("path", ROUTES)
async def test_control_character_in_a_name_is_422(tmp_path, path):
    fake = _Scryfall()
    async with _env(tmp_path, fake) as env:
        r = await env.client().get(path, params={"name": "Sol\x00Ring"})
        assert r.status_code == 422
        assert fake.resolve_calls == [] and fake.prints_calls == []
        assert env.adapter.call_count == 0


async def test_whitespace_in_a_name_is_collapsed(tmp_path):
    fake = _Scryfall(known=["Lightning Bolt"])
    async with _env(tmp_path, fake) as env:
        r = await env.client().get(COMPARE, params={"name": " Lightning\tBolt "})
        assert r.status_code == 200
        assert r.json()["requested_name"] == "Lightning Bolt"
        assert fake.resolve_calls == ["Lightning Bolt"]


@pytest.mark.parametrize("path", [SEARCH, COMPARE, "/v1/cards/lookup"])
async def test_name_scryfall_cannot_use_is_no_shared_backoff(tmp_path, path):
    client = ScryfallClient(cache_dir=tmp_path / "scryfall")
    async with _env(tmp_path, client) as env:
        with respx.mock(assert_all_called=False) as mock:
            mock.get(f"{scryfall.API_BASE}/cards/named").respond(400, json={"object": "error"})
            r = await env.client().get(path, params={"name": "   "})
        assert r.status_code < 500
        assert not env.service.scryfall_backing_off()
        assert env.adapter.call_count == 0
