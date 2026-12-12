"""Backend hardening: body cap, 422 without echo, security headers, docs off in
production, startup guard extensions, meta rate bucket, capabilities, JWKS cache."""
from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest
from fastapi.responses import StreamingResponse
from joserfc.jwk import RSAKey
from starlette.responses import PlainTextResponse

from cz_mtg_compare.db.config import DatabaseSettings
from cz_mtg_compare.web.app import create_app
from cz_mtg_compare.web.auth_config import AuthCookieSettings
from cz_mtg_compare.web.hardening import (
    BodySizeLimitMiddleware,
    SecurityHeadersMiddleware,
    max_body_bytes_from_env,
)
from cz_mtg_compare.web.oauth_config import GoogleOAuthSettings
from cz_mtg_compare.web.oauth_google import (
    JWKS_TTL_SECONDS,
    AuthlibGoogleOAuthClient,
    OAuthExchangeError,
)
from cz_mtg_compare.web.rate_limit import RateLimitMiddleware, RateLimitSettings

from ._web_env import Env


def _client(app, ip="203.0.113.5"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(ip, 1)), base_url="http://t")


# --- body cap ---------------------------------------------------------------


async def _echo_len(scope, receive, send):
    total = 0
    while True:
        message = await receive()
        total += len(message.get("body", b""))
        if not message.get("more_body"):
            break
    await PlainTextResponse(str(total))(scope, receive, send)


async def test_body_cap_content_length_rejected_before_reading():
    reads = 0

    async def app(scope, receive, send):
        nonlocal reads
        reads += 1
        await _echo_len(scope, receive, send)

    async with _client(BodySizeLimitMiddleware(app, max_bytes=10)) as c:
        r = await c.post("/x", content=b"x" * 11)
    assert r.status_code == 413
    assert r.json() == {"detail": "request too large"}
    assert reads == 0


async def test_body_cap_chunked_rejected_while_streaming():
    async def chunks():
        for _ in range(5):
            yield b"abcd"

    async with _client(BodySizeLimitMiddleware(_echo_len, max_bytes=10)) as c:
        r = await c.post("/x", content=chunks())  # no Content-Length: chunked
    assert r.status_code == 413
    assert r.json() == {"detail": "request too large"}


async def test_body_cap_passes_normal_request_and_exact_limit():
    async with _client(BodySizeLimitMiddleware(_echo_len, max_bytes=10)) as c:
        assert (await c.post("/x", content=b"x" * 10)).text == "10"
        assert (await c.get("/x")).text == "0"


async def test_body_cap_does_not_touch_response_bodies():
    async def app(scope, receive, send):
        async def gen():
            for i in range(3):
                yield f"line{i}\n".encode() * 100
        await StreamingResponse(gen(), media_type="application/x-ndjson")(scope, receive, send)

    async with _client(BodySizeLimitMiddleware(app, max_bytes=10)) as c:
        r = await c.get("/x")
    assert r.status_code == 200 and len(r.content) == 3 * len(b"line0\n" * 100)


def test_max_body_bytes_env(monkeypatch):
    monkeypatch.delenv("CZ_MTG_MAX_BODY_BYTES", raising=False)
    assert max_body_bytes_from_env() == 524288
    monkeypatch.setenv("CZ_MTG_MAX_BODY_BYTES", "1000")
    assert max_body_bytes_from_env() == 1000
    for bad in ("0", "-1", "abc"):
        monkeypatch.setenv("CZ_MTG_MAX_BODY_BYTES", bad)
        with pytest.raises(ValueError, match="CZ_MTG_MAX_BODY_BYTES"):
            max_body_bytes_from_env()


async def test_app_rejects_oversized_body_with_413_and_headers(tmp_path, monkeypatch):
    monkeypatch.setenv("CZ_MTG_MAX_BODY_BYTES", "2000")
    async with Env(tmp_path) as env:
        r = await env.client().post("/v1/auth/login", content=b"x" * 5000,
                                    headers={"Content-Type": "application/json"})
        assert r.status_code == 413
        assert r.json() == {"detail": "request too large"}
        assert r.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("path", ["/v1/auth/login", "/v1/decklists/check"])
async def test_app_rejects_oversized_chunked_body_with_413(tmp_path, monkeypatch, path):
    monkeypatch.setenv("CZ_MTG_MAX_BODY_BYTES", "2000")

    async def chunks():
        for _ in range(5):
            yield b"x" * 1000

    async with Env(tmp_path) as env:
        r = await env.client().post(path, content=chunks(), headers={"Content-Type": "application/json"})
        assert r.status_code == 413
        assert r.json() == {"detail": "request too large"}


# --- 422 without echo -------------------------------------------------------


@pytest.mark.parametrize("path", ["/v1/auth/login", "/v1/auth/signup"])
async def test_422_does_not_echo_password(tmp_path, path):
    secret = "S3cr3t-" + "p" * 5000
    async with Env(tmp_path) as env:
        r = await env.client().post(path, json={"email": "not-an-email", "password": secret})
        assert r.status_code == 422
        assert secret not in r.text
        detail = r.json()["detail"]
        assert detail and all(set(e) == {"loc", "msg", "type"} for e in detail)
        assert ["body", "email"] in [e["loc"] for e in detail]


# --- security headers -------------------------------------------------------


async def test_security_headers_and_cache_control_rules():
    async def app(scope, receive, send):
        await PlainTextResponse("ok")(scope, receive, send)

    async with _client(SecurityHeadersMiddleware(app)) as c:
        for path in ("/v1/cards/compare", "/v1/cards/search", "/v1/quota", "/v1/auth/me",
                     "/v1/account/searches", "/v1/decklists/check", "/v1/config"):
            r = await c.get(path)
            assert r.headers["cache-control"] == "no-store", path
            assert r.headers["x-content-type-options"] == "nosniff"
        for path in ("/v1/health", "/v1/cards/lookup", "/other"):
            r = await c.get(path)
            assert "cache-control" not in r.headers, path
            assert r.headers["x-content-type-options"] == "nosniff"
            assert r.headers["x-frame-options"] == "DENY"
            assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"


async def test_route_set_cache_control_is_kept():
    async def app(scope, receive, send):
        await PlainTextResponse("ok", headers={"Cache-Control": "private, max-age=60"})(scope, receive, send)

    async with _client(SecurityHeadersMiddleware(app)) as c:
        assert (await c.get("/v1/quota")).headers["cache-control"] == "private, max-age=60"


async def test_security_headers_do_not_buffer_streams():
    state = {"first_seen_by_client": False}

    async def app(scope, receive, send):
        async def gen():
            yield b"first\n"
            assert state["first_seen_by_client"], "first chunk must reach the client before the next is produced"
            yield b"second\n"
        await StreamingResponse(gen(), media_type="application/x-ndjson")(scope, receive, send)

    sent: list[dict] = []

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("body") == b"first\n":
            state["first_seen_by_client"] = True

    requested = False

    async def receive():
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()  # no disconnect: block like a live connection

    scope = {"type": "http", "method": "POST", "path": "/v1/decklists/optimize/stream",
             "headers": [], "query_string": b""}
    await SecurityHeadersMiddleware(app)(scope, receive, send)
    assert (b"cache-control", b"no-store") in sent[0]["headers"]
    assert [m.get("body") for m in sent[1:3]] == [b"first\n", b"second\n"]


async def test_full_app_sets_headers_on_health_and_errors(tmp_path):
    async with Env(tmp_path) as env:
        c = env.client()
        for r in (await c.get("/v1/health"), await c.get("/v1/nope")):
            assert r.headers["x-frame-options"] == "DENY"
            assert r.headers["x-content-type-options"] == "nosniff"
        assert (await c.get("/v1/quota")).headers["cache-control"] == "no-store"


# --- docs off in production ---------------------------------------------------

PROD = {
    "CZ_MTG_PUBLIC_BASE_URL": "https://cardtutor.example",
    "CZ_MTG_DATABASE_URL": "sqlite+aiosqlite:////var/lib/cardtutor/app.db",
    "CZ_MTG_SMTP_HOST": "smtp.example",
    "CZ_MTG_SMTP_FROM": "noreply@cardtutor.example",
    "CZ_MTG_QUOTA_ENABLED": "true",
    "CZ_MTG_QUOTA_HASH_SECRET": "s3cret",
    "CZ_MTG_COOKIE_SECURE": "true",
}


def _prod(monkeypatch, **override):
    for name in ("CZ_MTG_TRUSTED_PROXIES", "CZ_MTG_COOKIE_SAMESITE", "CZ_MTG_DATABASE_ECHO"):
        monkeypatch.delenv(name, raising=False)
    for k, v in {**PROD, **override}.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)


async def test_docs_disabled_in_production_only(monkeypatch):
    _prod(monkeypatch)
    app = create_app()
    assert (app.docs_url, app.redoc_url, app.openapi_url) == (None, None, None)
    async with _client(app) as c:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert (await c.get(path)).status_code == 404
    monkeypatch.setenv("CZ_MTG_PUBLIC_BASE_URL", "http://localhost:8080")
    assert create_app().openapi_url == "/openapi.json"


# --- startup guard -----------------------------------------------------------


@pytest.mark.parametrize(
    "override, needle",
    [
        ({"CZ_MTG_RISHADA_USER": "me"}, "CZ_MTG_RISHADA_USER"),
        ({"CZ_MTG_NAJADA_PASS": "pw"}, "CZ_MTG_NAJADA_PASS"),
        ({"CZ_MTG_CARDMARKET_PASSWORD": "pw"}, "CZ_MTG_CARDMARKET_PASSWORD"),
        ({"MKM_APP_TOKEN": "t"}, "MKM_APP_TOKEN"),
        ({"CZ_MTG_QUOTA_ENABLED": "false"}, "CZ_MTG_QUOTA_ENABLED"),
        ({"CZ_MTG_PUBLIC_BASE_URL": "http://cardtutor.example"}, "CZ_MTG_PUBLIC_BASE_URL must be https"),
        ({"CZ_MTG_TRUSTED_PROXIES": "*"}, "CZ_MTG_TRUSTED_PROXIES"),
        ({"CZ_MTG_TRUSTED_PROXIES": "0.0.0.0/0"}, "CZ_MTG_TRUSTED_PROXIES"),
        ({"CZ_MTG_TRUSTED_PROXIES": "::/0"}, "CZ_MTG_TRUSTED_PROXIES"),
        ({"CZ_MTG_TRUSTED_PROXIES": "127.0.0.1, 0.0.0.0/0"}, "CZ_MTG_TRUSTED_PROXIES"),
        ({"CZ_MTG_TRUSTED_PROXIES": "127.0.0.1,*"}, "CZ_MTG_TRUSTED_PROXIES"),
        ({"CZ_MTG_COOKIE_SAMESITE": "None"}, "CZ_MTG_COOKIE_SAMESITE"),
        ({"CZ_MTG_DATABASE_ECHO": "true"}, "CZ_MTG_DATABASE_ECHO"),
    ],
)
def test_guard_refuses_dangerous_setting(monkeypatch, override, needle):
    _prod(monkeypatch, **override)
    with pytest.raises(RuntimeError, match=needle):
        create_app()


@pytest.mark.parametrize("proxies", ["127.0.0.1", "10.0.0.0/8, 127.0.0.1", "::1,fd00::/8"])
def test_guard_accepts_named_proxy_networks(monkeypatch, proxies):
    _prod(monkeypatch, CZ_MTG_TRUSTED_PROXIES=proxies)
    create_app()


def test_guard_names_all_new_problems_in_one_error(monkeypatch):
    _prod(monkeypatch, CZ_MTG_RISHADA_USER="hunter2", MKM_APP_SECRET="s", CZ_MTG_TRUSTED_PROXIES="*",
          CZ_MTG_COOKIE_SAMESITE="none", CZ_MTG_DATABASE_ECHO="1")
    with pytest.raises(RuntimeError) as exc:
        create_app()
    msg = str(exc.value)
    for name in ("CZ_MTG_RISHADA_USER", "MKM_APP_SECRET", "CZ_MTG_TRUSTED_PROXIES",
                 "CZ_MTG_COOKIE_SAMESITE", "CZ_MTG_DATABASE_ECHO"):
        assert name in msg
    assert "hunter2" not in msg


def test_guard_ignores_empty_shop_vars_and_safe_values(monkeypatch):
    _prod(monkeypatch, CZ_MTG_RISHADA_USER="", MKM_APP_TOKEN="  ", CZ_MTG_TRUSTED_PROXIES="127.0.0.1",
          CZ_MTG_COOKIE_SAMESITE="strict", CZ_MTG_DATABASE_ECHO="false",
          MKM_EUR_TO_CZK="24.7", MKM_API_BASE="https://api.cardmarket.com/ws/v2.0/output.json")
    create_app()


def test_guard_dev_ignores_shop_credentials(monkeypatch):
    monkeypatch.setenv("CZ_MTG_RISHADA_USER", "me")
    monkeypatch.setenv("MKM_APP_TOKEN", "t")
    create_app()


# --- app refuses without public base url ---------------------------------------


@pytest.mark.parametrize("value", [None, "", "   "])
def test_create_app_refuses_blank_public_base_url(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("CZ_MTG_PUBLIC_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("CZ_MTG_PUBLIC_BASE_URL", value)
    with pytest.raises(RuntimeError, match="CZ_MTG_PUBLIC_BASE_URL is not set"):
        create_app()


def test_create_app_with_injected_settings_needs_no_base_url(monkeypatch, tmp_path):
    monkeypatch.delenv("CZ_MTG_PUBLIC_BASE_URL", raising=False)
    create_app(db_settings=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/x.db"),
               auth_settings=AuthCookieSettings(secure=False))


# --- capabilities --------------------------------------------------------------


async def test_capabilities_hide_credentials_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("CZ_MTG_CERNYRYTIR_USER", "u")
    monkeypatch.setenv("CZ_MTG_CERNYRYTIR_PASS", "p")
    async with Env(tmp_path) as env:
        r = await env.client().get("/v1/shops/capabilities")
        assert r.status_code == 200
        body = r.json()
        assert body and all("credentials_configured" not in e for e in body)
        assert {"shop", "supports_login", "supports_cart", "supports_watchlist"} <= set(body[0])


# --- meta rate bucket -----------------------------------------------------------


class _Clock:
    now = 100.0

    def __call__(self):
        return self.now


async def test_meta_bucket_limits_listed_paths_only():
    async def app(scope, receive, send):
        await PlainTextResponse("ok")(scope, receive, send)

    settings = RateLimitSettings(search_per_minute=50, auth_per_minute=50,
                                 optimize_per_minute=50, meta_per_minute=2)
    mw = RateLimitMiddleware(app, settings=settings, clock=_Clock())
    paths = ["/v1/quota", "/v1/auth/me", "/v1/auth/whoami", "/v1/account/searches",
             "/v1/config", "/v1/shops", "/v1/shops/catalog", "/v1/shops/capabilities"]
    async with _client(mw) as c:
        assert (await c.get(paths[0])).status_code == 200
        assert (await c.get(paths[1])).status_code == 200
        for p in paths:
            assert (await c.get(p)).status_code == 429, p
        for _ in range(5):
            assert (await c.get("/v1/health")).status_code == 200
        assert (await c.get("/v1/cards/search")).status_code == 200
    async with _client(mw, ip="198.51.100.9") as other:
        assert (await other.get("/v1/config")).status_code == 200


def test_meta_bucket_settings(monkeypatch):
    monkeypatch.delenv("CZ_MTG_RATE_META_PER_MINUTE", raising=False)
    assert RateLimitSettings.from_env().meta_per_minute == 120
    monkeypatch.setenv("CZ_MTG_RATE_META_PER_MINUTE", "7")
    assert RateLimitSettings.from_env().meta_per_minute == 7
    monkeypatch.setenv("CZ_MTG_RATE_META_PER_MINUTE", "0")
    with pytest.raises(ValueError, match="CZ_MTG_RATE_META_PER_MINUTE"):
        RateLimitSettings.from_env()


# --- JWKS cache ----------------------------------------------------------------


class _FakeResp:
    def __init__(self, kids):
        self._kids = kids

    def raise_for_status(self):
        pass

    def json(self):
        return {"keys": [RSAKey.generate_key(2048, {"kid": k, "use": "sig", "alg": "RS256"}).as_dict(private=False)
                         for k in self._kids]}


class _FakeHttp:
    def __init__(self, *kid_sets):
        self.kid_sets = list(kid_sets)
        self.calls = 0

    async def get(self, url):
        kids = self.kid_sets[min(self.calls, len(self.kid_sets) - 1)]
        self.calls += 1
        return _FakeResp(kids)


def _token(kid):
    def enc(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    return f"{enc({'alg': 'RS256', 'kid': kid})}.{enc({'sub': 'x'})}.sig"


def _client_with(http, clock):
    settings = GoogleOAuthSettings(client_id="cid", client_secret="sec",
                                   redirect_uri="http://localhost:8080/cb")
    return AuthlibGoogleOAuthClient(settings, http=http, clock=clock)


async def _validate(client, kid):
    with pytest.raises(OAuthExchangeError, match="id_token validation failed"):
        await client._validate_id_token(_token(kid))  # noqa: SLF001


async def test_jwks_cached_for_an_hour_then_refetched():
    http, clock = _FakeHttp(["a"]), _Clock()
    client = _client_with(http, clock)
    await _validate(client, "a")
    await _validate(client, "a")
    assert http.calls == 1
    clock.now += JWKS_TTL_SECONDS - 1
    await _validate(client, "a")
    assert http.calls == 1
    clock.now += 2
    await _validate(client, "a")
    assert http.calls == 2


async def test_unknown_kid_refetches_once_per_validation():
    http, clock = _FakeHttp(["a"], ["a", "b"]), _Clock()
    client = _client_with(http, clock)
    await _validate(client, "a")
    assert http.calls == 1
    await _validate(client, "b")  # rotated: cached set lacks b -> one refetch
    assert http.calls == 2
    await _validate(client, "b")  # now cached
    assert http.calls == 2
    await _validate(client, "zzz")  # still unknown: exactly one refetch, no loop
    assert http.calls == 3


async def test_first_fetch_does_not_refetch_for_unknown_kid():
    http = _FakeHttp(["a"])
    await _validate(_client_with(http, _Clock()), "zzz")
    assert http.calls == 1


async def test_jwks_fetch_failure_is_oauth_error():
    class Boom:
        async def get(self, url):
            raise httpx.ConnectError("down")

    with pytest.raises(OAuthExchangeError, match="could not load Google JWKS"):
        await _client_with(Boom(), _Clock())._validate_id_token(_token("a"))  # noqa: SLF001


def test_web_entry_point_hides_server_header(monkeypatch):
    import sys
    from unittest.mock import patch

    from cz_mtg_compare.web.main import main

    monkeypatch.setattr(sys, "argv", ["cz-mtg-compare-web"])
    with patch("uvicorn.run") as run:
        main()
    assert run.call_args.kwargs["server_header"] is False
