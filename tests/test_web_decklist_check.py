"""POST /v1/decklists/check: name verification via Scryfall, never charged."""
from __future__ import annotations

import json

import httpx
import pytest
import respx

from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.db.models import SearchUsage
from cz_mtg_compare.scryfall import ScryfallClient
from cz_mtg_compare.service import CardCompareService
from cz_mtg_compare.web.quota import QuotaSettings

from ._factories import StubAdapter
from ._web_env import Env

U = SearchUsage.__table__


@pytest.fixture(autouse=True)
def _no_scryfall_throttle(monkeypatch):
    monkeypatch.setattr("cz_mtg_compare.scryfall.MIN_REQUEST_INTERVAL_S", 0)

CHECK = "/v1/decklists/check"
COLLECTION = "https://api.scryfall.com/cards/collection"
NAMED = "https://api.scryfall.com/cards/named"
AUTOCOMPLETE = "https://api.scryfall.com/cards/autocomplete"
NO_COMPLETIONS = {"data": []}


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
            mock.get(AUTOCOMPLETE).respond(200, json=NO_COMPLETIONS)
            r = await free.post(CHECK, json={"decklist": "1 sol ring\n5 soulring\n2 Zzzz\n3 Sol Ring"})
        assert r.status_code == 200
        assert r.json() == {
            "entries": [
                {"name": "sol ring", "count": 4, "status": "ok", "card": "Sol Ring", "confident": None},
                {"name": "soulring", "count": 5, "status": "suggestion", "card": "Sol Ring", "confident": True},
                {"name": "Zzzz", "count": 2, "status": "unknown", "card": None, "confident": None},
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
                "confident": None,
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


async def test_scryfall_outage_fails_open_without_leaking_detail(tmp_path):
    unverified = [{"name": "Sol Ring", "count": 1, "status": "ok", "card": "Sol Ring", "confident": None}]
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(side_effect=httpx.ConnectError("secret host down"))
            r = await free.post(CHECK, json={"decklist": "1 Sol Ring"})
        assert r.status_code == 200
        assert r.json()["entries"] == unverified
        assert "secret" not in r.text
        env.service._scryfall_down_until = 0.0  # the failure started the backoff
        with respx.mock() as mock:
            mock.post(COLLECTION).respond(500)
            r = await free.post(CHECK, json={"decklist": "1 Sol Ring"})
        assert (r.status_code, r.json()["entries"]) == (200, unverified)


async def test_access_matches_bulk_search(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        anon = env.client("198.51.100.9")
        r = await anon.post(CHECK, json={"decklist": "1 Island"})
        assert r.status_code == 401 and r.json() == {"detail": "authentication required"}
        assert (await anon.post(CHECK, json={"decklist": "2000 Island"})).status_code == 401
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
            mock.get(AUTOCOMPLETE).respond(200, json=NO_COMPLETIONS)
            r = await free.post(CHECK, json={"decklist": "\n".join(f"1 {n}" for n in names)})
        assert r.status_code == 200
        modes = sorted(next(iter(c.request.url.params.keys())) for c in named.calls)
        assert modes == ["exact"] * 25 + ["fuzzy"] * 25
        entries = r.json()["entries"]
        # Names whose suggestion lookup ran are unknown; once that budget is spent the rest stay unverified.
        assert {e["status"] for e in entries[:25]} <= {"unknown", "ok"}
        assert entries[25:] == [
            {"name": n, "count": 1, "status": "ok", "card": n, "confident": None} for n in names[25:]
        ]


async def test_overlong_name_is_unparsed_and_never_sent(tmp_path):
    long_name = "x" * 121
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock() as mock:
            route = mock.post(COLLECTION).mock(return_value=collection(["Sol Ring"]))
            r = await free.post(CHECK, json={"decklist": f"1 Sol Ring\n1 {long_name}"})
        sent = json.loads(route.calls[0].request.content)["identifiers"]
        assert sent == [{"name": "Sol Ring"}]
        assert r.json()["entries"] == [
            {"name": "Sol Ring", "count": 1, "status": "ok", "card": "Sol Ring", "confident": None},
        ]
        assert r.json()["unparsed"] == ["line 2: name too long"]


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
            mock.get(AUTOCOMPLETE).respond(200, json=NO_COMPLETIONS)
            mock.get(NAMED, params={"exact": "atraxa"}).respond(404, json={})
            mock.get(NAMED, params={"fuzzy": "atraxa"}).respond(200, json=card("Atraxa, Praetors' Voice"))
            r = await free.post(CHECK, json={"decklist": "5 sol rng\n1 atraxa"})
        assert r.status_code == 200
        assert r.json()["entries"] == [
            {"name": "sol rng", "count": 5, "status": "unknown", "card": None, "confident": None},
            {"name": "atraxa", "count": 1, "status": "suggestion", "card": "Atraxa, Praetors' Voice", "confident": True},
        ]


def token(name: str) -> dict:
    return {**card(name), "layout": "token"}


def completions(*names: str) -> dict:
    return {"data": list(names)}


async def test_token_hits_are_never_ok_and_legend_shorthand_is_suggested(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock(assert_all_called=True) as mock:
            mock.post(COLLECTION).mock(
                return_value=httpx.Response(
                    200, json={"data": [token("Ragavan"), token("Jace")], "not_found": []}
                )
            )
            mock.get(AUTOCOMPLETE, params={"q": "Ragavan"}).respond(
                200, json=completions("Ragavan Token", "Ragavan, Nimble Pilferer")
            )
            mock.get(AUTOCOMPLETE, params={"q": "Jace"}).respond(
                200, json=completions("Jace's Ingenuity", "Jace, the Mind Sculptor")
            )
            mock.get(NAMED, params={"exact": "Ragavan, Nimble Pilferer"}).respond(
                200, json=card("Ragavan, Nimble Pilferer")
            )
            mock.get(NAMED, params={"exact": "Jace, the Mind Sculptor"}).respond(
                200, json=card("Jace, the Mind Sculptor")
            )
            r = await free.post(CHECK, json={"decklist": "4 Ragavan\n1 Jace"})
        assert r.json()["entries"] == [
            {"name": "Ragavan", "count": 4, "status": "suggestion", "card": "Ragavan, Nimble Pilferer", "confident": True},
            {"name": "Jace", "count": 1, "status": "suggestion", "card": "Jace, the Mind Sculptor", "confident": True},
        ]


async def test_fuzzy_token_is_not_suggested_and_token_completions_are_skipped(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock(assert_all_called=True) as mock:
            mock.post(COLLECTION).mock(return_value=collection([], ["swords"]))
            mock.get(NAMED, params={"exact": "swords"}).respond(404, json={})
            mock.get(NAMED, params={"fuzzy": "swords"}).respond(200, json=token("Sword"))
            mock.get(AUTOCOMPLETE, params={"q": "swords"}).respond(200, json=completions("Swords Token"))
            mock.get(NAMED, params={"exact": "Swords Token"}).respond(200, json=token("Sword"))
            r = await free.post(CHECK, json={"decklist": "1 swords"})
        assert r.json()["entries"] == [{"name": "swords", "count": 1, "status": "unknown", "card": None, "confident": None}]


async def test_transposed_typos_are_completed_through_autocomplete(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        typed = ["Thoughtsieze", "Sol Rnig", "Xyzzy"]
        with respx.mock(assert_all_called=True) as mock:
            mock.post(COLLECTION).mock(return_value=collection([], typed))
            for n in typed:
                mock.get(NAMED, params={"exact": n}).respond(404, json={})
                mock.get(NAMED, params={"fuzzy": n}).respond(404, json={})
                mock.get(AUTOCOMPLETE, params={"q": n}).respond(200, json=completions())
            mock.get(AUTOCOMPLETE, params={"q": "Though"}).respond(
                200, json=completions("Thought Scour", "Thoughtseize")
            )
            mock.get(AUTOCOMPLETE, params={"q": "Sol "}).respond(
                200, json=completions("Sol Talisman", "Sol Ring")
            )
            mock.get(AUTOCOMPLETE, params={"q": "Xyzz"}).respond(200, json=completions())
            mock.get(NAMED, params={"exact": "Thoughtseize"}).respond(200, json=card("Thoughtseize"))
            mock.get(NAMED, params={"exact": "Sol Ring"}).respond(200, json=card("Sol Ring"))
            r = await free.post(CHECK, json={"decklist": "\n".join(f"1 {n}" for n in typed)})
        assert [(e["status"], e["card"]) for e in r.json()["entries"]] == [
            ("suggestion", "Thoughtseize"),
            ("suggestion", "Sol Ring"),
            ("unknown", None),
        ]


async def test_suggestion_lookups_are_capped_per_check(tmp_path):
    names = [f"Qqq{i}" for i in range(30)]
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(return_value=collection([], names))
            mock.get(NAMED).respond(404, json={})
            auto = mock.get(AUTOCOMPLETE).respond(200, json=completions())
            r = await free.post(CHECK, json={"decklist": "\n".join(f"1 {n}" for n in names)})
        assert r.status_code == 200
        assert auto.call_count == 20
        assert {e["status"] for e in r.json()["entries"]} == {"unknown", "ok"}


async def test_scryfall_error_leaves_names_unverified_not_unknown(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(return_value=collection([], ["Ragavan", "Jace"]))
            mock.get(NAMED).respond(404, json={})
            auto = mock.get(AUTOCOMPLETE).respond(429, json={})
            r = await free.post(CHECK, json={"decklist": "4 Ragavan\n1 Jace"})
        assert r.status_code == 200
        assert [e["status"] for e in r.json()["entries"]] == ["ok", "ok"]
        assert auto.call_count == 1  # the failure stops further suggestion lookups
        assert env.service._scryfall_down_until > 0


async def test_ambiguous_legend_shorthand_is_not_suggested(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(return_value=collection([], ["Jace"]))
            mock.get(NAMED).respond(404, json={})
            mock.get(AUTOCOMPLETE).respond(
                200, json=completions("Jace, Cunning Castaway", "Jace, the Mind Sculptor", "Jace's Ingenuity")
            )
            r = await free.post(CHECK, json={"decklist": "1 Jace"})
        assert r.json()["entries"] == [{"name": "Jace", "count": 1, "status": "unknown", "card": None, "confident": None}]


SEARCH = "https://api.scryfall.com/cards/search"


async def test_shorthand_gets_popular_card_and_is_not_confident(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock(assert_all_called=True) as mock:
            mock.post(COLLECTION).mock(return_value=collection([], ["Bolt"]))
            mock.get(NAMED, params={"exact": "Bolt"}).respond(404, json={})
            mock.get(NAMED, params={"fuzzy": "Bolt"}).respond(200, json=card("Bolt Bend"))
            search = mock.get(SEARCH).respond(
                200,
                json={
                    "data": [
                        {**card("Bolt Token"), "layout": "token"},
                        card("Lightning Bolt"),
                        card("Bolt Bend"),
                    ]
                },
            )
            r = await free.post(CHECK, json={"decklist": "4 Bolt"})
        assert r.json()["entries"] == [
            {"name": "Bolt", "count": 4, "status": "suggestion", "card": "Lightning Bolt", "confident": False}
        ]
        assert search.calls[0].request.url.params["q"] == 'name:"Bolt" game:paper'


async def test_popularity_failure_keeps_previous_suggestion(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(return_value=collection([], ["Bolt"]))
            mock.get(NAMED, params={"exact": "Bolt"}).respond(404, json={})
            mock.get(NAMED, params={"fuzzy": "Bolt"}).respond(200, json=card("Bolt Bend"))
            mock.get(SEARCH).respond(500)
            r = await free.post(CHECK, json={"decklist": "4 Bolt"})
        entry = r.json()["entries"][0]
        assert (entry["card"], entry["confident"]) == ("Bolt Bend", False)


async def test_typo_is_confident_and_non_substring_skips_popularity(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock() as mock:  # any search call would be unmocked -> error
            mock.post(COLLECTION).mock(return_value=collection([], ["Thoughtsieze", "soulring2"]))
            mock.get(NAMED, params={"exact": "Thoughtsieze"}).respond(404, json={})
            mock.get(NAMED, params={"fuzzy": "Thoughtsieze"}).respond(200, json=card("Thoughtseize"))
            mock.get(NAMED, params={"exact": "soulring2"}).respond(404, json={})
            mock.get(NAMED, params={"fuzzy": "soulring2"}).respond(200, json=card("Ensoul Ring"))
            r = await free.post(CHECK, json={"decklist": "1 Thoughtsieze\n1 soulring2"})
        got = [(e["card"], e["confident"]) for e in r.json()["entries"]]
        assert got == [("Thoughtseize", True), ("Ensoul Ring", False)]


async def test_anonymous_denied_before_parsing(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("parser must not run")

    monkeypatch.setattr("cz_mtg_compare.web.app.parse_decklist", boom)
    monkeypatch.setattr("cz_mtg_compare.web.app.unique_decklist_entries", boom)
    async with env_for(tmp_path, quota=settings()) as env:
        anon = env.client("198.51.100.9")
        for path in (CHECK, "/v1/decklists/optimize", "/v1/decklists/optimize/stream"):
            r = await anon.post(path, json={"decklist": "1 Island"})
            assert r.status_code == 401 and r.json() == {"detail": "authentication required"}
        unverified, _ = await env.user("u@example.com", verified=False, ip="198.51.100.10")
        for path in (CHECK, "/v1/decklists/optimize", "/v1/decklists/optimize/stream"):
            r = await unverified.post(path, json={"decklist": "1 Island"})
            assert r.status_code == 402 and r.json()["code"] == "plan_required"


async def test_decklist_error_text_is_shown_other_value_errors_are_generic(tmp_path):
    async with env_for(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        r = await free.post(CHECK, json={"decklist": "2000 Island"})
        assert r.status_code == 400 and "2000 cards" in r.json()["detail"]
