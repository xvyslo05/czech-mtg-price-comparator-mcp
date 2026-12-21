"""Fixes from the web review: decklist name length, cap order, backoff,
card-route limits, lifespan, run slot, mail cap, 500 headers, no-store."""
from __future__ import annotations

import contextlib
import json

import httpx
import pytest
import respx

from cz_mtg_compare import http_client
from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.decklist import parse_decklist
from cz_mtg_compare.models import MAX_NAME_LENGTH
from cz_mtg_compare.scryfall import ScryfallClient
from cz_mtg_compare.service import CardCompareService
from cz_mtg_compare.web.quota import QuotaService, QuotaSettings

from ._factories import StubAdapter, make_offer
from ._web_env import Env

CHECK = "/v1/decklists/check"
OPTIMIZE = "/v1/decklists/optimize"
STREAM = "/v1/decklists/optimize/stream"
COLLECTION = "https://api.scryfall.com/cards/collection"
NAMED = "https://api.scryfall.com/cards/named"
LONG = "x" * (MAX_NAME_LENGTH + 1)


def settings(**kw) -> QuotaSettings:
    return QuotaSettings(enabled=True, hash_secret="test-secret", **kw)


@pytest.fixture(autouse=True)
def _no_scryfall_throttle(monkeypatch):
    monkeypatch.setattr("cz_mtg_compare.scryfall.MIN_REQUEST_INTERVAL_S", 0)


# --- B1: a name over the SearchQuery limit is a parse error ---------------------


def test_parser_rejects_names_over_the_search_limit():
    ok = "y" * MAX_NAME_LENGTH
    res = parse_decklist(f"1 {ok}\n2 {LONG}\nSol Ring x2, {LONG}")
    assert [e.name for e in res.entries] == [ok, "Sol Ring"]
    assert res.errors == ["line 2: name too long", "line 3: name too long"]
    assert res.total_cards == 3


async def test_plain_and_stream_optimize_skip_the_long_name(tmp_path):
    shop = StubAdapter("cernyrytir", table={"Lightning Bolt": [make_offer(shop="cernyrytir", name="Lightning Bolt")]})
    deck = f"4 Lightning Bolt\n1 {LONG}"
    async with Env(tmp_path, quota=settings(), adapter=shop) as env:
        free, _ = await env.user()
        r = await free.post(OPTIMIZE, json={"decklist": deck})
        assert r.status_code == 200, r.text
        assert [p["name"] for p in r.json()["picks"]] == ["Lightning Bolt"]
        r = await free.post(STREAM, json={"decklist": deck})
        evs = [json.loads(line) for line in r.text.splitlines() if line]
        assert evs[0]["cards"] == ["Lightning Bolt"]
        assert evs[-1]["event"] == "result"


async def test_check_lists_the_long_name_as_unparsed(tmp_path):
    async with Env(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        with respx.mock(assert_all_called=False) as mock:
            mock.post(COLLECTION).mock(return_value=httpx.Response(200, json={"data": [], "not_found": []}))
            r = await free.post(CHECK, json={"decklist": f"1 {LONG}"})
        assert r.status_code == 200
        assert r.json() == {"entries": [], "unparsed": ["line 1: name too long"]}


# --- B4/W13: the unique-card cap is checked before the quota gate -----------------


async def test_plain_optimize_cap_refusal_spends_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("CZ_MTG_MAX_UNIQUE_CARDS", "1")
    calls: list[str] = []
    orig = QuotaService.gate

    async def spy(self, *a, **k):
        calls.append("gate")
        return await orig(self, *a, **k)

    monkeypatch.setattr(QuotaService, "gate", spy)
    async with Env(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        r = await free.post(OPTIMIZE, json={"decklist": "1 Sol Ring\n1 Island"})
        assert r.status_code == 400
        assert "exceeds the 1-card search limit" in r.json()["detail"]
        assert calls == []


# --- B7: a disabled quota asks deny_bulk once --------------------------------------


@pytest.mark.parametrize("path", [CHECK, STREAM])
async def test_disabled_quota_denies_bulk_once(tmp_path, monkeypatch, path):
    calls: list[int] = []
    orig = QuotaService.deny_bulk

    async def spy(self, request):
        calls.append(1)
        return await orig(self, request)

    monkeypatch.setattr(QuotaService, "deny_bulk", spy)
    async with Env(tmp_path, quota=QuotaSettings(enabled=False)) as env:
        user, _ = await env.user()
        assert (await user.post(path, json={"decklist": "1 Sol Ring"})).status_code == 200
        assert len(calls) == 1
        calls.clear()
        anon = env.client("198.51.100.7")
        assert (await anon.post(path, json={"decklist": "1 Sol Ring"})).status_code == 401
        assert len(calls) == 1


# --- B8: the check route honours the Scryfall backoff ------------------------------


def _check_env(tmp_path, **kw) -> Env:
    service = CardCompareService(
        aggregator=Aggregator(adapters=[StubAdapter("cernyrytir", offers=[])]),
        scryfall=ScryfallClient(cache_dir=tmp_path / "scryfall"),
    )
    return Env(tmp_path, service=service, quota=settings(), **kw)


def _unverified(*names: str) -> list[dict]:
    return [{"name": n, "count": 1, "status": "ok", "card": n, "confident": None} for n in names]


async def test_check_in_backoff_does_not_call_scryfall(tmp_path):
    async with _check_env(tmp_path) as env:
        free, _ = await env.user()
        env.service.start_scryfall_backoff()
        with respx.mock(assert_all_called=False) as mock:
            route = mock.post(COLLECTION).respond(200, json={"data": [], "not_found": []})
            r = await free.post(CHECK, json={"decklist": "1 Sol Ring\n1 Island"})
        assert r.status_code == 200
        assert r.json()["entries"] == _unverified("Sol Ring", "Island")
        assert route.call_count == 0


async def test_check_failure_starts_backoff_and_fails_open(tmp_path):
    async with _check_env(tmp_path) as env:
        free, _ = await env.user()
        assert not env.service.scryfall_backing_off()
        with respx.mock() as mock:
            mock.post(COLLECTION).mock(side_effect=httpx.ConnectError("down"))
            r = await free.post(CHECK, json={"decklist": "1 Sol Ring"})
        assert (r.status_code, r.json()["entries"]) == (200, _unverified("Sol Ring"))
        assert env.service.scryfall_backing_off()


async def test_check_per_name_failure_fails_open(tmp_path):
    async with _check_env(tmp_path) as env:
        free, _ = await env.user()
        with respx.mock() as mock:
            mock.post(COLLECTION).respond(200, json={"data": [], "not_found": [{"name": "Sol Ring"}]})
            mock.get(NAMED).mock(side_effect=httpx.ConnectError("down"))
            r = await free.post(CHECK, json={"decklist": "1 Sol Ring"})
        assert (r.status_code, r.json()["entries"]) == (200, _unverified("Sol Ring"))
        assert env.service.scryfall_backing_off()


# --- W11/C1 and W12/R6: card routes ------------------------------------------------


@pytest.mark.parametrize("path", ["/v1/cards/search", "/v1/cards/lookup", "/v1/cards/prints"])
async def test_card_routes_limit_names_to_the_search_limit(tmp_path, path):
    async with Env(tmp_path, quota=QuotaSettings(enabled=False)) as env:
        c = env.client()
        assert (await c.get(path, params={"name": LONG})).status_code == 422


class _FailingScryfall:
    def __init__(self) -> None:
        self.calls = 0

    def exact_cached(self, names):
        return {}  # nothing on disk: during the backoff the lookup answers 502

    def cached(self, name):
        return None

    async def resolve(self, name, *, exact=False):
        self.calls += 1
        raise httpx.ConnectError("secret host down")


async def test_lookup_maps_scryfall_errors_to_502_and_backs_off(tmp_path):
    scryfall = _FailingScryfall()
    service = CardCompareService(aggregator=Aggregator(adapters=[StubAdapter("cernyrytir", offers=[])]), scryfall=scryfall)
    async with Env(tmp_path, service=service, quota=QuotaSettings(enabled=False)) as env:
        c = env.client()
        r = await c.get("/v1/cards/lookup", params={"name": "Sol Ring"})
        assert (r.status_code, r.json()) == (502, {"detail": "Lookup unavailable"})
        assert "secret" not in r.text
        assert service.scryfall_backing_off()
        r = await c.get("/v1/cards/lookup", params={"name": "Sol Ring"})
        assert r.status_code == 502
        assert scryfall.calls == 1


# --- C8: the lifespan closes the shared HTTP client ---------------------------------


async def test_lifespan_closes_the_http_client(tmp_path, monkeypatch):
    closed: list[int] = []

    async def fake_close() -> None:
        closed.append(1)

    monkeypatch.setattr(http_client, "close_client", fake_close)
    async with Env(tmp_path):
        assert closed == []
    assert closed == [1]


# --- R18: the run slot is released when the stream never starts ----------------------


async def _raw_stream_post(env: Env, client: httpx.AsyncClient, *, spec: str, fail_send: bool) -> None:
    """POST the stream route with a client that is already gone."""
    body = json.dumps({"decklist": "1 Sol Ring"}).encode()
    cookie = "; ".join(f"{k}={v}" for k, v in client.cookies.items())
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": spec}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": STREAM, "raw_path": STREAM.encode(),
        "query_string": b"", "root_path": "", "client": ("203.0.113.5", 4000), "server": ("test", 80),
        "headers": [
            (b"host", b"test"), (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()), (b"cookie", cookie.encode()),
            (b"x-csrf-token", client.headers["X-CSRF-Token"].encode()),
        ],
    }
    sent_body = False

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        if fail_send and message["type"] == "http.response.start":
            raise OSError("client gone")

    with contextlib.suppress(Exception):  # the dropped connection surfaces as an error
        await env.app(scope, receive, send)


@pytest.mark.parametrize(("spec", "fail_send"), [("2.0", False), ("2.4", True)])
async def test_stream_run_slot_is_released_when_the_client_leaves_early(tmp_path, spec, fail_send):
    async with Env(tmp_path, quota=settings()) as env:
        free, _ = await env.user()
        await _raw_stream_post(env, free, spec=spec, fail_send=fail_send)
        r = await free.post(STREAM, json={"decklist": "1 Sol Ring"})
        assert r.status_code == 200, r.text


# --- R21: a refused mail budget gives the per-address slot back -----------------------


async def test_verify_request_with_spent_budget_keeps_the_address_slot(tmp_path, monkeypatch):
    monkeypatch.setenv("CZ_MTG_MAIL_DAILY_BUDGET", "1")  # the signup mail spends it
    monkeypatch.setattr("cz_mtg_compare.web.app.may_send_verification", _always_true)
    async with Env(tmp_path, quota=settings()) as env:
        c, _ = await env.user(verified=False)
        slots = lambda: sum(len(v) for v in env.app.state.mail_cap._sent.values())  # noqa: E731
        before = slots()
        assert before == 1
        r = await c.post("/v1/auth/verify/request")
        assert (r.status_code, r.json()) == (202, {"sent": True})
        assert slots() == before


async def _always_true(db, user) -> bool:
    return True


# --- R23: an unhandled exception is a 500 with the security headers --------------------


async def test_unhandled_exception_is_a_500_with_security_headers(tmp_path, caplog):
    async with Env(tmp_path) as env:
        @env.app.get("/v1/boom")
        async def boom():
            raise RuntimeError("secret detail")

        with caplog.at_level("ERROR"):
            r = await env.client().get("/v1/boom")
        assert (r.status_code, r.json()) == (500, {"detail": "internal error"})
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY"
        assert "RuntimeError" in caplog.text and "secret detail" not in caplog.text


# --- R24: no-store on billing, feedback and config -------------------------------------


@pytest.mark.parametrize("path", ["/v1/billing/plans", "/v1/billing/subscription", "/v1/feedback", "/v1/config"])
async def test_per_caller_routes_are_no_store(tmp_path, path):
    async with Env(tmp_path) as env:
        r = await env.client().get(path)
        assert r.headers["cache-control"] == "no-store", (path, r.status_code)


# --- R25: forgot-password does no database work before the response ---------------------


@pytest.mark.parametrize("known", [True, False])
async def test_forgot_password_does_its_work_after_the_response(tmp_path, monkeypatch, known):
    events: list[str] = []
    import cz_mtg_compare.web.app as web_app

    for name in ("has_recent_token", "reset_limit_reached", "issue_reset_token"):
        monkeypatch.setattr(web_app, name, _spy(events, name, getattr(web_app, name)))

    async with Env(tmp_path, quota=settings()) as env:
        await env.user("known@example.com")
        events.clear()

        async def app(scope, receive, send):
            async def tracking(message):
                if message["type"] == "http.response.start":
                    events.append("response")
                await send(message)

            await env.app(scope, receive, tracking)

        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        try:
            email = "known@example.com" if known else "nobody@example.com"
            r = await client.post("/v1/auth/password/forgot", json={"email": email})
        finally:
            await client.aclose()
        assert (r.status_code, r.json()) == (202, {"sent": True})
        assert events[0] == "response"
        assert ("issue_reset_token" in events) is known


def _spy(events: list[str], name: str, fn):
    async def wrapper(*a, **k):
        events.append(name)
        return await fn(*a, **k)

    return wrapper


async def test_lookup_while_backing_off_serves_a_stale_cache_file(tmp_path):
    import json
    import os
    import time

    client = ScryfallClient(cache_dir=tmp_path / "scryfall")
    path = client._cache_path("exact", "Sol Ring")
    path.write_text(json.dumps({"name": "Sol Ring", "set": "c21"}), encoding="utf-8")
    old = time.time() - 400 * 24 * 3600
    os.utime(path, (old, old))
    service = CardCompareService(aggregator=Aggregator(adapters=[StubAdapter("cernyrytir", offers=[])]), scryfall=client)
    async with Env(tmp_path, service=service, quota=QuotaSettings(enabled=False)) as env:
        service._scryfall_down_until = time.monotonic() + 60
        r = await env.client().get("/v1/cards/lookup", params={"name": "Sol Ring"})
        assert r.status_code == 200 and r.json()["name"] == "Sol Ring"
