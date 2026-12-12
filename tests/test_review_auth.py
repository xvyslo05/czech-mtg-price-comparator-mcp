"""Review fixes for sessions, OAuth, passwords, rate limits and the database."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from joserfc import jwt
from joserfc.jwk import RSAKey
from starlette.responses import PlainTextResponse

from cz_mtg_compare.db.config import DatabaseSettings
from cz_mtg_compare.db.engine import (
    create_engine_from_settings,
    session_factory_from_engine,
)
from cz_mtg_compare.db.models import Base, OAuthIdentity, User
from cz_mtg_compare.db.models import Session as SessionRow
from cz_mtg_compare.web import passwords
from cz_mtg_compare.web.auth_config import AuthCookieSettings
from cz_mtg_compare.web.middleware import SessionLoaderMiddleware
from cz_mtg_compare.web.oauth_config import GoogleOAuthSettings
from cz_mtg_compare.web.oauth_google import (
    AuthlibGoogleOAuthClient,
    OAuthExchangeError,
    has_provider_identity,
)
from cz_mtg_compare.web.rate_limit import RateLimitMiddleware, RateLimitSettings
from cz_mtg_compare.web.sessions import hash_session_id


@pytest.fixture
async def factory(tmp_path):
    engine = create_engine_from_settings(
        DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path / 'r.sqlite'}")
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield session_factory_from_engine(engine)
    await engine.dispose()


# --- R17 ---------------------------------------------------------------


async def test_expired_session_row_is_deleted_by_a_request(factory):
    raw = "expired-cookie"
    now = datetime.now(UTC)
    async with factory() as db:
        db.add(SessionRow(
            id=hash_session_id(raw), csrf_token="c", created_at=now - timedelta(days=2),
            last_seen_at=now - timedelta(days=2), expires_at=now - timedelta(days=1),
        ))
        await db.commit()

    seen = {}

    async def inner(scope, receive, send):
        seen["session"] = scope["state"]["session"]
        await PlainTextResponse("ok")(scope, receive, send)

    settings = AuthCookieSettings(secure=False)
    app = SessionLoaderMiddleware(inner, settings)

    class _App:  # request.app.state.session_factory
        class state:
            session_factory = factory

    async def asgi(scope, receive, send):
        scope["app"] = _App
        await app(scope, receive, send)

    transport = httpx.ASGITransport(app=asgi)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.get("/", cookies={settings.session_cookie: raw})
    assert r.status_code == 200
    assert seen["session"] is None
    async with factory() as db:
        assert await db.get(SessionRow, hash_session_id(raw)) is None


# --- R19 ---------------------------------------------------------------


async def test_has_provider_identity(factory):
    async with factory() as db:
        user = User(email="a@example.com", email_verified=True)
        other = User(email="b@example.com", email_verified=True)
        db.add_all([user, other])
        await db.flush()
        db.add(OAuthIdentity(provider="google", provider_user_id="sub-1",
                             user_id=user.id, email=user.email))
        await db.commit()
        assert await has_provider_identity(db, user.id, "google") is True
        assert await has_provider_identity(db, user.id, "github") is False
        assert await has_provider_identity(db, other.id, "google") is False


# --- R20 ---------------------------------------------------------------


def _google_client_and_key():
    key = RSAKey.generate_key(2048, parameters={"kid": "k1", "use": "sig"})

    class Http:
        async def get(self, url):
            return httpx.Response(
                200, json={"keys": [key.as_dict(private=False)]},
                request=httpx.Request("GET", url),
            )

    client = AuthlibGoogleOAuthClient(
        GoogleOAuthSettings(client_id="cid", client_secret="s", redirect_uri="http://x/cb"),
        http=Http(),
    )
    return client, key


def _token(key, **overrides):
    claims = {"iss": "https://accounts.google.com", "aud": "cid", "sub": "1",
              "iat": int(time.time()), "exp": int(time.time()) + 600}
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode({"alg": "RS256", "kid": "k1"}, claims, key)


async def test_id_token_without_exp_is_rejected():
    client, key = _google_client_and_key()
    with pytest.raises(OAuthExchangeError):
        await client._validate_id_token(_token(key, exp=None))
    with pytest.raises(OAuthExchangeError):
        await client._validate_id_token(_token(key, iat=None))
    with pytest.raises(OAuthExchangeError):
        await client._validate_id_token(_token(key, exp=int(time.time()) - 10))
    claims = await client._validate_id_token(_token(key))
    assert claims["sub"] == "1"


# --- S1 ----------------------------------------------------------------


def test_argon2_parameters_are_pinned():
    h = passwords._hasher
    assert (h.time_cost, h.memory_cost, h.parallelism, h.hash_len, h.salt_len) == (
        passwords.TIME_COST, passwords.MEMORY_COST_KIB, passwords.PARALLELISM,
        passwords.HASH_LEN, passwords.SALT_LEN,
    ) == (3, 65536, 4, 32, 16)
    stored = passwords.hash_password("correct horse")
    assert stored.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
    assert passwords.verify_password(stored, "correct horse")
    assert not passwords.needs_rehash(stored)


def test_existing_hash_with_other_parameters_still_verifies_and_needs_rehash():
    from argon2 import PasswordHasher

    old = PasswordHasher(time_cost=2, memory_cost=65536, parallelism=1).hash("pw-12345")
    assert passwords.verify_password(old, "pw-12345")
    assert passwords.needs_rehash(old)


# --- S13 ---------------------------------------------------------------


@pytest.fixture
def limiter():
    async def app(scope, receive, send):
        await PlainTextResponse("ok")(scope, receive, send)

    settings = RateLimitSettings(auth_per_minute=1, meta_per_minute=1)
    return RateLimitMiddleware(app, settings=settings, clock=lambda: 100.0)


async def _call(app, method, path):
    transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 1))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        return (await c.request(method, path)).status_code


@pytest.mark.parametrize("method,path", [
    ("GET", "/v1/auth/oauth/google/callback"),
    ("POST", "/v1/auth/logout"),
    ("GET", "/v1/billing/plans"),
    ("GET", "/v1/billing/subscription"),
])
async def test_previously_unlimited_routes_are_limited(limiter, method, path):
    assert await _call(limiter, method, path) == 200
    assert await _call(limiter, method, path) == 429


async def test_health_and_webhook_stay_unlimited(limiter):
    for method, path in (("GET", "/v1/health"), ("POST", "/v1/billing/webhook")):
        for _ in range(3):
            assert await _call(limiter, method, path) == 200


async def test_callback_and_logout_share_the_auth_bucket(limiter):
    assert await _call(limiter, "GET", "/v1/auth/oauth/google/callback") == 200
    assert await _call(limiter, "POST", "/v1/auth/logout") == 429
    assert await _call(limiter, "GET", "/v1/billing/plans") == 200  # meta bucket
