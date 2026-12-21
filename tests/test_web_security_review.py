"""Web API controls: cross-site refusal on card routes, the edition length cap,
the per-account login throttle, the process-wide cap on running list searches
and byte-wise token comparison."""
from __future__ import annotations

import asyncio
import re

import pytest
from fastapi.testclient import TestClient

from cz_mtg_compare.db.models import SearchUsage
from cz_mtg_compare.web.quota import (
    MAX_RUNNING_BULK,
    RUN_SLOT_MAX_AGE_S,
    QuotaSettings,
    RunningGuard,
)
from cz_mtg_compare.web.rate_limit import UserWindowLimit

from ._factories import StubAdapter, make_offer
from ._web_env import PASSWORD, Env, _Mailer
from .test_web_oauth_google import SITE_ERROR, _build_app, _RecordingGoogleOAuthClient

SEARCH = "/v1/cards/search"
COMPARE = "/v1/cards/compare"
OPTIMIZE = "/v1/decklists/optimize"
STREAM = "/v1/decklists/optimize/stream"
LOGIN = "/v1/auth/login"
EMAIL = "owner@example.com"


def settings(**kw) -> QuotaSettings:
    return QuotaSettings(enabled=True, hash_secret="test-secret", **kw)


# --- cross-site requests -------------------------------------------------------


@pytest.mark.parametrize("path", [SEARCH, COMPARE])
@pytest.mark.parametrize("site", ["cross-site", "same-site"])
async def test_card_route_refuses_other_sites_without_cost(tmp_path, path, site):
    async with Env(tmp_path) as env:
        r = await env.client().get(path, params={"name": "Card A"}, headers={"Sec-Fetch-Site": site})
        assert r.status_code == 403
        assert r.json() == {"detail": "cross-site request"}
        assert env.rows(SearchUsage.__table__) == []
        assert env.adapter.call_count == 0


@pytest.mark.parametrize("path", [SEARCH, COMPARE])
@pytest.mark.parametrize("headers", [{"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "none"}, {}])
async def test_card_route_serves_own_site_and_headerless_clients(tmp_path, path, headers):
    async with Env(tmp_path) as env:
        r = await env.client().get(path, params={"name": "Card A"}, headers=headers)
        assert r.status_code == 200


# --- edition length ------------------------------------------------------------


async def test_search_edition_is_length_capped(tmp_path):
    async with Env(tmp_path) as env:
        r = await env.client().get(SEARCH, params={"name": "Card A", "edition": "x" * 121})
        assert r.status_code == 422
        assert env.adapter.call_count == 0


# --- login throttle ------------------------------------------------------------


async def _login_client(env: Env, ip: str):
    c = env.client(ip)
    c.headers["X-CSRF-Token"] = (await c.get("/v1/auth/csrf")).json()["csrf_token"]
    return c


async def _login(c, email: str, password: str):
    return await c.post(LOGIN, json={"email": email, "password": password})


@pytest.mark.parametrize("registered", [True, False])
async def test_login_failures_throttle_per_address_without_lockout(tmp_path, registered):
    async with Env(tmp_path) as env:
        if registered:
            await env.user(EMAIL, ip="198.51.100.9")
        first = await _login_client(env, "198.51.100.1")
        for _ in range(10):
            assert (await _login(first, EMAIL, "wrongpassword")).status_code == 401
        assert (await _login(first, EMAIL.upper(), "wrongpassword")).status_code == 401
        r = await _login(first, EMAIL, "wrongpassword")
        assert r.status_code == 429
        assert r.json() == {"detail": "Too many requests"}
        assert int(r.headers["retry-after"]) > 0

        second = await _login_client(env, "198.51.100.2")
        r = await _login(second, EMAIL, PASSWORD)
        if not registered:
            assert r.status_code == 401
            assert (await _login(second, EMAIL, PASSWORD)).status_code == 429
            return
        assert r.status_code == 200
        # A correct password clears the count.
        assert (await _login(first, EMAIL, "wrongpassword")).status_code == 401


async def test_correct_login_gives_the_attempt_back(tmp_path):
    async with Env(tmp_path) as env:
        await env.user(EMAIL, ip="198.51.100.9")
        for _ in range(2):  # the second round is within the owner's 15 minutes
            other = await _login_client(env, "198.51.100.1")
            for _ in range(10):
                assert (await _login(other, EMAIL, "wrongpassword")).status_code == 401
            owner = await _login_client(env, "198.51.100.2")
            assert (await _login(owner, EMAIL, PASSWORD)).status_code == 200


async def test_password_reset_clears_the_login_throttle(tmp_path, monkeypatch):
    mails: list[str] = []

    async def collect(self, *, to, reset_url, lang="cs"):
        mails.append(reset_url)

    monkeypatch.setattr(_Mailer, "send_password_reset_email", collect)
    async with Env(tmp_path) as env:
        await env.user(EMAIL, ip="198.51.100.9")
        owner = await _login_client(env, "198.51.100.1")
        for _ in range(11):
            assert (await _login(owner, EMAIL, "wrongpassword")).status_code == 401
        assert (await _login(owner, EMAIL, PASSWORD)).status_code == 429
        await owner.post("/v1/auth/password/forgot", json={"email": EMAIL})
        token = re.search(r"token=([^&#]+)", mails[0]).group(1)
        r = await owner.post("/v1/auth/password/reset", json={"token": token, "password": "newlongpassword"})
        assert r.status_code == 200
        assert (await _login(owner, EMAIL, "newlongpassword")).status_code == 200


def test_user_window_limit_full_and_forget():
    now = [0.0]
    limit = UserWindowLimit(2, 10, clock=lambda: now[0])
    assert limit.full("a") is False
    limit.hit("a")
    assert limit.full("a") is False
    limit.hit("a")
    assert limit.full("a") is True
    assert limit.full("a") is True  # counts nothing
    now[0] = 10.0
    assert limit.full("a") is False
    limit.hit("a")
    limit.hit("a")
    limit.forget("a")
    limit.forget("unknown")
    assert limit.full("a") is False


# --- running list searches -----------------------------------------------------


async def test_list_searches_are_capped_in_total(tmp_path):
    adapter = StubAdapter("cernyrytir", offers=[make_offer(shop="cernyrytir")], delay_s=0.4)
    async with Env(tmp_path, quota=settings(attempts_per_day=1), adapter=adapter) as env:
        users = [
            (await env.user(f"u{i}@example.com", ip=f"198.51.100.{i + 1}"))[0]
            for i in range(MAX_RUNNING_BULK + 1)
        ]
        *busy, extra = users
        running = [
            asyncio.create_task(c.post(OPTIMIZE, json={"decklist": f"{i + 1} Lightning Bolt"}))
            for i, c in enumerate(busy)
        ]
        await asyncio.sleep(0.15)
        for path in (OPTIMIZE, STREAM):
            r = await extra.post(path, json={"decklist": "1 Island"})
            assert r.status_code == 429
            assert r.json() == {"detail": "too many list searches are running"}
            assert r.headers["retry-after"] == "15"
        for r in await asyncio.gather(*running):
            assert r.status_code == 200
        # The refusals did not use the one attempt of the day.
        assert (await extra.post(OPTIMIZE, json={"decklist": "1 Island"})).status_code == 200


async def test_own_running_search_is_reported_when_the_cap_is_reached(tmp_path):
    adapter = StubAdapter("cernyrytir", offers=[make_offer(shop="cernyrytir")], delay_s=0.4)
    async with Env(tmp_path, quota=settings(), adapter=adapter) as env:
        users = [
            (await env.user(f"u{i}@example.com", ip=f"198.51.100.{i + 1}"))[0]
            for i in range(MAX_RUNNING_BULK)
        ]
        running = [asyncio.create_task(c.post(OPTIMIZE, json={"decklist": "1 Forest"})) for c in users]
        await asyncio.sleep(0.15)
        r = await users[0].post(OPTIMIZE, json={"decklist": "1 Island"})
        assert r.status_code == 429 and r.json()["code"] == "optimize_running"
        await asyncio.gather(*running)


def test_stale_run_slots_free_the_cap():
    now = [0.0]
    guard = RunningGuard(clock=lambda: now[0])
    for i in range(MAX_RUNNING_BULK):
        assert guard.acquire(f"s{i}") is not None
    assert guard.acquire("next") is None
    assert guard.holds("s0") and not guard.holds("next")
    now[0] = RUN_SLOT_MAX_AGE_S
    assert guard.acquire("next") is not None
    assert not guard.holds("s0")


# --- non-ASCII tokens ----------------------------------------------------------


async def test_non_ascii_csrf_header_is_403(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        r = await c.post(
            "/v1/auth/logout", headers={"X-CSRF-Token": "é".encode("latin-1")}
        )
        assert r.status_code == 403


def test_non_ascii_oauth_state_is_a_failed_sign_in(tmp_path):
    stub = _RecordingGoogleOAuthClient()
    app, *_ = _build_app(tmp_path, oauth_client=stub)
    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/oauth/google/start")
        r = client.get("/v1/auth/oauth/google/callback?code=x&state=%C3%A9")
    assert r.status_code == 303
    assert r.headers["location"] == SITE_ERROR + "failed"
    assert stub.exchange_calls == []
