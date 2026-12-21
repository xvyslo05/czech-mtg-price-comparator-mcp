"""Daily search quota: what is charged, who shares a bucket, failure modes."""
from __future__ import annotations

import pytest
import sqlalchemy

from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.db.models import SearchUsage
from cz_mtg_compare.models import SearchResult
from cz_mtg_compare.service import CardCompareService
from cz_mtg_compare.web.quota import QuotaSettings, canonical_ip, card_key

from ._factories import StubAdapter, make_offer
from ._web_env import Clock, Env, _EchoAdapter, utc

U = SearchUsage.__table__
COMPARE = "/v1/cards/compare"


def settings(**kw) -> QuotaSettings:
    return QuotaSettings(enabled=True, hash_secret="test-secret", **kw)


async def test_repeat_with_changed_parameters_is_free(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        c = env.client()
        first = (await c.get(COMPARE, params={"name": "Lightning Bolt"})).json()
        assert first["quota"]["charged"] is True and first["quota"]["used"] == 1
        for params in (
            {"edition": "Alpha"},
            {"in_stock_only": "false"},
            {"shops": "cernyrytir"},
            {"include_non_playable": "true"},
            {},
        ):
            r = await c.get(COMPARE, params={"name": "lightning  bolt", **params})
            assert r.status_code == 200
            assert r.json()["quota"]["charged"] is False
            assert r.json()["quota"]["used"] == 1
        assert len(env.rows(U)) == 1


async def test_front_face_and_full_name_are_one_card(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        c = env.client()
        a = (await c.get(COMPARE, params={"name": "Delver of Secrets // Insectile Aberration"})).json()
        b = (await c.get(COMPARE, params={"name": "Delver of Secrets"})).json()
        assert a["quota"]["charged"] is True
        assert b["quota"]["charged"] is False and b["quota"]["used"] == 1
    assert card_key("Fire//Ice") == card_key("Fire / Ice") == "fire"


async def test_distinct_cards_until_limit_then_402_without_upstream_call(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        c = env.client()
        for name in ("Card A", "Card B"):
            assert (await c.get(COMPARE, params={"name": name})).status_code == 200
        calls = env.adapter.call_count
        r = await c.get(COMPARE, params={"name": "Card C"})
        assert r.status_code == 402
        body = r.json()
        assert body["detail"] == "daily search limit reached"
        assert body["code"] == "quota_exceeded"
        q = body["quota"]
        assert (q["plan"], q["authenticated"], q["email_verified"]) == ("anonymous", False, None)
        assert (q["limit"], q["used"], q["remaining"]) == (2, 2, 0)
        assert q["resets_at"] == "2026-12-01T23:00:00Z"
        assert env.adapter.call_count == calls
        # An already-charged card still works at the limit.
        assert (await c.get(COMPARE, params={"name": "Card A"})).status_code == 200


@pytest.mark.parametrize("case", ["no_results", "failed", "no_shops", "invalid"])
async def test_uncharged_outcomes(tmp_path, case):
    adapters = {
        "no_results": StubAdapter("cernyrytir", offers=[]),
        "failed": StubAdapter("cernyrytir", raise_exc=TimeoutError()),
    }
    async with Env(tmp_path, quota=settings(), adapter=adapters.get(case)) as env:
        c = env.client()
        params = {"name": "Typo Card"}
        if case == "no_shops":
            params["exclude_shops"] = "cernyrytir"
        if case == "invalid":
            params = {"name": "x" * 200}
        r = await c.get(COMPARE, params=params)
        assert (r.status_code == 422) == (case == "invalid")
        if case != "invalid":
            assert r.json()["quota"]["charged"] is False
            assert r.json()["quota"]["used"] == 0
        assert env.rows(U) == []
        assert (await c.get("/v1/quota")).json()["used"] == 0


async def test_service_exception_is_not_charged(tmp_path):
    class Boom:
        async def resolve_card(self, name, *, cached_only=False):
            return None

        async def compare_card(self, *a, **k):
            raise RuntimeError("boom")

    async with Env(tmp_path, service=Boom(), quota=settings()) as env:
        c = env.client()
        r = await c.get(COMPARE, params={"name": "Card A"})
        assert (r.status_code, r.json()) == (500, {"detail": "internal error"})
        assert env.rows(U) == []


async def test_day_rollover_and_resets_at_across_dst(tmp_path):
    clock = Clock(utc(2027, 3, 27, 12, 0))  # Prague DST starts 2027-03-28 02:00
    async with Env(tmp_path, quota=settings(), clock=clock) as env:
        c = env.client()
        for name in ("Card A", "Card B"):
            await c.get(COMPARE, params={"name": name})
        assert (await c.get(COMPARE, params={"name": "Card C"})).status_code == 402
        assert (await c.get("/v1/quota")).json()["resets_at"] == "2027-03-27T23:00:00Z"
        clock.now = utc(2027, 3, 27, 23, 0, 1)  # local midnight passed
        q = (await c.get("/v1/quota")).json()
        assert (q["used"], q["remaining"]) == (0, 2)
        assert q["resets_at"] == "2027-03-28T22:00:00Z"  # next midnight is CEST (+2)
        assert (await c.get(COMPARE, params={"name": "Card C"})).status_code == 200
        # Same card on the new day is charged again.
        r = await c.get(COMPARE, params={"name": "Card C"})
        assert r.json()["quota"]["used"] == 1


async def test_anonymous_buckets_follow_ip(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        async def burn(ip):
            c = env.client(ip)
            for name in ("Card A", "Card B"):
                await c.get(COMPARE, params={"name": name})
            return (await c.get(COMPARE, params={"name": "Card C"})).status_code

        assert await burn("198.51.100.1") == 402
        assert await burn("198.51.100.2") == 402  # own bucket, own two searches
        assert len(env.rows(U)) == 4
        # Same /64 shares one bucket; a different /64 does not.
        assert (await env.client("2001:db8:1:2::1").get(COMPARE, params={"name": "Card A"})).json()["quota"]["used"] == 1
        r = await env.client("2001:db8:1:2:ffff::9").get(COMPARE, params={"name": "Card B"})
        assert r.json()["quota"]["used"] == 2
        r = await env.client("2001:db8:1:3::1").get(COMPARE, params={"name": "Card B"})
        assert r.json()["quota"]["used"] == 1
        # IPv4-mapped IPv6 is the IPv4 client.
        r = await env.client("::ffff:198.51.100.1").get("/v1/quota")
        assert r.json()["used"] == 2
        # The raw address is never stored.
        for row in env.rows(U):
            assert row.subject.startswith("ip:") and len(row.subject) == 3 + 32
            assert "198.51" not in row.subject and row.user_id is None
    assert canonical_ip("::ffff:1.2.3.4") == "1.2.3.4"
    assert canonical_ip("testclient") == "testclient"


async def test_unverified_user_is_anonymous_subject(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        anon = env.client("203.0.113.5")
        await anon.get(COMPARE, params={"name": "Card A"})
        c, _ = await env.user(verified=False)
        q = (await c.get("/v1/quota")).json()
        assert (q["plan"], q["authenticated"], q["email_verified"]) == ("anonymous", True, False)
        assert (q["limit"], q["used"]) == (2, 1)  # shares the anonymous IP bucket
        await c.get(COMPARE, params={"name": "Card B"})
        assert (await c.get(COMPARE, params={"name": "Card C"})).status_code == 402
        assert all(r.user_id is None for r in env.rows(U))


async def test_verified_free_and_paid_limits(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        c, uid = await env.user()
        q = (await c.get("/v1/quota")).json()
        assert (q["plan"], q["limit"], q["authenticated"], q["email_verified"]) == ("free", 10, True, True)
        assert q["decklists"] == {"limit": 10, "used": 0, "remaining": 10, "max_cards": 10}
        assert q["shops"] == ["cernyrytir", "rishada", "mtgspot"]
        env.set_subscription(uid, plan="premium")
        q = (await c.get("/v1/quota")).json()
        assert (q["plan"], q["limit"], q["shops"]) == ("premium", 100, None)
        assert q["decklists"] == {"limit": 100, "used": 0, "remaining": 100, "max_cards": 100}
        r = await c.get(COMPARE, params={"name": "Card A"})
        assert r.json()["quota"]["plan"] == "premium"
        assert r.json()["quota"]["shops"] is None
        row = env.rows(U)[0]
        assert row.subject == f"user:{uid}" and row.user_id == uid


async def test_env_overrides_free_limits(tmp_path):
    async with Env(tmp_path, quota=settings(anon_per_day=1, free_per_day=3)) as env:
        assert (await env.client().get("/v1/quota")).json()["limit"] == 1
        c, _ = await env.user()
        assert (await c.get("/v1/quota")).json()["limit"] == 3


async def test_legacy_search_is_gated_and_charges_only_non_empty(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        c = env.client()
        r = await c.get("/v1/cards/search", params={"name": "Card A"})
        assert r.status_code == 200 and isinstance(r.json(), list) and "quota" not in str(r.json()[0])
        await c.get("/v1/cards/search", params={"name": "Card B"})
        r = await c.get("/v1/cards/search", params={"name": "Card C"})
        assert r.status_code == 402 and r.json()["code"] == "quota_exceeded"
        # compare shares the same counter
        assert (await c.get(COMPARE, params={"name": "Card C"})).status_code == 402
    (tmp_path / "e").mkdir()
    async with Env(tmp_path / "e", quota=settings(), adapter=StubAdapter("cernyrytir", offers=[])) as env:
        assert (await env.client().get("/v1/cards/search", params={"name": "Typo"})).json() == []
        assert env.rows(U) == []


DECK = "4 Lightning Bolt\n2 Counterspell"


async def test_decklist_gating(tmp_path):
    async with Env(tmp_path, quota=settings(free_per_day=2)) as env:
        anon = env.client("198.51.100.9")
        r = await anon.post("/v1/decklists/optimize", json={"decklist": DECK})
        assert r.status_code == 401 and r.json() == {"detail": "authentication required"}
        # access is denied before the list is parsed, so an invalid list is a 401 too
        assert (await anon.post("/v1/decklists/optimize", json={"decklist": "2000 Lightning Bolt"})).status_code == 401

        unverified, _ = await env.user("u@example.com", verified=False, ip="198.51.100.10")
        r = await unverified.post("/v1/decklists/optimize", json={"decklist": DECK})
        assert r.status_code == 402 and r.json()["code"] == "plan_required"

        assert r.json()["quota"]["limit"] == 2 and r.json()["quota"]["plan"] == "anonymous"
        # no bulk plan: the legacy decklists object reports no bulk allowance
        q = (await unverified.get("/v1/quota")).json()
        assert q["decklists"] == {"limit": 0, "used": 0, "remaining": 0, "max_cards": 0}
        assert r.json()["quota"]["shops"] == ["cernyrytir"]

        free, _uid = await env.user("f@example.com", ip="198.51.100.11")
        r = await free.post("/v1/decklists/optimize", json={"decklist": DECK})
        assert r.status_code == 200 and "picks" in r.json()  # bulk search draws on the unified daily budget
        # same list, other strategy / order / quantities spelled the same: free repeat
        r = await free.post("/v1/decklists/optimize",
                            json={"decklist": "2x counterspell\n4 lightning bolt", "strategy": "fewest_shops"})
        assert r.status_code == 200
        assert (await free.post("/v1/decklists/optimize", json={"decklist": "1 Island"})).status_code == 200
        r = await free.post("/v1/decklists/optimize", json={"decklist": "1 Forest"})
        assert r.status_code == 402
        assert r.json()["code"] == "quota_exceeded"
        assert (r.json()["quota"]["limit"], r.json()["quota"]["used"]) == (2, 2)
        used = (await free.get("/v1/quota")).json()
        assert used["decklists"] == {"limit": 2, "used": 2, "remaining": 0, "max_cards": 10}
        assert used["used"] == 2  # one unified counter
        assert (await free.get(COMPARE, params={"name": "Card A"})).status_code == 402
        row = env.rows(U, kind="decklist")[0]
        assert row.label == "Seznam: 2 karty, 6 kusů" and len(row.key) == 64


async def test_integrity_error_means_free_repeat(tmp_path):
    holder = {}

    class Racing:
        async def resolve_card(self, name, *, cached_only=False):
            return None

        async def compare_card(self, name, **kw):
            # A parallel request charges the same card between check and charge.
            with holder["env"].engine.begin() as conn:
                conn.execute(sqlalchemy.insert(U).values(
                    id="race", subject=f"user:{holder['uid']}", user_id=holder["uid"],
                    day=holder["env"].clock.now.date(), kind="card", key="card a",
                    label="Card A", created_at=holder["env"].clock.now))
            return SearchResult(query={"name": name}, status="success", offers=[make_offer()],
                                shops=[], duration_ms=1)

    async with Env(tmp_path, service=Racing(), quota=settings()) as env:
        holder["env"] = env
        c, holder["uid"] = await env.user()
        r = await c.get(COMPARE, params={"name": "Card A"})
        assert r.status_code == 200
        assert r.json()["quota"]["charged"] is False and r.json()["quota"]["used"] == 1
        assert len(env.rows(U)) == 1


async def test_parallel_overshoot_is_rolled_back_and_rejected(tmp_path):
    holder = {}

    class Racing:
        async def resolve_card(self, name, *, cached_only=False):
            return None

        async def compare_card(self, name, **kw):
            with holder["env"].engine.begin() as conn:  # another card charged meanwhile
                conn.execute(sqlalchemy.insert(U).values(
                    id="other", subject=f"user:{holder['uid']}", user_id=holder["uid"],
                    day=holder["env"].clock.now.date(), kind="card", key="other card",
                    label="Other", created_at=holder["env"].clock.now))
            return SearchResult(query={"name": name}, status="success", offers=[make_offer()],
                                shops=[], duration_ms=1)

    async with Env(tmp_path, service=Racing(), quota=settings(free_per_day=1)) as env:
        holder["env"] = env
        c, holder["uid"] = await env.user()
        r = await c.get(COMPARE, params={"name": "Card A"})
        assert r.status_code == 402 and r.json()["code"] == "quota_exceeded"
        assert "offers" not in r.json()  # result discarded
        assert [row.id for row in env.rows(U)] == ["other"]  # own row removed


async def test_quota_store_failure_fails_closed(tmp_path):
    from cz_mtg_compare.web.app import create_app

    # Default in-memory DB has no tables: the quota steps hit SQLAlchemyError.
    svc = CardCompareService(aggregator=Aggregator(adapters=[StubAdapter("cernyrytir", offers=[make_offer(shop="cernyrytir")])]))
    app = create_app(svc, quota_settings=settings())
    import httpx

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("203.0.113.9", 1))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            r = await c.get(COMPARE, params={"name": "Card A"})
            assert r.status_code == 503 and r.json() == {"detail": "search temporarily unavailable"}
            assert (await c.get("/v1/quota")).status_code == 503
    # no lifespan -> no session factory -> same answer
    transport = httpx.ASGITransport(app=app, client=("203.0.113.9", 1))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.get(COMPARE, params={"name": "Card A"})
        assert r.status_code == 503


async def test_quota_disabled_changes_nothing(tmp_path):
    async with Env(tmp_path, quota=QuotaSettings(enabled=False)) as env:
        c = env.client()
        r = await c.get(COMPARE, params={"name": "Card A"})
        assert r.status_code == 200 and r.json()["quota"] is None
        assert env.rows(U) == []
        q = (await c.get("/v1/quota")).json()
        assert (q["limit"], q["used"], q["remaining"]) == (None, 0, None)
        assert q["decklists"]["limit"] is None
        # decklists still need a verified login
        assert (await c.post("/v1/decklists/optimize", json={"decklist": DECK})).status_code == 401
        free, _ = await env.user()
        assert (await free.post("/v1/decklists/optimize", json={"decklist": DECK})).status_code == 200
        cfg = (await c.get("/v1/config")).json()
        assert cfg["search"] == {"free": True, "quota_enabled": False, "max_name_length": 120}
        assert (await c.get("/v1/account/searches")).status_code == 401


async def test_config_with_quota_enabled(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        cfg = (await env.client().get("/v1/config")).json()
        assert cfg["search"] == {"free": False, "quota_enabled": True, "max_name_length": 120}


async def test_search_history(tmp_path):
    async with Env(tmp_path, quota=settings(free_per_day=10)) as env:
        anon = env.client()
        assert (await anon.get("/v1/account/searches")).status_code == 401
        c, _ = await env.user()
        other, _ = await env.user("o@example.com", ip="198.51.100.7")
        await other.get(COMPARE, params={"name": "Not Mine"})
        for name in ("Card A", "Card B", "Card A", "Card C"):
            env.clock.advance(seconds=5)
            await c.get(COMPARE, params={"name": name})
        r = await c.get("/v1/account/searches")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert [s["name"] for s in r.json()["searches"]] == ["Card C", "Card B", "Card A"]
        assert r.json()["searches"][0]["searched_at"].endswith("Z")
        assert {s["kind"] for s in r.json()["searches"]} == {"card"}
        assert len((await c.get("/v1/account/searches", params={"limit": 2})).json()["searches"]) == 2
        for bad in (0, 201):
            assert (await c.get("/v1/account/searches", params={"limit": bad})).status_code == 422
        assert (await c.get("/v1/quota")).headers["cache-control"] == "no-store"


async def test_startup_cleanup_drops_old_ip_rows_only(tmp_path):
    clock = Clock(utc(2026, 12, 10, 10, 0))
    env = Env(tmp_path, quota=settings(), clock=clock)
    from datetime import date

    with env.engine.begin() as conn:
        for i, (subject, day) in enumerate([
            ("ip:old", date(2026, 12, 7)), ("ip:yesterday", date(2026, 12, 9)),
            ("user:keep", date(2026, 11, 1)),
        ]):
            conn.execute(sqlalchemy.insert(U).values(
                id=str(i), subject=subject, user_id=None, day=day, kind="card", key="k",
                label="k", created_at=clock.now))
    async with env:
        assert sorted(r.subject for r in env.rows(U)) == ["ip:yesterday", "user:keep"]


def test_settings_from_env_validation(monkeypatch):
    monkeypatch.setenv("CZ_MTG_QUOTA_ENABLED", "true")
    monkeypatch.setenv("CZ_MTG_QUOTA_ANON_PER_DAY", "0")
    with pytest.raises(ValueError, match="CZ_MTG_QUOTA_ANON_PER_DAY"):
        QuotaSettings.from_env()
    monkeypatch.setenv("CZ_MTG_QUOTA_ANON_PER_DAY", "3")
    monkeypatch.setenv("CZ_MTG_QUOTA_FREE_PER_DAY", "abc")
    with pytest.raises(ValueError, match="CZ_MTG_QUOTA_FREE_PER_DAY"):
        QuotaSettings.from_env()
    monkeypatch.setenv("CZ_MTG_QUOTA_FREE_PER_DAY", "7")
    monkeypatch.setenv("CZ_MTG_QUOTA_TZ", "Nowhere/Land")
    with pytest.raises(ValueError, match="CZ_MTG_QUOTA_TZ"):
        QuotaSettings.from_env()
    monkeypatch.setenv("CZ_MTG_QUOTA_TZ", "UTC")
    s = QuotaSettings.from_env()
    assert (s.anon_per_day, s.free_per_day, str(s.tz), s.enabled) == (3, 7, "UTC", True)
    monkeypatch.setenv("CZ_MTG_QUOTA_ENABLED", "false")
    assert QuotaSettings.from_env().enabled is False


async def _compare_over_asgi(app, receive) -> int:
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
        "path": COMPARE, "raw_path": COMPARE.encode(), "query_string": b"name=Lightning+Bolt",
        "headers": [(b"host", b"test")], "client": ("203.0.113.5", 4000),
        "server": ("test", 80), "scheme": "http", "root_path": "",
    }
    sent = []

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


async def test_disconnected_search_is_not_charged(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        async def gone():
            return {"type": "http.disconnect"}

        assert await _compare_over_asgi(env.app, gone) == 200
        assert env.rows(U) == []


async def test_connected_search_over_asgi_is_charged(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        async def present():
            return {"type": "http.request", "body": b"", "more_body": False}

        assert await _compare_over_asgi(env.app, present) == 200
        assert len(env.rows(U)) == 1


# --- shop access per tier ---------------------------------------------------------------------------

OPTIMIZE = "/v1/decklists/optimize"
FREE_SHOPS = ["cernyrytir", "rishada", "mtgspot"]


def multi_shop_env(tmp_path, quota=None, **kw):
    adapters = [_EchoAdapter(s, 50 + i)
                for i, s in enumerate(("cernyrytir", "rishada", "mtgspot", "najada", "tolarie"))]
    env = Env(tmp_path, service=CardCompareService(aggregator=Aggregator(adapters=adapters)),
              quota=quota or settings(), **kw)
    env.adapters = {a.shop_id: a for a in adapters}
    return env


def searched(env) -> set[str]:
    return {s for s, a in env.adapters.items() if a.call_count}


async def test_compare_silently_restricts_shops_per_tier(tmp_path):
    async with multi_shop_env(tmp_path) as env:
        anon = env.client()
        r = await anon.get(COMPARE, params={"name": "Card A"})
        assert [s["shop"] for s in r.json()["shops"]] == ["cernyrytir"]
        assert r.json()["quota"]["shops"] == ["cernyrytir"]
        # explicit mix of allowed + locked: locked silently dropped
        r = await anon.get(COMPARE, params={"name": "Card B", "shops": ["najada", "cernyrytir"]})
        assert r.status_code == 200 and [s["shop"] for s in r.json()["shops"]] == ["cernyrytir"]
        assert searched(env) == {"cernyrytir"}

        free, uid = await env.user()
        r = await free.get(COMPARE, params={"name": "Card A"})
        assert sorted(s["shop"] for s in r.json()["shops"]) == sorted(FREE_SHOPS)
        assert r.json()["quota"]["shops"] == FREE_SHOPS
        # exclude_shops still applies on top
        r = await free.get(COMPARE, params={"name": "Card A", "exclude_shops": "rishada"})
        assert sorted(s["shop"] for s in r.json()["shops"]) == ["cernyrytir", "mtgspot"]

        env.set_subscription(uid, plan="premium")
        r = await free.get(COMPARE, params={"name": "Card A"})
        assert len(r.json()["shops"]) == 5 and r.json()["quota"]["shops"] is None


async def test_all_requested_shops_locked_is_402_before_search_and_charge(tmp_path):
    async with multi_shop_env(tmp_path) as env:
        c = env.client()
        r = await c.get(COMPARE, params={"name": "Card A", "shops": ["najada", "tolarie"]})
        assert r.status_code == 402
        body = r.json()
        assert body["detail"] == "shop not available on this plan" and body["code"] == "plan_required"
        assert body["quota"]["shops"] == ["cernyrytir"] and body["quota"]["plan"] == "anonymous"
        assert searched(env) == set() and env.rows(U) == []
        r = await c.get("/v1/cards/search", params={"name": "Card A", "shops": "najada"})
        assert r.status_code == 402 and r.json()["code"] == "plan_required"
        assert searched(env) == set()


async def test_search_endpoint_restricts_shops(tmp_path):
    async with multi_shop_env(tmp_path) as env:
        free, _ = await env.user()
        r = await free.get("/v1/cards/search", params={"name": "Card A"})
        assert sorted(o["shop"] for o in r.json()) == sorted(FREE_SHOPS)
        # legacy: empty list means "all" -> all *allowed*, never everything
        r = await free.get("/v1/cards/search", params={"name": "Card B", "shops": []})
        assert sorted(o["shop"] for o in r.json()) == sorted(FREE_SHOPS)
        assert searched(env) == set(FREE_SHOPS)


async def test_bulk_restricts_shops_and_free_tier_runs_one(tmp_path):
    async with multi_shop_env(tmp_path) as env:
        free, uid = await env.user()
        r = await free.post(OPTIMIZE, json={"decklist": DECK, "shops": ["najada", "rishada"]})
        assert r.status_code == 200
        assert searched(env) == {"rishada"}
        r = await free.post(OPTIMIZE, json={"decklist": "1 Island", "shops": ["najada"]})
        assert r.status_code == 402 and r.json()["detail"] == "shop not available on this plan"
        assert r.json()["code"] == "plan_required" and r.json()["quota"]["shops"] == FREE_SHOPS
        assert len(env.rows(U, kind="decklist")) == 1  # locked request not charged
        # empty shops on bulk = all allowed shops
        for a in env.adapters.values():
            a.call_count = 0
        env.set_subscription(uid, plan="premium")
        assert (await free.post(OPTIMIZE, json={"decklist": "1 Island", "shops": []})).status_code == 200
        assert len(searched(env)) == 5


async def test_plan_shop_disabled_in_config_drops_out(tmp_path):
    adapters = [StubAdapter("cernyrytir", offers=[make_offer(shop="cernyrytir")])]  # rishada/mtgspot not configured
    svc = CardCompareService(aggregator=Aggregator(adapters=adapters))
    async with Env(tmp_path, service=svc, quota=settings()) as env:
        free, _ = await env.user()
        r = await free.get(COMPARE, params={"name": "Card A"})
        assert [s["shop"] for s in r.json()["shops"]] == ["cernyrytir"]
        r = await free.get(COMPARE, params={"name": "Card B", "shops": ["rishada", "mtgspot"]})
        assert r.status_code == 200 and r.json()["shops"] == []
        assert env.rows(U, key="card b") == []
        # bulk with every plan shop unconfigured must not fall back to all shops
        assert (await free.post(OPTIMIZE, json={"decklist": "1 Island", "shops": ["rishada"]})).status_code == 200


async def test_env_override_shop_sets_apply(tmp_path):
    q = settings(anon_shops=("najada",), free_shops=("najada", "tolarie"))
    async with multi_shop_env(tmp_path, quota=q) as env:
        r = await env.client().get(COMPARE, params={"name": "Card A"})
        assert [s["shop"] for s in r.json()["shops"]] == ["najada"]
        assert (await env.client().get("/v1/quota")).json()["shops"] == ["najada"]
        free, _ = await env.user()
        assert (await free.get("/v1/quota")).json()["shops"] == ["najada", "tolarie"]


def test_shop_env_parsing_and_validation(monkeypatch):
    monkeypatch.delenv("CZ_MTG_QUOTA_ANON_SHOPS", raising=False)
    monkeypatch.delenv("CZ_MTG_QUOTA_FREE_SHOPS", raising=False)
    s = QuotaSettings.from_env()
    assert s.anon_shops == ("cernyrytir",) and s.free_shops == tuple(FREE_SHOPS)
    monkeypatch.setenv("CZ_MTG_QUOTA_ANON_SHOPS", " najada , Tolarie ")
    monkeypatch.setenv("CZ_MTG_QUOTA_FREE_SHOPS", "najada")
    s = QuotaSettings.from_env()
    assert s.anon_shops == ("najada", "tolarie") and s.free_shops == ("najada",)
    for var, bad in (("CZ_MTG_QUOTA_ANON_SHOPS", "najada,nope"), ("CZ_MTG_QUOTA_FREE_SHOPS", ""),
                     ("CZ_MTG_QUOTA_FREE_SHOPS", " , ")):
        monkeypatch.setenv(var, bad)
        with pytest.raises(ValueError, match=var):
            QuotaSettings.from_env()
        monkeypatch.delenv(var)
    with pytest.raises(ValueError):
        QuotaSettings(anon_shops=())
    with pytest.raises(ValueError):
        QuotaSettings(free_shops=("nope",))


async def test_bulk_too_large(tmp_path):
    names = "\n".join(f"1 Card {i}" for i in range(11))
    async with multi_shop_env(tmp_path) as env:
        anon = env.client("198.51.100.20")
        assert (await anon.post(OPTIMIZE, json={"decklist": names})).status_code == 401
        free, uid = await env.user()
        r = await free.post(OPTIMIZE, json={"decklist": names})
        assert r.status_code == 402
        body = r.json()
        assert body["detail"] == "bulk search too large for this plan" and body["code"] == "bulk_too_large"
        assert body["max_cards"] == 10 and body["quota"]["shops"] == FREE_SHOPS
        assert searched(env) == set() and env.rows(U) == []
        # 10 distinct cards (duplicates of one name count once) is fine
        ten = "\n".join(f"1 Card {i}" for i in range(10)) + "\n3 card 0"
        assert (await free.post(OPTIMIZE, json={"decklist": ten})).status_code == 200
        env.set_subscription(uid, plan="premium")
        assert (await free.post(OPTIMIZE, json={"decklist": names})).status_code == 200


async def test_unverified_plan_required_beats_bulk_too_large(tmp_path):
    names = "\n".join(f"1 Card {i}" for i in range(11))
    async with multi_shop_env(tmp_path) as env:
        unverified, _ = await env.user("u@example.com", verified=False)
        r = await unverified.post(OPTIMIZE, json={"decklist": names})
        assert r.status_code == 402 and r.json()["code"] == "plan_required"


async def test_premium_limits(tmp_path):
    async with multi_shop_env(tmp_path) as env:
        c, uid = await env.user()
        env.set_subscription(uid, plan="premium")
        q = (await c.get("/v1/quota")).json()
        assert (q["limit"], q["shops"]) == (100, None)
        assert q["decklists"] == {"limit": 100, "used": 0, "remaining": 100, "max_cards": 100}
        for i in range(5):
            r = await c.post(OPTIMIZE, json={"decklist": f"1 Card {i}"})
            assert r.status_code == 200
        q = (await c.get("/v1/quota")).json()
        assert (q["used"], q["remaining"], q["decklists"]["used"]) == (5, 95, 5)


async def test_card_and_bulk_searches_share_one_budget(tmp_path):
    async with multi_shop_env(tmp_path, quota=settings(free_per_day=3)) as env:
        c, _ = await env.user()
        assert (await c.get(COMPARE, params={"name": "Card A"})).status_code == 200
        assert (await c.post(OPTIMIZE, json={"decklist": "1 Card 1"})).status_code == 200
        assert (await c.post(OPTIMIZE, json={"decklist": "1 Card 1", "strategy": "fewest_shops"})).status_code == 200  # free
        q = (await c.get("/v1/quota")).json()
        assert (q["used"], q["remaining"], q["decklists"]["used"], q["decklists"]["remaining"]) == (2, 1, 2, 1)
        assert (await c.post(OPTIMIZE, json={"decklist": "1 Card 2"})).status_code == 200
        r = await c.post(OPTIMIZE, json={"decklist": "1 Card 3"})
        assert r.status_code == 402 and r.json()["code"] == "quota_exceeded"
        assert r.json()["quota"]["shops"] == FREE_SHOPS
        r = await c.get(COMPARE, params={"name": "Card B"})
        assert r.status_code == 402 and r.json()["code"] == "quota_exceeded"
        assert (await c.post(OPTIMIZE, json={"decklist": "1 Card 2"})).status_code == 200  # repeat stays free
        hist = (await c.get("/v1/account/searches")).json()["searches"]
        assert sorted(h["name"] for h in hist) == ["Card A", "Seznam: 1 karta, 1 kus", "Seznam: 1 karta, 1 kus"]
        assert sorted((h["name"], h["kind"]) for h in hist) == [
            ("Card A", "card"),
            ("Seznam: 1 karta, 1 kus", "decklist"),
            ("Seznam: 1 karta, 1 kus", "decklist"),
        ]


async def test_quota_disabled_has_no_shop_restriction(tmp_path):
    async with multi_shop_env(tmp_path, quota=QuotaSettings(enabled=False)) as env:
        c = env.client()
        q = (await c.get("/v1/quota")).json()
        assert q["shops"] is None and q["decklists"]["max_cards"] is None
        r = await c.get(COMPARE, params={"name": "Card A"})
        assert len(r.json()["shops"]) == 5
        r = await c.get(COMPARE, params={"name": "Card A", "shops": ["najada"]})
        assert r.status_code == 200 and [s["shop"] for s in r.json()["shops"]] == ["najada"]
        free, _ = await env.user()
        big = "\n".join(f"1 Card {i}" for i in range(30))
        assert (await free.post(OPTIMIZE, json={"decklist": big})).status_code == 200


async def test_quota_disabled_reports_real_plan_and_email_verification(tmp_path):
    async with Env(tmp_path, quota=QuotaSettings(enabled=False)) as env:
        anon = (await env.client().get("/v1/quota")).json()
        assert (anon["plan"], anon["authenticated"], anon["email_verified"]) == ("anonymous", False, None)
        unverified, _ = await env.user("u@example.com", verified=False)
        q = (await unverified.get("/v1/quota")).json()
        assert (q["plan"], q["authenticated"], q["email_verified"]) == ("anonymous", True, False)
        free, _ = await env.user("v@example.com", ip="198.51.100.7")
        q = (await free.get("/v1/quota")).json()
        assert (q["plan"], q["authenticated"], q["email_verified"]) == ("free", True, True)
        assert (q["limit"], q["remaining"], q["shops"]) == (None, None, None)
        assert q["decklists"]["limit"] is None and q["decklists"]["remaining"] is None
        premium, uid = await env.user("p@example.com", ip="198.51.100.8")
        env.set_subscription(uid)
        assert (await premium.get("/v1/quota")).json()["plan"] == "premium"


# --- open beta switch (CZ_MTG_BETA_FREE_PREMIUM) ----------------------------


def beta_settings(monkeypatch, value="true", **env) -> QuotaSettings:
    monkeypatch.setenv("CZ_MTG_QUOTA_ENABLED", "true")
    monkeypatch.setenv("CZ_MTG_QUOTA_HASH_SECRET", "test-secret")
    monkeypatch.setenv("CZ_MTG_BETA_FREE_PREMIUM", value)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return QuotaSettings.from_env()


async def test_beta_free_user_gets_premium_limits(tmp_path, monkeypatch):
    big = "\n".join(f"1 Card {i}" for i in range(11))  # above the normal free cap of 10
    async with multi_shop_env(tmp_path, quota=beta_settings(monkeypatch)) as env:
        c, _ = await env.user()
        q = (await c.get("/v1/quota")).json()
        assert (q["plan"], q["limit"], q["shops"]) == ("free", 100, None)
        assert q["decklists"]["max_cards"] == 100
        assert (await c.post(OPTIMIZE, json={"decklist": big})).status_code == 200
        r = await c.get(COMPARE, params={"name": "Card A"})
        assert len(r.json()["shops"]) == 5  # every shop, not just the free three
        free = (await c.get("/v1/billing/plans")).json()["tiers"][1]
        assert (free["id"], free["name"], free["price_cents"]) == ("free", "S účtem", 0)
        assert (free["daily_searches"], free["bulk_max_cards"], free["shops"]) == (100, 100, None)
        # anonymous and unverified callers are unchanged
        anon = env.client("198.51.100.20")
        assert (await anon.get("/v1/quota")).json()["limit"] == 2
        unverified, _ = await env.user("u@example.com", verified=False)
        assert (await unverified.get("/v1/quota")).json()["limit"] == 2


async def test_beta_off_changes_nothing(tmp_path, monkeypatch):
    async with multi_shop_env(tmp_path, quota=beta_settings(monkeypatch, "false")) as env:
        c, _ = await env.user()
        q = (await c.get("/v1/quota")).json()
        assert (q["limit"], q["shops"], q["decklists"]["max_cards"]) == (10, FREE_SHOPS, 10)
        free = (await c.get("/v1/billing/plans")).json()["tiers"][1]
        assert (free["daily_searches"], free["bulk_max_cards"], free["shops"]) == (10, 10, FREE_SHOPS)
        assert (await c.get("/v1/config")).json()["beta"] is False


async def test_beta_explicit_env_overrides_win(tmp_path, monkeypatch):
    q = beta_settings(monkeypatch, CZ_MTG_QUOTA_FREE_PER_DAY="7", CZ_MTG_QUOTA_FREE_SHOPS="najada")
    async with multi_shop_env(tmp_path, quota=q) as env:
        c, _ = await env.user()
        body = (await c.get("/v1/quota")).json()
        assert (body["limit"], body["shops"]) == (7, ["najada"])
        assert body["decklists"]["max_cards"] == 100  # bulk cap still premium


async def test_config_reports_beta_flag(tmp_path, monkeypatch):
    async with multi_shop_env(tmp_path, quota=beta_settings(monkeypatch)) as env:
        assert (await env.client().get("/v1/config")).json()["beta"] is True


async def test_plans_expose_ads_and_beta_does_not_change_them(tmp_path, monkeypatch):
    for quota in (settings(), beta_settings(monkeypatch)):
        async with multi_shop_env(tmp_path / str(quota.beta_free_premium), quota=quota) as env:
            tiers = (await env.client().get("/v1/billing/plans")).json()["tiers"]
            assert [(t["id"], t["ads"]) for t in tiers] == [
                ("anonymous", "full"), ("free", "short"), ("premium", "none")]
