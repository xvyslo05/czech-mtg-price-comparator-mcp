"""Open-beta hardening: limiter keys, error text, size limits, startup guard,
SQLite pragmas, session touch throttle, retention, cache bound, User-Agent."""
from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
import sqlalchemy
from starlette.responses import PlainTextResponse

from cz_mtg_compare import cache as cache_mod
from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.cache import TTLCache
from cz_mtg_compare.db.config import DatabaseSettings
from cz_mtg_compare.db.engine import (
    create_engine_from_settings,
    session_factory_from_engine,
)
from cz_mtg_compare.db.models import (
    EmailVerificationToken,
    PasswordResetToken,
    SearchUsage,
    Session,
)
from cz_mtg_compare.http_client import build_user_agent
from cz_mtg_compare.service import CardCompareService
from cz_mtg_compare.web import maintenance
from cz_mtg_compare.web.app import create_app
from cz_mtg_compare.web.auth_config import AuthCookieSettings
from cz_mtg_compare.web.mailer import SmtpMailer
from cz_mtg_compare.web.quota import QuotaService, QuotaSettings
from cz_mtg_compare.web.rate_limit import RateLimitMiddleware, RateLimitSettings
from cz_mtg_compare.web.sessions import hash_session_id

from ._factories import StubAdapter
from ._web_env import Env, utc


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Bare ``create_app()`` reads these; never let the developer's shell leak in."""
    monkeypatch.setenv("CZ_MTG_PUBLIC_BASE_URL", "http://localhost:8080")
    for name in (
        "CZ_MTG_DATABASE_URL",
        "CZ_MTG_SMTP_HOST",
        "CZ_MTG_SMTP_FROM",
        "CZ_MTG_QUOTA_HASH_SECRET",
        "CZ_MTG_COOKIE_SECURE",
        "CZ_MTG_BETA_FREE_PREMIUM",
        "CZ_MTG_CONTACT",
        "CZ_MTG_MAX_UNIQUE_CARDS",
        "CZ_MTG_QUOTA_FREE_PER_DAY",
        "CZ_MTG_QUOTA_FREE_SHOPS",
    ):
        monkeypatch.delenv(name, raising=False)


# --- A2 rate limiter keys ----------------------------------------------------


async def _hit(app, client, path="/v1/cards/search"):
    transport = httpx.ASGITransport(app=app, client=(client, 1))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        return (await c.get(path)).status_code


async def test_limiter_shares_a_bucket_per_ipv6_slash_64():
    async def inner(scope, receive, send):
        await PlainTextResponse("ok")(scope, receive, send)

    app = RateLimitMiddleware(inner, RateLimitSettings(search_per_minute=1))
    assert await _hit(app, "2001:db8:1:1::1") == 200
    assert await _hit(app, "2001:db8:1:1::2") == 429  # same /64
    assert await _hit(app, "2001:db8:1:1:ffff::9") == 429
    assert await _hit(app, "2001:db8:1:2::1") == 200  # different /64
    assert await _hit(app, "198.51.100.1") == 200


# --- A3 last_error -------------------------------------------------------------


async def test_shops_endpoint_hides_exception_text():
    adapter = StubAdapter(
        "najada", [], raise_exc=RuntimeError("GET https://shop.example/?q=secret-term failed")
    )
    svc = CardCompareService(aggregator=Aggregator(adapters=[adapter]))
    app = create_app(svc)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("203.0.113.1", 1))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            await c.get("/v1/cards/compare", params={"name": "Secret Card"})
            body = (await c.get("/v1/shops")).json()
    assert body[0]["last_error"] == "RuntimeError"
    assert "secret-term" not in str(body)


# --- A5 / A6 -----------------------------------------------------------------


async def test_card_cap_error_has_no_config_hint(monkeypatch, tmp_path):
    monkeypatch.setenv("CZ_MTG_MAX_UNIQUE_CARDS", "2")
    async with Env(tmp_path, quota=QuotaSettings(enabled=False)) as env:
        c, _ = await env.user()
        r = await c.post("/v1/decklists/optimize", json={"decklist": "1 A\n1 B\n1 C"})
    assert r.status_code == 400
    assert "3 unique cards" in r.json()["detail"] and "2-card" in r.json()["detail"]
    assert "CZ_MTG" not in r.json()["detail"]


@pytest.mark.parametrize(
    "path", ["/v1/decklists/optimize", "/v1/decklists/optimize/stream", "/v1/decklists/check"]
)
async def test_overlong_decklist_is_422(path):
    app = create_app()
    transport = httpx.ASGITransport(app=app, client=("203.0.113.1", 1))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.post(path, json={"decklist": "1 Sol Ring\n" * 10_000})
        assert len("1 Sol Ring\n" * 10_000) > 100_000
        assert r.status_code == 422
        r = await c.post(path, json={"decklist": "x" * 100_000})
        assert r.status_code != 422  # exactly at the limit is accepted


# --- A7 mail failures are logged by type only ----------------------------------


async def test_mail_failure_is_logged_without_address_or_token(tmp_path, caplog):
    class Broken:
        async def send_verification_email(self, *, to, verification_url, lang="cs"):
            raise ConnectionError(f"cannot reach for {to} {verification_url}")

        async def send_password_reset_email(self, *, to, reset_url, lang="cs"):
            pass

    env = Env(tmp_path)
    env.app = create_app(
        env.service,
        db_settings=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path / 'web.sqlite'}"),
        auth_settings=AuthCookieSettings(secure=False),
        mailer=Broken(),
        quota_settings=QuotaSettings(enabled=False),
        rate_limit_settings=RateLimitSettings(auth_per_minute=1000),
    )
    async with env:
        with caplog.at_level("WARNING"):
            r = await env.client().post(
                "/v1/auth/signup", json={"email": "who@example.com", "password": "longpassword"}
            )
    assert r.status_code == 201
    text = caplog.text
    assert "verification email delivery failed: ConnectionError" in text
    assert "who@example.com" not in text and "token=" not in text


# --- B1 startup guard ------------------------------------------------------------

PROD = {
    "CZ_MTG_PUBLIC_BASE_URL": "https://cardtutor.example",
    "CZ_MTG_DATABASE_URL": "sqlite+aiosqlite:////var/lib/cardtutor/app.db",
    "CZ_MTG_SMTP_HOST": "smtp.example",
    "CZ_MTG_SMTP_FROM": "noreply@cardtutor.example",
    "CZ_MTG_QUOTA_ENABLED": "true",
    "CZ_MTG_QUOTA_HASH_SECRET": "s3cret",
    "CZ_MTG_COOKIE_SECURE": "true",
}


def _prod_env(monkeypatch, **override):
    for k, v in {**PROD, **override}.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)


def test_guard_passes_with_complete_config(monkeypatch):
    _prod_env(monkeypatch)
    create_app()


def test_guard_names_every_missing_item(monkeypatch):
    _prod_env(
        monkeypatch,
        CZ_MTG_DATABASE_URL=None,
        CZ_MTG_SMTP_HOST=None,
        CZ_MTG_QUOTA_HASH_SECRET=None,
        CZ_MTG_COOKIE_SECURE="false",
    )
    with pytest.raises(RuntimeError) as exc:
        create_app()
    msg = str(exc.value)
    for name in ("CZ_MTG_DATABASE_URL", "CZ_MTG_SMTP_HOST", "CZ_MTG_QUOTA_HASH_SECRET", "CZ_MTG_COOKIE_SECURE"):
        assert name in msg


@pytest.mark.parametrize(
    "override, name",
    [
        ({"CZ_MTG_DATABASE_URL": "sqlite+aiosqlite:///:memory:"}, "CZ_MTG_DATABASE_URL"),
        ({"CZ_MTG_SMTP_FROM": None}, "CZ_MTG_SMTP_FROM"),
        ({"CZ_MTG_QUOTA_HASH_SECRET": None}, "CZ_MTG_QUOTA_HASH_SECRET"),
        ({"CZ_MTG_COOKIE_SECURE": "false"}, "CZ_MTG_COOKIE_SECURE"),
    ],
)
def test_guard_each_item_alone(monkeypatch, override, name):
    _prod_env(monkeypatch, **override)
    with pytest.raises(RuntimeError, match=name):
        create_app()


def test_guard_refuses_disabled_quota_even_without_secret(monkeypatch):
    _prod_env(monkeypatch, CZ_MTG_QUOTA_ENABLED="false", CZ_MTG_QUOTA_HASH_SECRET=None)
    with pytest.raises(RuntimeError, match="CZ_MTG_QUOTA_ENABLED"):
        create_app()


@pytest.mark.parametrize("base", ["http://localhost:8080", "http://127.0.0.1:8080"])
def test_guard_silent_for_dev_and_unset(monkeypatch, base):
    _prod_env(
        monkeypatch,
        CZ_MTG_PUBLIC_BASE_URL=base,
        CZ_MTG_DATABASE_URL=None,
        CZ_MTG_SMTP_HOST=None,
        CZ_MTG_QUOTA_HASH_SECRET=None,
        CZ_MTG_COOKIE_SECURE="false",
    )
    create_app()


@pytest.mark.parametrize("bad", ["cardtutor.cz", "//cardtutor.cz", "ftp://cardtutor.cz", "https://"])
def test_guard_rejects_unparsable_base_url(monkeypatch, bad):
    _prod_env(monkeypatch, CZ_MTG_PUBLIC_BASE_URL=bad)
    with pytest.raises(RuntimeError, match="CZ_MTG_PUBLIC_BASE_URL must be an http"):
        create_app()


@pytest.mark.parametrize(
    "url",
    ["sqlite+aiosqlite://", "sqlite+aiosqlite:///:memory:", "sqlite+aiosqlite:///"],
)
def test_guard_detects_every_in_memory_sqlite_spelling(monkeypatch, url):
    _prod_env(monkeypatch, CZ_MTG_DATABASE_URL=url)
    with pytest.raises(RuntimeError, match="CZ_MTG_DATABASE_URL"):
        create_app()


def test_guard_accepts_file_and_postgres_urls(monkeypatch):
    for url in ("sqlite+aiosqlite:////var/lib/x/app.db", "postgresql+asyncpg://u:p@h/db"):
        _prod_env(monkeypatch, CZ_MTG_DATABASE_URL=url)
        create_app()


def test_guard_skips_injected_objects(monkeypatch):
    _prod_env(
        monkeypatch,
        CZ_MTG_DATABASE_URL=None,
        CZ_MTG_SMTP_HOST=None,
        CZ_MTG_QUOTA_HASH_SECRET=None,
        CZ_MTG_COOKIE_SECURE="false",
    )
    create_app(
        db_settings=DatabaseSettings(url="sqlite+aiosqlite:///:memory:"),
        mailer=SmtpMailer(host="h", port=25, sender="a@b.c"),
        quota_settings=QuotaSettings(enabled=True, hash_secret="x"),
        auth_settings=AuthCookieSettings(secure=False),
    )


# --- B3 SQLite pragmas -----------------------------------------------------------


async def test_file_sqlite_runs_in_wal_with_busy_timeout(tmp_path):
    engine = create_engine_from_settings(
        DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path / 'x.db'}")
    )
    async with engine.connect() as conn:
        assert (await conn.execute(sqlalchemy.text("PRAGMA journal_mode"))).scalar() == "wal"
        assert (await conn.execute(sqlalchemy.text("PRAGMA busy_timeout"))).scalar() == 5000
        assert (await conn.execute(sqlalchemy.text("PRAGMA synchronous"))).scalar() == 1  # NORMAL
    await engine.dispose()


async def test_in_memory_sqlite_still_works():
    engine = create_engine_from_settings(DatabaseSettings(url="sqlite+aiosqlite:///:memory:"))
    async with engine.connect() as conn:
        assert (await conn.execute(sqlalchemy.text("SELECT 1"))).scalar() == 1
    await engine.dispose()


# --- B4 last_seen_at throttle ------------------------------------------------------


async def test_last_seen_is_written_at_most_once_a_minute(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        sid = c.cookies.get("cz_session")
        S = Session.__table__

        def seen():
            with env.engine.connect() as conn:
                return conn.execute(sqlalchemy.select(S.c.last_seen_at).where(S.c.id == hash_session_id(sid))).scalar_one()

        with env.engine.begin() as conn:
            conn.execute(sqlalchemy.update(S).values(last_seen_at=utc(2020, 1, 1)))
        await c.get("/v1/auth/whoami")
        first = seen()
        assert first.year >= 2026  # stale value refreshed
        await c.get("/v1/auth/whoami")
        assert seen() == first  # within 60 s: untouched


# --- C1 maintenance --------------------------------------------------------------


def _usage(subject, day, key, user_id=None):
    return {"id": key, "subject": subject, "user_id": user_id, "day": day, "kind": "card", "key": key,
            "label": key, "created_at": utc(2026, 1, 1)}


async def test_maintenance_purges_old_rows_only(tmp_path):
    from datetime import date

    async with Env(tmp_path) as env:  # clock: 2026-12-01 10:00 UTC
        _, uid = await env.user()
        quota = QuotaService(QuotaSettings(enabled=True, hash_secret="x"), env.clock)
        today = date(2026, 12, 1)
        now = env.clock.now
        with env.engine.begin() as conn:
            conn.execute(sqlalchemy.insert(SearchUsage.__table__), [
                _usage(f"user:{uid}", today - timedelta(days=91), "old", uid),
                _usage(f"user:{uid}", today - timedelta(days=89), "recent", uid),
                _usage(f"user:{uid}", today, "today", uid),
                _usage("ip:abc", today - timedelta(days=5), "anon-old"),
                _usage("ip:abc", today - timedelta(days=1), "anon-yesterday"),
            ])
            S = Session.__table__
            conn.execute(sqlalchemy.insert(S), [
                {"id": "expired", "user_id": None, "csrf_token": "c", "created_at": now,
                 "last_seen_at": now, "expires_at": now - timedelta(minutes=1)},
                {"id": "live", "user_id": None, "csrf_token": "c", "created_at": now,
                 "last_seen_at": now, "expires_at": now + timedelta(hours=1)},
            ])
            for table, cls in (("email_verification_tokens", EmailVerificationToken),
                               ("password_reset_tokens", PasswordResetToken)):
                T = cls.__table__
                rows = [
                    ("old-used", now - timedelta(days=8), now + timedelta(days=1), now - timedelta(days=8)),
                    ("old-expired", now - timedelta(days=8), now - timedelta(days=7, hours=1), None),
                    ("old-live", now - timedelta(days=8), now + timedelta(days=1), None),
                    ("new-used", now - timedelta(days=1), now + timedelta(days=1), now),
                    ("new-expired", now - timedelta(days=2), now - timedelta(days=1), None),
                ]
                conn.execute(sqlalchemy.insert(T), [
                    {"id": f"{table}-{n}", "user_id": uid, "token_hash": f"{table}-{n}",
                     "created_at": c, "expires_at": e, "used_at": u} for n, c, e, u in rows])
        factory = session_factory_from_engine(env.app.state.db_engine)
        await maintenance.run_maintenance(factory, quota)

        with env.engine.connect() as conn:
            usage = {r for (r,) in conn.execute(sqlalchemy.select(SearchUsage.__table__.c.key))}
            assert usage == {"recent", "today", "anon-yesterday"}
            sessions = {r for (r,) in conn.execute(sqlalchemy.select(Session.__table__.c.id))}
            assert "expired" not in sessions and "live" in sessions
            for cls, table in ((EmailVerificationToken, "email_verification_tokens"),
                               (PasswordResetToken, "password_reset_tokens")):
                ids = {r for (r,) in conn.execute(sqlalchemy.select(cls.__table__.c.id))
                       if r.startswith(table)}  # the signup token is not part of the fixture
                assert ids == {f"{table}-{n}" for n in ("old-live", "new-used", "new-expired")}


async def test_purge_does_not_change_todays_charging(tmp_path):
    q = QuotaSettings(enabled=True, hash_secret="x", free_per_day=1)
    async with Env(tmp_path, quota=q) as env:
        c, _ = await env.user()
        assert (await c.get("/v1/cards/compare", params={"name": "Card A"})).json()["quota"]["charged"]
        await maintenance.run_maintenance(
            session_factory_from_engine(env.app.state.db_engine),
            QuotaService(q, env.clock),
        )
        r = await c.get("/v1/cards/compare", params={"name": "Card A"})
        assert r.json()["quota"]["charged"] is False and r.json()["quota"]["used"] == 1


async def test_loop_survives_failures_and_cancels_cleanly(monkeypatch):
    calls = 0

    async def boom(factory, quota):
        nonlocal calls
        calls += 1
        raise RuntimeError("db down")

    monkeypatch.setattr(maintenance, "run_maintenance", boom)
    monkeypatch.setattr(maintenance, "MAINTENANCE_INTERVAL_S", 0.01)
    task = asyncio.create_task(maintenance.maintenance_loop(None, None))
    await asyncio.sleep(0.1)
    assert calls >= 2 and not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_lifespan_runs_maintenance_and_shuts_down(tmp_path, monkeypatch):
    runs = []

    async def record(factory, quota, **kwargs):
        runs.append(1)

    import cz_mtg_compare.web.app as app_mod

    monkeypatch.setattr(app_mod, "run_maintenance", record)
    async with Env(tmp_path):
        assert runs == [1]


# --- C2 cache bound ---------------------------------------------------------------


def test_cache_drops_expired_then_oldest(monkeypatch):
    t = [0.0]
    monkeypatch.setattr(cache_mod.time, "monotonic", lambda: t[0])
    c: TTLCache[int] = TTLCache(ttl_seconds=10, max_entries=3)
    c.set("a", 1)
    t[0] = 5
    c.set("b", 2)
    c.set("c", 3)
    t[0] = 11  # "a" expired
    c.set("d", 4)
    assert c.get("a") is None and {c.get(k) for k in "bcd"} == {2, 3, 4}
    c.set("e", 5)  # nothing expired: oldest ("b") goes
    assert c.get("b") is None and {c.get(k) for k in "cde"} == {3, 4, 5}
    assert len(c._store) == 3
    c.set("c", 9)  # overwrite does not evict
    assert len(c._store) == 3 and c.get("d") == 4


# --- C3 session-creating GETs are rate limited -----------------------------------------


async def test_google_start_is_in_the_auth_bucket():
    async def inner(scope, receive, send):
        await PlainTextResponse("ok")(scope, receive, send)

    app = RateLimitMiddleware(inner, RateLimitSettings(auth_per_minute=2))
    start = "/v1/auth/oauth/google/start"
    assert [await _hit(app, "192.0.2.9", start) for _ in range(3)] == [200, 200, 429]


async def test_csrf_has_its_own_bucket_with_the_search_limit():
    async def inner(scope, receive, send):
        await PlainTextResponse("ok")(scope, receive, send)

    app = RateLimitMiddleware(
        inner, RateLimitSettings(search_per_minute=3, auth_per_minute=1, optimize_per_minute=1)
    )
    csrf = "/v1/auth/csrf"
    assert [await _hit(app, "192.0.2.9", csrf) for _ in range(4)] == [200, 200, 200, 429]
    # It neither uses up the search or auth budget nor is limited by them.
    assert await _hit(app, "192.0.2.9", "/v1/cards/search") == 200
    assert await _hit(app, "192.0.2.9", "/v1/auth/oauth/google/start") == 200


# --- E1 User-Agent ------------------------------------------------------------------------


def test_user_agent_contact(monkeypatch):
    monkeypatch.delenv("CZ_MTG_CONTACT", raising=False)
    ua = build_user_agent()
    assert ua.startswith("CardTutor/") and "your-org" not in ua
    assert "github.com/cardtutor/czech-mtg-price-comparator-mcp" in ua
    monkeypatch.setenv("CZ_MTG_CONTACT", "ops@cardtutor.example")
    assert build_user_agent().endswith("(+ops@cardtutor.example)")


# --- G2 beta flag ----------------------------------------------------------------------------


def test_config_beta_flag_defaults_false():
    app = create_app()
    from fastapi.testclient import TestClient

    with TestClient(app) as c:
        assert c.get("/v1/config").json()["beta"] is False


# --- password hashing is bounded -----------------------------------------------------------------


async def test_password_work_runs_at_most_two_at_a_time(monkeypatch):
    import threading
    import time

    import cz_mtg_compare.web.app as app_mod

    monkeypatch.setattr(app_mod, "_PASSWORD_WORK", asyncio.Semaphore(2))
    lock, state = threading.Lock(), {"now": 0, "max": 0}

    def slow(x):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
        return x

    assert await asyncio.gather(*(app_mod._hash_work(slow, i) for i in range(8))) == list(range(8))
    assert state["max"] == 2


# --- a failing last_seen_at write never fails the request -------------------------------------------


async def test_session_touch_failure_does_not_fail_the_request(tmp_path, monkeypatch):
    from cz_mtg_compare.web import middleware

    async with Env(tmp_path) as env:
        c, _ = await env.user()
        sid = c.cookies.get("cz_session")
        S = Session.__table__
        with env.engine.begin() as conn:
            conn.execute(sqlalchemy.update(S).values(last_seen_at=utc(2020, 1, 1)))
        real = middleware.load_session

        async def load_then_delete(db, settings, session_id):
            row = await real(db, settings, session_id)
            # Logout in another tab: the row disappears before our commit.
            with env.engine.begin() as conn:
                conn.execute(sqlalchemy.delete(S).where(S.c.id == hash_session_id(session_id)))
            return row

        monkeypatch.setattr(middleware, "load_session", load_then_delete)
        r = await c.get("/v1/auth/whoami")
        assert r.status_code == 200
        assert r.json()["authenticated"] is False  # the row is gone
        assert sid


async def test_session_touch_failure_rereads_the_row_by_its_hash(tmp_path, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    async with Env(tmp_path) as env:
        c, _ = await env.user()
        S = Session.__table__
        with env.engine.begin() as conn:
            conn.execute(sqlalchemy.update(S).values(last_seen_at=utc(2020, 1, 1)))
        real_commit = AsyncSession.commit
        calls = {"n": 0}

        async def failing_once(self):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("lock timeout")  # the last_seen_at touch fails
            return await real_commit(self)

        monkeypatch.setattr(AsyncSession, "commit", failing_once)
        r = await c.get("/v1/auth/whoami")
        assert r.status_code == 200
        assert r.json()["authenticated"] is True  # re-read by the stored hash, still signed in


def test_cache_overwrite_moves_key_to_the_newest_end(monkeypatch):
    t = [0.0]
    monkeypatch.setattr(cache_mod.time, "monotonic", lambda: t[0])
    c: TTLCache[int] = TTLCache(ttl_seconds=100, max_entries=3)
    for i, k in enumerate("abc"):
        t[0] = i
        c.set(k, i)
    t[0] = 3
    c.set("a", 10)  # "a" is now the newest, "b" the oldest
    t[0] = 4
    c.set("d", 4)  # full: evicts "b", not the refreshed "a"
    assert c.get("b") is None
    assert {k: c.get(k) for k in "acd"} == {"a": 10, "c": 2, "d": 4}
    t[0] = 103.5  # "a" (t=3) has just expired, "d" (t=4) has not
    assert c.get("a") is None and c.get("d") == 4


def test_user_agent_ignores_contact_with_control_characters(monkeypatch):
    import httpx

    for bad in ("a@b.c\r\nX-Injected: 1", "a@b.c\x07", "tab\there"):
        monkeypatch.setenv("CZ_MTG_CONTACT", bad)
        ua = build_user_agent()
        assert "\n" not in ua and "\r" not in ua and "\t" not in ua
        assert "github.com/cardtutor/czech-mtg-price-comparator-mcp" in ua
        httpx.Headers({"User-Agent": ua}).raw  # a valid header value


def test_user_agent_version_is_the_package_version(monkeypatch):
    from importlib import metadata

    monkeypatch.delenv("CZ_MTG_CONTACT", raising=False)
    assert f"CardTutor/{metadata.version('cz-mtg-compare-mcp')} " in build_user_agent()
