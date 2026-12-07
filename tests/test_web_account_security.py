"""Password forgot/reset/change, profile, session rotation, account deletion,
login timing (B3-B8)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy
from fastapi.testclient import TestClient

from cz_mtg_compare.db.config import DatabaseSettings
from cz_mtg_compare.db.models import (
    Base,
    EmailVerificationToken,
    OAuthIdentity,
    PasswordResetToken,
    Session,
    User,
)
from cz_mtg_compare.web.sessions import hash_session_id
from cz_mtg_compare.web import app as app_module
from cz_mtg_compare.web.app import create_app
from cz_mtg_compare.web.auth_config import AuthCookieSettings
from cz_mtg_compare.web.rate_limit import RateLimitSettings

PASSWORD = "longpassword"


class _Mailer:
    def __init__(self) -> None:
        self.verification: list[dict[str, str]] = []
        self.resets: list[dict[str, str]] = []
        self.fail = False

    async def send_verification_email(self, *, to: str, verification_url: str) -> None:
        self.verification.append({"to": to, "url": verification_url})

    async def send_password_reset_email(self, *, to: str, reset_url: str) -> None:
        if self.fail:
            raise RuntimeError("smtp down https://secret/reset?token=LEAK")
        self.resets.append({"to": to, "url": reset_url})

    @property
    def last_token(self) -> str:
        return self.resets[-1]["url"].split("token=", 1)[1]


@pytest.fixture
def env(tmp_path):
    db_path = tmp_path / "acct.sqlite"
    sync_url = f"sqlite:///{db_path}"
    engine = sqlalchemy.create_engine(sync_url)
    Base.metadata.create_all(engine)
    mailer = _Mailer()
    app = create_app(
        db_settings=DatabaseSettings(url=f"sqlite+aiosqlite:///{db_path}"),
        auth_settings=AuthCookieSettings(secure=False, samesite="lax", session_ttl=timedelta(hours=1)),
        mailer=mailer,
        rate_limit_settings=RateLimitSettings(auth_per_minute=1000),
    )
    yield app, engine, mailer
    engine.dispose()


@pytest.fixture
def client(env):
    with TestClient(env[0]) as c:
        yield c


def _csrf(client) -> dict[str, str]:
    return {"X-CSRF-Token": client.get("/v1/auth/csrf").json()["csrf_token"]}


def _signup(client, email="user@example.com", password=PASSWORD):
    r = client.post("/v1/auth/signup", json={"email": email, "password": password}, headers=_csrf(client))
    assert r.status_code == 201
    return r.json()


def _login(app, email="user@example.com", password=PASSWORD) -> TestClient:
    c = TestClient(app)
    r = c.post("/v1/auth/login", json={"email": email, "password": password}, headers=_csrf(c))
    assert r.status_code == 200
    return c


def _count(engine, model, **where) -> int:
    with engine.connect() as conn:
        q = sqlalchemy.select(sqlalchemy.func.count()).select_from(model)
        for k, v in where.items():
            q = q.where(getattr(model, k) == v)
        return conn.execute(q).scalar_one()


def _google_only_user(engine, email="g@example.com") -> str:
    with engine.begin() as conn:
        user = User(email=email, email_verified=True, password_hash=None)
        s = sqlalchemy.orm.Session(bind=conn)
        s.add(user)
        s.flush()
        s.add(OAuthIdentity(provider="google", provider_user_id="sub-" + email, user_id=user.id, email=email))
        s.flush()
        return user.id


# --- forgot ---------------------------------------------------------------


def test_forgot_identical_for_unknown_password_and_google_accounts(env):
    app, engine, mailer = env
    with TestClient(app) as c:
        _signup(c)
        _google_only_user(engine)
        c2 = TestClient(app)
        responses = [
            c2.post("/v1/auth/password/forgot", json={"email": e})
            for e in ("nobody@example.com", "user@example.com", "g@example.com")
        ]
    assert {(r.status_code, r.text) for r in responses} == {(202, '{"sent":true}')}
    assert sorted(m["to"] for m in mailer.resets) == ["g@example.com", "user@example.com"]
    assert mailer.resets[0]["url"].startswith("http://localhost:8080/reset?token=")


def test_forgot_malformed_email_422(client):
    assert client.post("/v1/auth/password/forgot", json={"email": "nope"}).status_code == 422


def test_forgot_lowercases_email(env):
    app, _, mailer = env
    with TestClient(app) as c:
        _signup(c)
        TestClient(app).post("/v1/auth/password/forgot", json={"email": "USER@Example.com"})
    assert len(mailer.resets) == 1


def test_forgot_cooldown_issues_no_second_token_or_mail(env):
    app, engine, mailer = env
    with TestClient(app) as c:
        _signup(c)
        anon = TestClient(app)
        r1 = anon.post("/v1/auth/password/forgot", json={"email": "user@example.com"})
        r2 = anon.post("/v1/auth/password/forgot", json={"email": "user@example.com"})
        assert (r1.status_code, r1.json()) == (r2.status_code, r2.json()) == (202, {"sent": True})
        assert len(mailer.resets) == 1
        assert _count(engine, PasswordResetToken) == 1
        # Once the token is older than the cooldown a new one is issued.
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.update(PasswordResetToken).values(
                    created_at=datetime.now(timezone.utc) - timedelta(seconds=300)
                )
            )
        anon.post("/v1/auth/password/forgot", json={"email": "user@example.com"})
    assert len(mailer.resets) == 2


def test_forgot_mail_failure_still_202_and_not_logged(env, caplog):
    app, _, mailer = env
    mailer.fail = True
    with TestClient(app) as c:
        _signup(c)
        with caplog.at_level("DEBUG"):
            r = TestClient(app).post("/v1/auth/password/forgot", json={"email": "user@example.com"})
    assert (r.status_code, r.json()) == (202, {"sent": True})
    assert "LEAK" not in caplog.text and "secret" not in caplog.text


def test_forgot_csrf_enforced_with_session_cookie(client):
    _csrf(client)  # session cookie now present
    r = client.post("/v1/auth/password/forgot", json={"email": "user@example.com"})
    assert r.status_code == 403


# --- reset ----------------------------------------------------------------


def _request_reset(app, mailer, email="user@example.com") -> str:
    TestClient(app).post("/v1/auth/password/forgot", json={"email": email})
    return mailer.last_token


def test_reset_sets_password_verifies_email_and_kills_sessions(env):
    app, engine, mailer = env
    with TestClient(app) as c:
        user_id = _signup(c)["user_id"]
        assert c.get("/v1/auth/whoami").json()["authenticated"] is True
        assert _count(engine, Session, user_id=user_id) == 1
        token = _request_reset(app, mailer)
        anon = TestClient(app)
        r = anon.post("/v1/auth/password/reset", json={"token": token, "password": "brandnewpass"})
        assert (r.status_code, r.json()) == (200, {"ok": True})
        assert "set-cookie" not in r.headers
        assert c.get("/v1/auth/whoami").json()["authenticated"] is False
        assert _count(engine, Session, user_id=user_id) == 0
    with engine.connect() as conn:
        assert conn.execute(sqlalchemy.select(User.email_verified)).scalar_one() is True
    _login(app, password="brandnewpass")
    bad = TestClient(app)
    assert bad.post("/v1/auth/login", json={"email": "user@example.com", "password": PASSWORD}, headers=_csrf(bad)).status_code == 401


def test_reset_token_single_use(env):
    app, _, mailer = env
    with TestClient(app) as c:
        _signup(c)
        token = _request_reset(app, mailer)
        anon = TestClient(app)
        body = {"token": token, "password": "brandnewpass"}
        assert anon.post("/v1/auth/password/reset", json=body).status_code == 200
        r = anon.post("/v1/auth/password/reset", json=body)
    assert (r.status_code, r.json()) == (400, {"detail": "invalid or expired token"})


def test_reset_expired_and_unknown_tokens_identical_400(env):
    app, engine, mailer = env
    with TestClient(app) as c:
        _signup(c)
        token = _request_reset(app, mailer)
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.update(PasswordResetToken).values(
                    expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
                )
            )
        anon = TestClient(app)
        expired = anon.post("/v1/auth/password/reset", json={"token": token, "password": "brandnewpass"})
        unknown = anon.post("/v1/auth/password/reset", json={"token": "nope", "password": "brandnewpass"})
    assert (expired.status_code, expired.text) == (unknown.status_code, unknown.text)
    assert expired.json() == {"detail": "invalid or expired token"}


def test_reset_invalidates_other_unused_tokens(env):
    app, engine, mailer = env
    with TestClient(app) as c:
        _signup(c)
        first = _request_reset(app, mailer)
        with engine.begin() as conn:  # age it past the resend cooldown
            conn.execute(
                sqlalchemy.update(PasswordResetToken).values(
                    created_at=datetime.now(timezone.utc) - timedelta(seconds=300)
                )
            )
        second = _request_reset(app, mailer)
        assert first != second
        anon = TestClient(app)
        assert anon.post("/v1/auth/password/reset", json={"token": second, "password": "brandnewpass"}).status_code == 200
        r = anon.post("/v1/auth/password/reset", json={"token": first, "password": "otherpassword"})
    assert r.status_code == 400


def test_reset_short_password_422_and_keeps_token(env):
    app, _, mailer = env
    with TestClient(app) as c:
        _signup(c)
        token = _request_reset(app, mailer)
        anon = TestClient(app)
        assert anon.post("/v1/auth/password/reset", json={"token": token, "password": "short"}).status_code == 422
        assert anon.post("/v1/auth/password/reset", json={"token": token, "password": "brandnewpass"}).status_code == 200


def test_reset_is_csrf_exempt_even_with_session_cookie(env):
    app, _, mailer = env
    with TestClient(app) as c:
        _signup(c)
        token = _request_reset(app, mailer)
        r = c.post("/v1/auth/password/reset", json={"token": token, "password": "brandnewpass"})
    assert r.status_code == 200


# --- change ---------------------------------------------------------------


def test_change_requires_auth(client):
    r = client.post(
        "/v1/auth/password/change",
        json={"current_password": PASSWORD, "new_password": "brandnewpass"},
        headers=_csrf(client),
    )
    assert (r.status_code, r.json()) == (401, {"detail": "authentication required"})


def test_change_without_password_409(env):
    app, engine, _ = env
    _google_only_user(engine)
    with engine.begin() as conn:
        uid = conn.execute(sqlalchemy.select(User.id)).scalar_one()
        s = sqlalchemy.orm.Session(bind=conn)
        sess = Session.new(user_id=uid, ttl=timedelta(hours=1))
        sid = "raw-cookie-value-" + uid
        sess.id = hash_session_id(sid)
        s.add(sess)
        s.flush()
        csrf = sess.csrf_token
    with TestClient(app) as c:
        c.cookies.set("cz_session", sid)
        c.cookies.set("cz_csrf", csrf)
        r = c.post(
            "/v1/auth/password/change",
            json={"current_password": "x", "new_password": "brandnewpass"},
            headers={"X-CSRF-Token": csrf},
        )
    assert (r.status_code, r.json()) == (409, {"detail": "password not set"})


def test_change_wrong_current_400(client):
    _signup(client)
    r = client.post(
        "/v1/auth/password/change",
        json={"current_password": "wrongwrong", "new_password": "brandnewpass"},
        headers=_csrf(client),
    )
    assert (r.status_code, r.json()) == (400, {"detail": "invalid current password"})


def test_change_success_revokes_other_sessions_keeps_current_and_reset_tokens(env):
    app, engine, mailer = env
    with TestClient(app) as c:
        _signup(c)
        other = _login(app)
        token = _request_reset(app, mailer)
        r = c.post(
            "/v1/auth/password/change",
            json={"current_password": PASSWORD, "new_password": "brandnewpass"},
            headers=_csrf(c),
        )
        assert (r.status_code, r.content) == (204, b"")
        assert c.get("/v1/auth/whoami").json()["authenticated"] is True
        assert other.get("/v1/auth/whoami").json()["authenticated"] is False
        stale = TestClient(app).post("/v1/auth/password/reset", json={"token": token, "password": "otherpassword"})
        assert stale.status_code == 400
    _login(app, password="brandnewpass")


def test_change_without_csrf_header_403(client):
    _signup(client)
    r = client.post(
        "/v1/auth/password/change",
        json={"current_password": PASSWORD, "new_password": "brandnewpass"},
    )
    assert r.status_code == 403


# --- profile --------------------------------------------------------------


def test_me_profile_fields(env):
    app, engine, _ = env
    with TestClient(app) as c:
        signup = _signup(c)
        r = c.get("/v1/auth/me")
        assert r.status_code == 200
        assert r.headers["cache-control"] == "no-store"
        body = r.json()
        assert set(body) == {"user_id", "email", "email_verified", "has_password", "google_linked", "created_at"}
        assert body["user_id"] == signup["user_id"]
        assert (body["has_password"], body["google_linked"]) == (True, False)
        assert body["created_at"].endswith("Z")
        datetime.fromisoformat(body["created_at"].replace("Z", "+00:00"))
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.insert(OAuthIdentity).values(
                    id="i1", provider="google", provider_user_id="s", user_id=signup["user_id"],
                    email="user@example.com", created_at=datetime.now(timezone.utc),
                    updated_at=datetime.now(timezone.utc),
                )
            )
        assert c.get("/v1/auth/me").json()["google_linked"] is True


def test_me_unauthenticated_401(client):
    r = client.get("/v1/auth/me")
    assert (r.status_code, r.json()) == (401, {"detail": "authentication required"})


# --- session rotation -----------------------------------------------------


def test_login_deletes_anonymous_session(env):
    app, engine, _ = env
    with TestClient(app) as c:
        _signup(c, email="seed@example.com")
    with TestClient(app) as c:
        c.get("/v1/auth/csrf")
        anon_id = hash_session_id(c.cookies.get("cz_session"))
        assert _count(engine, Session, id=anon_id) == 1
        r = c.post("/v1/auth/login", json={"email": "seed@example.com", "password": PASSWORD},
                   headers={"X-CSRF-Token": c.cookies.get("cz_csrf")})
        assert r.status_code == 200
        assert hash_session_id(c.cookies.get("cz_session")) != anon_id
        assert _count(engine, Session, id=anon_id) == 0


def test_signup_deletes_anonymous_session(env):
    app, engine, _ = env
    with TestClient(app) as c:
        c.get("/v1/auth/csrf")
        anon_id = hash_session_id(c.cookies.get("cz_session"))
        _signup_resp = c.post("/v1/auth/signup", json={"email": "n@example.com", "password": PASSWORD},
                              headers={"X-CSRF-Token": c.cookies.get("cz_csrf")})
        assert _signup_resp.status_code == 201
        assert hash_session_id(c.cookies.get("cz_session")) != anon_id
        assert _count(engine, Session, id=anon_id) == 0


def test_failed_login_and_duplicate_signup_keep_anonymous_session(env):
    app, engine, _ = env
    with TestClient(app) as c:
        _signup(c, email="seed@example.com")
    with TestClient(app) as c:
        c.get("/v1/auth/csrf")
        anon_id = hash_session_id(c.cookies.get("cz_session"))
        h = {"X-CSRF-Token": c.cookies.get("cz_csrf")}
        assert c.post("/v1/auth/login", json={"email": "seed@example.com", "password": "wrongwrong"}, headers=h).status_code == 401
        assert c.post("/v1/auth/signup", json={"email": "seed@example.com", "password": PASSWORD}, headers=h).status_code == 409
        assert _count(engine, Session, id=anon_id) == 1


# --- account deletion -----------------------------------------------------


def test_delete_account_removes_all_rows_and_other_sessions(env):
    app, engine, mailer = env
    with TestClient(app) as c:
        uid = _signup(c)["user_id"]
        other = _login(app)
        _request_reset(app, mailer)
        with engine.begin() as conn:
            conn.execute(
                sqlalchemy.insert(OAuthIdentity).values(
                    id="i1", provider="google", provider_user_id="s", user_id=uid,
                    email="user@example.com", created_at=datetime.now(timezone.utc),
                    updated_at=datetime.now(timezone.utc),
                )
            )
        assert _count(engine, EmailVerificationToken, user_id=uid) == 1
        r = c.post("/v1/auth/account/delete", json={"password": PASSWORD}, headers=_csrf(c))
        assert (r.status_code, r.content) == (204, b"")
        assert "cz_session=" in r.headers["set-cookie"]
        for model in (Session, EmailVerificationToken, PasswordResetToken, OAuthIdentity):
            assert _count(engine, model, user_id=uid) == 0
        assert _count(engine, User, id=uid) == 0
        assert other.get("/v1/auth/whoami").json()["authenticated"] is False
        # The email can register again.
        again = TestClient(app)
        assert again.post("/v1/auth/signup", json={"email": "user@example.com", "password": PASSWORD},
                          headers=_csrf(again)).status_code == 201


def test_delete_account_requires_auth_and_correct_password(client):
    r = client.post("/v1/auth/account/delete", json={"password": None}, headers=_csrf(client))
    assert (r.status_code, r.json()) == (401, {"detail": "authentication required"})
    _signup(client)
    for body in ({"password": None}, {}, {"password": "wrongwrong"}):
        r = client.post("/v1/auth/account/delete", json=body, headers=_csrf(client))
        assert (r.status_code, r.json()) == (400, {"detail": "invalid current password"})
    assert client.get("/v1/auth/me").status_code == 200


def test_delete_account_csrf_403_without_header(client):
    _signup(client)
    assert client.post("/v1/auth/account/delete", json={"password": PASSWORD}).status_code == 403


def test_delete_google_only_account_needs_no_password(env):
    app, engine, _ = env
    uid = _google_only_user(engine)
    with engine.begin() as conn:
        s = sqlalchemy.orm.Session(bind=conn)
        sess = Session.new(user_id=uid, ttl=timedelta(hours=1))
        sid = "raw-cookie-value-" + uid
        sess.id = hash_session_id(sid)
        s.add(sess)
        s.flush()
        csrf = sess.csrf_token
    with TestClient(app) as c:
        c.cookies.set("cz_session", sid)
        c.cookies.set("cz_csrf", csrf)
        r = c.post("/v1/auth/account/delete", json={"password": None}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 204
    for model in (Session, OAuthIdentity):
        assert _count(engine, model, user_id=uid) == 0
    assert _count(engine, User, id=uid) == 0


# --- login timing (B7) ----------------------------------------------------


def test_login_verifies_dummy_hash_for_unknown_email_and_passwordless(env, monkeypatch):
    app, engine, _ = env
    _google_only_user(engine)
    calls: list[str] = []
    real = app_module.verify_password
    monkeypatch.setattr(app_module, "verify_password", lambda h, p: calls.append(h) or real(h, p))
    with TestClient(app) as c:
        responses = [
            c.post("/v1/auth/login", json={"email": e, "password": PASSWORD}, headers=_csrf(c))
            for e in ("ghost@example.com", "g@example.com")
        ]
    assert [r.status_code for r in responses] == [401, 401]
    assert responses[0].text == responses[1].text
    assert calls == [app_module._DUMMY_PASSWORD_HASH] * 2


# --- rate limit -----------------------------------------------------------


def test_new_endpoints_share_auth_rate_limit(tmp_path):
    db_path = tmp_path / "rl.sqlite"
    engine = sqlalchemy.create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    app = create_app(
        db_settings=DatabaseSettings(url=f"sqlite+aiosqlite:///{db_path}"),
        auth_settings=AuthCookieSettings(secure=False, samesite="lax", session_ttl=timedelta(hours=1)),
        mailer=_Mailer(),
        rate_limit_settings=RateLimitSettings(auth_per_minute=2),
    )
    with TestClient(app) as c:
        codes = [
            c.post(path, json={}).status_code
            for path in (
                "/v1/auth/password/forgot",
                "/v1/auth/password/reset",
                "/v1/auth/password/change",
                "/v1/auth/account/delete",
            )
        ]
    assert codes[2:] == [429, 429]
    engine.dispose()


def test_consume_reset_token_rejects_token_used_between_read_and_update(tmp_path):
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from cz_mtg_compare.db.models import Base
    from cz_mtg_compare.web.password_reset import consume_reset_token, issue_reset_token

    path = tmp_path / "race.sqlite"
    sync = sqlalchemy.create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(sync)

    async def run():
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        async with AsyncSession(engine, expire_on_commit=False) as s:
            user = User(email="race@example.com", email_verified=True, password_hash=None)
            s.add(user)
            await s.flush()
            raw = await issue_reset_token(s, user)
            await s.commit()

        async with AsyncSession(engine, expire_on_commit=False) as a:
            real_get = a.get

            async def get_then_lose_race(*args, **kwargs):
                got = await real_get(*args, **kwargs)
                # A concurrent request consumes the token after our read.
                async with AsyncSession(engine) as b:
                    await b.execute(
                        sqlalchemy.update(PasswordResetToken).values(
                            used_at=datetime.now(timezone.utc)
                        )
                    )
                    await b.commit()
                return got

            a.get = get_then_lose_race
            result = await consume_reset_token(a, raw)
        await engine.dispose()
        return result

    assert asyncio.run(run()) is None
