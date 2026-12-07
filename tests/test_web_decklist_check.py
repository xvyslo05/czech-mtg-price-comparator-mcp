"""POST /v1/decklists/check: name verification via Scryfall, never charged."""
from __future__ import annotations

import json

import httpx
import respx

from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.db.models import SearchUsage
from cz_mtg_compare.scryfall import ScryfallClient
from cz_mtg_compare.service import CardCompareService
from cz_mtg_compare.web.quota import QuotaSettings

from ._factories import StubAdapter
from ._web_env import Env

U = SearchUsage.__table__
CHECK = "/v1/decklists/check"
COLLECTION = "https://api.scryfall.com/cards/collection"
NAMED = "https://api.scryfall.com/cards/named"


def settings(**kw) -> QuotaSettings:
    return QuotaSettings(enabled=True, hash_secret="test-secret", **kw)


def env_for(tmp_path, **kw) -> Env:
    service = CardCompareService(
        aggregator=Aggregator(adapters=[StubAdapter("cernyrytir", offers=[])]),
        scryfall=ScryfallClient(cache_dir=tmp_path / "scryfall"),
    )
    return Env(tmp_path, service=service, **kw)


def card(name: str) -> dict:
    return {"object": "card", "name": name, "set": "lea"}


def collection(found: list[str], missing: list[str] | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "data": [card(n) for n in found],
            "not_found": [{"name": n} for n in missing or []],
        },
    )


async def test_ok_suggestion_unknown_and_case_insensitive_merge(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock(assert_all_called=True) as mock:
            mock.post(COLLECTION).mock(return_value=collection(["Sol Ring"], ["soulring", "Zzzz"]))
            mock.get(NAMED, params={"exact": "soulring"}).respond(404, json={})
            mock.get(NAMED, params={"fuzzy": "soulring"}).respond(200, json=card("Sol Ring"))
            mock.get(NAMED, params={"exact": "Zzzz"}).respond(404, json={})
            mock.get(NAMED, params={"fuzzy": "Zzzz"}).respond(404, json={})
            r = await free.post(CHECK, json={"decklist": "1 sol ring\n5 soulring\n2 Zzzz\n3 Sol Ring"})
        assert r.status_code == 200
        assert r.json() == {
            "entries": [
                {"name": "sol ring", "count": 4, "status": "ok", "card": "Sol Ring"},
                {"name": "soulring", "count": 5, "status": "suggestion", "card": "Sol Ring"},
                {"name": "Zzzz", "count": 2, "status": "unknown", "card": None},
            ],
            "unparsed": [],
        }


async def test_more_than_75_names_make_two_collection_calls(tmp_path):
    names = [f"Card {i}" for i in range(80)]
    async with env_for(tmp_path, quota=settings()) as env:
        user, _ = await env.user()
        with respx.mock() as mock:
            route = mock.post(COLLECTION).mock(
                side_effect=lambda request: collection(
                    [i["name"] for i in json.loads(request.content)["identifiers"]]
                )
            )
            r = await user.post(CHECK, json={"decklist": "\n".join(f"1 {n}" for n in names)})
        assert r.status_code == 200
        assert route.call_count == 2
        sizes = [len(json.loads(c.request.content)["identifiers"]) for c in route.calls]
        assert sizes == [75, 5]
        assert [e["status"] for e in r.json()["entries"]] == ["ok"] * 80


async def test_name_missed_by_collection_found_by_exact_resolve(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock(assert_all_called=True) as mock:
            mock.post(COLLECTION).mock(return_value=collection([], ["Delver of Secrets"]))
            mock.get(NAMED, params={"exact": "Delver of Secrets"}).respond(
                200, json=card("Delver of Secrets // Insectile Aberration")
            )
            r = await free.post(CHECK, json={"decklist": "1 Delver of Secrets"})
        assert r.json()["entries"] == [
            {
                "name": "Delver of Secrets",
                "count": 1,
                "status": "ok",
                "card": "Delver of Secrets // Insectile Aberration",
            }
        ]


async def test_batch_hits_are_cached_for_exact_and_later_checks(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock() as mock:
            route = mock.post(COLLECTION).mock(return_value=collection(["Sol Ring"]))
            await free.post(CHECK, json={"decklist": "1 Sol Ring"})
            assert route.call_count == 1
            again = await free.post(CHECK, json={"decklist": "1 sol ring"})
            assert route.call_count == 1  # served from the exact cache
            assert (await env.service.scryfall.resolve("Sol Ring", exact=True)).name == "Sol Ring"
        assert again.json()["entries"][0]["status"] == "ok"


async def test_scryfall_outage_is_502_without_leaking_detail(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(side_effect=httpx.ConnectError("secret host down"))
            r = await free.post(CHECK, json={"decklist": "1 Sol Ring"})
        assert r.status_code == 502
        assert r.json() == {"detail": "Name check unavailable"}
        with respx.mock() as mock:
            mock.post(COLLECTION).respond(500)
            assert (await free.post(CHECK, json={"decklist": "1 Sol Ring"})).status_code == 502


async def test_access_matches_bulk_search(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        anon = env.client("198.51.100.9")
        r = await anon.post(CHECK, json={"decklist": "1 Island"})
        assert r.status_code == 401 and r.json() == {"detail": "authentication required"}
        assert (await anon.post(CHECK, json={"decklist": "2000 Island"})).status_code == 400
        assert (await anon.post(CHECK, json={})).status_code == 422

        unverified, _ = await env.user("u@example.com", verified=False, ip="198.51.100.10")
        r = await unverified.post(CHECK, json={"decklist": "1 Island"})
        assert r.status_code == 402 and r.json()["code"] == "plan_required"


async def test_csrf_is_required(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        del free.headers["X-CSRF-Token"]
        assert (await free.post(CHECK, json={"decklist": "1 Island"})).status_code == 403


async def test_parse_error_is_400(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        assert (await free.post(CHECK, json={"decklist": "2000 Island"})).status_code == 400


async def test_check_never_charges_quota(tmp_path):
    async with env_for(tmp_path, quota=settings(free_per_day=1)) as env:
        free, _ = await env.user()
        before = (await free.get("/v1/quota")).json()
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(return_value=collection(["Sol Ring"]))
            assert (await free.post(CHECK, json={"decklist": "1 Sol Ring"})).status_code == 200
        assert env.rows(U) == []
        assert (await free.get("/v1/quota")).json() == before


async def test_unparsed_lines_are_reported(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(return_value=collection(["Sol Ring"]))
            r = await free.post(CHECK, json={"decklist": "1 Sol Ring\n0 Island\n(not a card)"})
        body = r.json()
        assert len(body["entries"]) == 1
        assert len(body["unparsed"]) == 2
        assert "0 Island" in body["unparsed"][0] and "(not a card)" in body["unparsed"][1]


async def test_quota_disabled_still_requires_verified_login(tmp_path):
    async with env_for(tmp_path, quota=QuotaSettings(enabled=False)) as env:
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(return_value=collection(["Sol Ring"]))
            anon = await env.client().post(CHECK, json={"decklist": "1 Sol Ring"})
            assert anon.status_code == 401
            unverified, _ = await env.user("u@example.com", verified=False)
            denied = await unverified.post(CHECK, json={"decklist": "1 Sol Ring"})
            assert denied.status_code == 402 and denied.json()["code"] == "plan_required"
            verified, _ = await env.user("v@example.com", ip="198.51.100.7")
            ok = await verified.post(CHECK, json={"decklist": "1 Sol Ring"})
            assert ok.status_code == 200


async def test_exhausted_budget_denies_only_what_the_search_would(tmp_path):
    async with env_for(tmp_path, quota=settings(free_per_day=1)) as env:
        free, _ = await env.user()
        # The bulk search resolves names through Scryfall too (and caches Sol Ring).
        with respx.mock(assert_all_called=False) as mock:
            mock.post(COLLECTION).mock(return_value=collection(["Sol Ring"]))
            assert (await free.post("/v1/decklists/optimize", json={"decklist": "1 Sol Ring"})).status_code == 200
        with respx.mock(assert_all_called=False) as mock:
            mock.post(COLLECTION).mock(return_value=collection(["Sol Ring"]))
            same = await free.post(CHECK, json={"decklist": "1 sol ring"})
            assert same.status_code == 200
            assert (await free.post(CHECK, json={"decklist": "2 Sol Ring"})).status_code == 402
        other = await free.post("/v1/decklists/optimize", json={"decklist": "2 Sol Ring"})
        denied = await free.post(CHECK, json={"decklist": "2 Sol Ring"})
        assert denied.status_code == other.status_code == 402
        assert denied.json()["code"] == other.json()["code"] == "quota_exceeded"
        assert len(env.rows(U)) == 1


async def test_fallback_budget_limits_per_name_requests(tmp_path):
    names = [f"Card {i}" for i in range(30)]
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(return_value=collection([], names))
            named = mock.get(NAMED).respond(404, json={})
            r = await free.post(CHECK, json={"decklist": "\n".join(f"1 {n}" for n in names)})
        assert r.status_code == 200
        modes = sorted(next(iter(c.request.url.params.keys())) for c in named.calls)
        assert modes == ["exact"] * 25 + ["fuzzy"] * 25
        entries = r.json()["entries"]
        assert [e["status"] for e in entries[:25]] == ["unknown"] * 25
        assert entries[25:] == [
            {"name": n, "count": 1, "status": "ok", "card": n} for n in names[25:]
        ]


async def test_overlong_name_is_unknown_and_never_sent(tmp_path):
    long_name = "x" * 121
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock() as mock:
            route = mock.post(COLLECTION).mock(return_value=collection(["Sol Ring"]))
            r = await free.post(CHECK, json={"decklist": f"1 Sol Ring\n1 {long_name}"})
        sent = json.loads(route.calls[0].request.content)["identifiers"]
        assert sent == [{"name": "Sol Ring"}]
        assert r.json()["entries"] == [
            {"name": "Sol Ring", "count": 1, "status": "ok", "card": "Sol Ring"},
            {"name": long_name, "count": 1, "status": "unknown", "card": None},
        ]


async def test_card_is_the_name_shops_list(tmp_path):
    dfc = {**card("Delver of Secrets // Insectile Aberration"), "layout": "transform"}
    split = {**card("Fire // Ice"), "layout": "split"}
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(
                return_value=httpx.Response(200, json={"data": [dfc, split], "not_found": []})
            )
            r = await free.post(CHECK, json={"decklist": "1 Delver of Secrets // Insectile Aberration\n1 Fire // Ice"})
        assert [e["card"] for e in r.json()["entries"]] == ["Delver of Secrets", "Fire // Ice"]


async def test_unrelated_fuzzy_match_is_unknown_and_partial_name_is_a_suggestion(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock(assert_all_called=True) as mock:
            mock.post(COLLECTION).mock(return_value=collection([], ["sol rng", "atraxa"]))
            mock.get(NAMED, params={"exact": "sol rng"}).respond(404, json={})
            mock.get(NAMED, params={"fuzzy": "sol rng"}).respond(200, json=card("Oathsworn Giant"))
            mock.get(NAMED, params={"exact": "atraxa"}).respond(404, json={})
            mock.get(NAMED, params={"fuzzy": "atraxa"}).respond(200, json=card("Atraxa, Praetors' Voice"))
            r = await free.post(CHECK, json={"decklist": "5 sol rng\n1 atraxa"})
        assert r.status_code == 200
        assert r.json()["entries"] == [
            {"name": "sol rng", "count": 5, "status": "unknown", "card": None},
            {"name": "atraxa", "count": 1, "status": "suggestion", "card": "Atraxa, Praetors' Voice"},
        ]
