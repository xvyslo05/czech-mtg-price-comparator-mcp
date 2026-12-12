"""Abuse limits and account hardening: search attempts, one running bulk
search, mail budget, signup cap, reset cap, unverified purge, anonymous
session TTL, hashed session ids, cookie names, feedback per sender."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import sqlite3
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
import sqlalchemy

from cz_mtg_compare.db.models import (
    Feedback,
    OAuthIdentity,
    PasswordResetToken,
    SearchUsage,
    Session,
    User,
)
from cz_mtg_compare.web.auth_config import AuthCookieSettings
from cz_mtg_compare.web.maintenance import run_maintenance
from cz_mtg_compare.web.quota import QuotaService, QuotaSettings

from ._factories import StubAdapter, make_offer
from ._web_env import Env, utc

COMPARE = "/v1/cards/compare"
OPTIMIZE = "/v1/decklists/optimize"
STREAM = "/v1/decklists/optimize/stream"
CHECK = "/v1/decklists/check"
DECK = "4 Lightning Bolt"
REPO_ROOT = Path(__file__).resolve().parent.parent


def settings(**kw) -> QuotaSettings:
    return QuotaSettings(enabled=True, hash_secret="test-secret", **kw)


# --- SEC-3a: attempts ----------------------------------------------------------


async def test_anonymous_21st_attempt_is_429_even_without_results(tmp_path):
    adapter = StubAdapter("cernyrytir", offers=[])
    async with Env(tmp_path, quota=settings(), adapter=adapter) as env:
        c = env.client()
        for i in range(20):
            assert (await c.get(COMPARE, params={"name": f"Nothing {i}"})).status_code == 200
        calls = adapter.call_count
        r = await c.get("/v1/cards/search", params={"name": "Nothing 99"})
        assert r.status_code == 429
        assert r.json() == {"detail": "too many searches today", "code": "attempts_exceeded"}
        # 10:00 UTC = 11:00 Prague: the quota day resets in 13 hours.
        assert r.headers["retry-after"] == str(13 * 3600)
        assert adapter.call_count == calls  # no shop was queried
        # another address has its own counter
        assert (await env.client("203.0.113.77").get(COMPARE, params={"name": "x"})).status_code == 200


async def test_free_repeats_count_and_402_wins_when_charged_limit_is_hit_first(tmp_path):
    async with Env(tmp_path, quota=settings(anon_per_day=2, anon_attempts_per_day=3)) as env:
        c = env.client()
        assert (await c.get(COMPARE, params={"name": "Card A"})).status_code == 200
        assert (await c.get(COMPARE, params={"name": "Card A"})).status_code == 200  # free repeat, attempt 2
        assert (await c.get(COMPARE, params={"name": "Card B"})).status_code == 200  # attempt 3
        r = await c.get(COMPARE, params={"name": "Card A"})  # free repeat, attempt 4
        assert r.status_code == 429 and r.json()["code"] == "attempts_exceeded"
        r = await c.get(COMPARE, params={"name": "Card C"})  # new card over the charged limit
        assert r.status_code == 402 and r.json()["code"] == "quota_exceeded"


async def test_attempts_reset_with_the_quota_day(tmp_path):
    async with Env(tmp_path, quota=settings(anon_attempts_per_day=1)) as env:
        c = env.client()
        assert (await c.get(COMPARE, params={"name": "Card A"})).status_code == 200
        assert (await c.get(COMPARE, params={"name": "Card A"})).status_code == 429
        env.clock.advance(days=1)
        assert (await c.get(COMPARE, params={"name": "Card A"})).status_code == 200


async def test_check_does_not_count_and_verified_users_use_their_own_limit(tmp_path):
    async with Env(tmp_path, quota=settings(attempts_per_day=2)) as env:
        c, _ = await env.user()
        for _ in range(5):
            assert (await c.post(CHECK, json={"decklist": DECK})).status_code == 200
        assert (await c.post(OPTIMIZE, json={"decklist": DECK})).status_code == 200
        assert (await c.get(COMPARE, params={"name": "Card A"})).status_code == 200
        r = await c.get(COMPARE, params={"name": "Card B"})
        assert r.status_code == 429 and r.json()["code"] == "attempts_exceeded"


async def test_attempts_off_when_quota_disabled(tmp_path):
    async with Env(tmp_path, quota=QuotaSettings(enabled=False, anon_attempts_per_day=1)) as env:
        c = env.client()
        for _ in range(3):
            assert (await c.get(COMPARE, params={"name": "Card A"})).status_code == 200


def test_attempt_settings_validation(monkeypatch):
    monkeypatch.setenv("CZ_MTG_QUOTA_ANON_ATTEMPTS_PER_DAY", "0")
    with pytest.raises(ValueError, match="CZ_MTG_QUOTA_ANON_ATTEMPTS_PER_DAY"):
        QuotaSettings.from_env()
    monkeypatch.setenv("CZ_MTG_QUOTA_ANON_ATTEMPTS_PER_DAY", "7")
    monkeypatch.setenv("CZ_MTG_QUOTA_ATTEMPTS_PER_DAY", "9")
    s = QuotaSettings.from_env()
    assert (s.anon_attempts_per_day, s.attempts_per_day) == (7, 9)
    monkeypatch.delenv("CZ_MTG_QUOTA_ANON_ATTEMPTS_PER_DAY")
    monkeypatch.delenv("CZ_MTG_QUOTA_ATTEMPTS_PER_DAY")
    s = QuotaSettings.from_env()
    assert (s.anon_attempts_per_day, s.attempts_per_day) == (20, 300)


def test_attempt_counter_is_bounded():
    from cz_mtg_compare.web.quota import DailyCounter

    counter = DailyCounter(max_keys=3)
    day = utc(2026, 12, 1).date()
    for key in "abcd":
        assert counter.hit(key, day, 5)
    assert counter.used("a", day) == 0 and counter.used("d", day) == 1


# --- SEC-3b: one running bulk search -------------------------------------------


def _slow_env(tmp_path):
    adapter = StubAdapter("cernyrytir", offers=[make_offer(shop="cernyrytir")], delay_s=0.4)
    return Env(tmp_path, quota=settings(), adapter=adapter)


async def test_second_concurrent_optimize_is_429_then_slot_is_released(tmp_path):
    async with _slow_env(tmp_path) as env:
        c, _ = await env.user()
        first = asyncio.create_task(c.post(OPTIMIZE, json={"decklist": DECK}))
        await asyncio.sleep(0.1)
        second = await c.post(OPTIMIZE, json={"decklist": "1 Island"})
        assert second.status_code == 429
        assert second.json() == {"detail": "a list search is already running", "code": "optimize_running"}
        assert second.headers["retry-after"] == "5"
        assert (await first).status_code == 200
        assert (await c.post(OPTIMIZE, json={"decklist": "1 Island"})).status_code == 200


async def test_optimize_slot_is_released_after_cancel(tmp_path):
    async with _slow_env(tmp_path) as env:
        c, _ = await env.user()
        task = asyncio.create_task(c.post(OPTIMIZE, json={"decklist": DECK}))
        await asyncio.sleep(0.1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert (await c.post(OPTIMIZE, json={"decklist": "1 Island"})).status_code == 200


async def test_stream_and_optimize_share_one_slot_and_release_on_finish_and_cancel(tmp_path):
    async with _slow_env(tmp_path) as env:
        c, _ = await env.user()
        running = asyncio.create_task(c.post(STREAM, json={"decklist": DECK}))
        await asyncio.sleep(0.1)
        blocked = await c.post(OPTIMIZE, json={"decklist": "1 Island"})
        assert blocked.status_code == 429 and blocked.json()["code"] == "optimize_running"
        blocked = await c.post(STREAM, json={"decklist": "1 Island"})
        assert blocked.status_code == 429 and blocked.headers["retry-after"] == "5"
        assert (await running).status_code == 200  # finished: slot released
        assert (await c.post(OPTIMIZE, json={"decklist": "1 Island"})).status_code == 200
        # a stream cancelled mid-run frees the slot (the generator's finally)
        cancelled = asyncio.create_task(c.post(STREAM, json={"decklist": "1 Forest"}))
        await asyncio.sleep(0.1)
        cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)
        await asyncio.sleep(0.1)
        assert (await c.post(OPTIMIZE, json={"decklist": "1 Swamp"})).status_code == 200


async def test_running_slot_refusal_gives_the_attempt_back(tmp_path):
    adapter = StubAdapter("cernyrytir", offers=[make_offer(shop="cernyrytir")], delay_s=0.4)
    async with Env(tmp_path, quota=settings(attempts_per_day=2), adapter=adapter) as env:
        c, _ = await env.user()
        running = asyncio.create_task(c.post(OPTIMIZE, json={"decklist": DECK}))  # attempt 1
        await asyncio.sleep(0.1)
        for path in (OPTIMIZE, STREAM, OPTIMIZE, STREAM):  # retries per Retry-After: 5
            blocked = await c.post(path, json={"decklist": "1 Island"})
            assert blocked.status_code == 429 and blocked.json()["code"] == "optimize_running"
        assert (await running).status_code == 200
        assert (await c.post(OPTIMIZE, json={"decklist": "1 Island"})).status_code == 200  # attempt 2


def test_daily_counter_unhit_gives_one_back():
    from cz_mtg_compare.web.quota import DailyCounter

    counter = DailyCounter()
    day = utc(2026, 12, 1).date()
    counter.hit("a", day, 5)
    counter.hit("a", day, 5)
    counter.unhit("a", day)
    assert counter.used("a", day) == 1
    counter.unhit("a", day)
    counter.unhit("a", day)  # never below zero
    counter.unhit("a", utc(2026, 12, 2).date())  # another day: ignored
    assert counter.used("a", day) == 0


# --- SEC-4: mail ---------------------------------------------------------------


async def test_mail_budget_blocks_signup_and_silences_resets(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("CZ_MTG_MAIL_DAILY_BUDGET", "2")
    async with Env(tmp_path, quota=settings()) as env:
        await env.user("a@example.com", ip="198.51.100.1")  # mail 1
        c = env.client("198.51.100.2")
        assert (await c.post("/v1/auth/password/forgot", json={"email": "a@example.com"})).status_code == 202  # mail 2
        assert len(env.rows(PasswordResetToken.__table__)) == 1
        env.clock.advance(seconds=1)
        c = env.client("198.51.100.3")
        with caplog.at_level(logging.WARNING):
            r = await c.post("/v1/auth/signup", json={"email": "b@example.com", "password": "longpassword"})
        assert r.status_code == 503 and r.json() == {"detail": "signup temporarily unavailable"}
        assert len(env.rows(User.__table__)) == 1  # not created
        with caplog.at_level(logging.WARNING):
            r = await c.post("/v1/auth/password/forgot", json={"email": "a@example.com"})
        assert (r.status_code, r.json()) == (202, {"sent": True})
        assert len(env.rows(PasswordResetToken.__table__)) == 1  # nothing issued
        assert "mail budget exhausted" in caplog.text
        env.clock.advance(days=1)
        r = await c.post("/v1/auth/signup", json={"email": "b@example.com", "password": "longpassword"})
        assert r.status_code == 201


async def test_signup_per_ip_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("CZ_MTG_SIGNUP_PER_IP_PER_DAY", "2")
    async with Env(tmp_path, quota=settings()) as env:
        await env.user("a@example.com", ip="198.51.100.1")
        await env.user("b@example.com", ip="198.51.100.1")
        c = env.client("198.51.100.1")
        r = await c.post("/v1/auth/signup", json={"email": "c@example.com", "password": "longpassword"})
        assert r.status_code == 429 and r.json() == {"detail": "too many signups"}
        assert int(r.headers["retry-after"]) == 14 * 3600  # 10:00 UTC to midnight UTC
        assert len(env.rows(User.__table__)) == 2
        await env.user("d@example.com", ip="198.51.100.2")  # another address is fine
        env.clock.advance(days=1)
        assert (await c.post("/v1/auth/signup", json={"email": "c@example.com", "password": "longpassword"})).status_code == 201


async def test_signup_cap_holds_for_concurrent_signups_and_counts_duplicates(tmp_path, monkeypatch):
    monkeypatch.setenv("CZ_MTG_SIGNUP_PER_IP_PER_DAY", "5")
    async with Env(tmp_path, quota=settings()) as env:
        c = env.client("198.51.100.1")
        responses = await asyncio.gather(
            *(
                c.post("/v1/auth/signup", json={"email": f"u{i}@example.com", "password": "longpassword"})
                for i in range(6)
            )
        )
        assert sorted(r.status_code for r in responses) == [201] * 5 + [429]
        assert len(env.rows(User.__table__)) == 5
        # An attempt refused with 409 (duplicate address) still counts toward the cap.
        c2 = env.client("198.51.100.2")
        for _ in range(5):
            r = await c2.post("/v1/auth/signup", json={"email": "u0@example.com", "password": "longpassword"})
            assert r.status_code == 409
        r = await c2.post("/v1/auth/signup", json={"email": "new@example.com", "password": "longpassword"})
        assert r.status_code == 429


async def test_password_reset_mails_capped_per_account(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        _, uid = await env.user("a@example.com")
        old = env.clock.now - timedelta(hours=2)
        table = PasswordResetToken.__table__
        with env.engine.begin() as conn:
            for i in range(4):
                conn.execute(sqlalchemy.insert(table).values(
                    id=f"t{i}", user_id=uid, token_hash=f"h{i}", created_at=old,
                    expires_at=old + timedelta(hours=1), used_at=old))
        c = env.client("198.51.100.9")
        r = await c.post("/v1/auth/password/forgot", json={"email": "a@example.com"})
        assert (r.status_code, r.json()) == (202, {"sent": True})
        assert len(env.rows(table)) == 5
        with env.engine.begin() as conn:
            conn.execute(sqlalchemy.update(table).values(created_at=sqlalchemy.func.datetime("now", "-3 minutes")))
        r = await c.post("/v1/auth/password/forgot", json={"email": "a@example.com"})
        assert (r.status_code, r.json()) == (202, {"sent": True})
        assert len(env.rows(table)) == 5  # capped: same answer, nothing issued


async def test_maintenance_purges_stale_unverified_accounts(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        _, stale = await env.user("stale@example.com", verified=False, ip="198.51.100.1")
        _, fresh = await env.user("fresh@example.com", verified=False, ip="198.51.100.2")
        _, verified = await env.user("ok@example.com", ip="198.51.100.3")
        _, linked = await env.user("linked@example.com", verified=False, ip="198.51.100.4")
        old = env.clock.now - timedelta(days=8)
        with env.engine.begin() as conn:
            for uid in (stale, verified, linked):
                conn.execute(sqlalchemy.update(User.__table__).where(User.__table__.c.id == uid)
                             .values(created_at=old))
            conn.execute(sqlalchemy.insert(OAuthIdentity.__table__).values(
                id="oi", provider="google", provider_user_id="g1", user_id=linked, email="l@e.com"))
            conn.execute(sqlalchemy.insert(SearchUsage.__table__).values(
                id="su", subject=f"user:{stale}", user_id=stale, day=old.date(), kind="card",
                key="k", label="l", created_at=old))
        await run_maintenance(env.app.state.session_factory, QuotaService(settings(), env.clock))
        remaining = {r.id for r in env.rows(User.__table__)}
        assert remaining == {fresh, verified, linked}
        assert env.rows(Session.__table__, user_id=stale) == []
        assert env.rows(SearchUsage.__table__, user_id=stale) == []


# --- SEC-7: sessions ------------------------------------------------------------


async def test_anonymous_session_ttl_and_cookie_max_age(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        c = env.client()
        r = await c.get("/v1/auth/csrf")
        assert "Max-Age=7200" in r.headers["set-cookie"]
        row = env.rows(Session.__table__)[0]
        ttl = row.expires_at - row.created_at
        assert abs(ttl - timedelta(hours=2)) < timedelta(seconds=5)
        # signup rotates to a full user session (the test env's TTL is 1 hour)
        r = await c.post("/v1/auth/signup", json={"email": "a@example.com", "password": "longpassword"},
                         headers={"X-CSRF-Token": r.json()["csrf_token"]})
        assert r.status_code == 201 and "Max-Age=3600" in r.headers["set-cookie"]
        row = env.rows(Session.__table__)[0]
        assert row.user_id is not None
        assert abs((row.expires_at - row.created_at) - timedelta(hours=1)) < timedelta(seconds=5)


def test_anon_ttl_env(monkeypatch):
    monkeypatch.setenv("CZ_MTG_ANON_SESSION_TTL_SECONDS", "60")
    assert AuthCookieSettings.from_env().anon_session_ttl == timedelta(seconds=60)
    monkeypatch.setenv("CZ_MTG_ANON_SESSION_TTL_SECONDS", "0")
    with pytest.raises(ValueError, match="CZ_MTG_ANON_SESSION_TTL_SECONDS"):
        AuthCookieSettings.from_env()


# --- SEC-12: feedback -----------------------------------------------------------


async def test_feedback_per_sender_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("CZ_MTG_FEEDBACK_PER_SENDER_PER_DAY", "2")
    body = {"category": "bug", "message": "The search page hangs on Lightning Bolt."}
    async with Env(tmp_path, quota=settings()) as env:
        c = env.client("198.51.100.1")
        assert (await c.post("/v1/feedback", json=body)).status_code == 201
        assert (await c.post("/v1/feedback", json=body)).status_code == 201
        r = await c.post("/v1/feedback", json=body)
        assert r.status_code == 429 and int(r.headers["retry-after"]) == 14 * 3600
        assert len(env.rows(Feedback.__table__)) == 2
        assert (await env.client("198.51.100.2").post("/v1/feedback", json=body)).status_code == 201
        user, _ = await env.user("a@example.com", ip="198.51.100.1")  # logged in: own counter
        assert (await user.post("/v1/feedback", json=body)).status_code == 201
        env.clock.advance(days=1)
        assert (await c.post("/v1/feedback", json=body)).status_code == 201


# --- SEC-13: session ids and cookie names ----------------------------------------


async def test_session_id_is_stored_hashed(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        c, _ = await env.user()
        cookie = c.cookies.get("cz_session")
        ids = [r.id for r in env.rows(Session.__table__)]
        assert ids == [hashlib.sha256(cookie.encode()).hexdigest()]
        assert (await c.get("/v1/auth/whoami")).json()["authenticated"] is True
        await c.post("/v1/auth/logout")
        assert env.rows(Session.__table__) == []


def test_host_prefixed_cookie_names_only_for_secure_cookies(monkeypatch):
    for name in ("CZ_MTG_SESSION_COOKIE_NAME", "CZ_MTG_CSRF_COOKIE_NAME", "CZ_MTG_COOKIE_DOMAIN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CZ_MTG_COOKIE_SECURE", "true")
    s = AuthCookieSettings.from_env()
    assert (s.session_cookie, s.csrf_cookie) == ("__Host-cz_session", "__Host-cz_csrf")
    monkeypatch.setenv("CZ_MTG_SESSION_COOKIE_NAME", "custom_s")
    s = AuthCookieSettings.from_env()
    assert (s.session_cookie, s.csrf_cookie) == ("custom_s", "__Host-cz_csrf")
    monkeypatch.delenv("CZ_MTG_SESSION_COOKIE_NAME")
    monkeypatch.setenv("CZ_MTG_COOKIE_SECURE", "false")
    s = AuthCookieSettings.from_env()
    assert (s.session_cookie, s.csrf_cookie) == ("cz_session", "cz_csrf")


def _alembic(url: str, *args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=REPO_ROOT,
        env={**os.environ, "CZ_MTG_DATABASE_URL": url, "PYTHONPATH": str(REPO_ROOT / "src")},
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


def test_migration_hashes_existing_session_ids(tmp_path):
    db = tmp_path / "m.sqlite"
    url = f"sqlite+aiosqlite:///{db}"
    _alembic(url, "upgrade", "0008")
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO sessions (id, csrf_token, created_at, last_seen_at, expires_at) "
        "VALUES ('raw-cookie', 'c', '2026-01-01', '2026-01-01', '2099-01-01')"
    )
    conn.commit()
    conn.close()
    _alembic(url, "upgrade", "head")
    conn = sqlite3.connect(db)
    ids = [r[0] for r in conn.execute("SELECT id FROM sessions")]
    conn.close()
    assert ids == [hashlib.sha256(b"raw-cookie").hexdigest()]
    _alembic(url, "downgrade", "0008")  # no-op downgrade keeps the rows
