"""Google OAuth endpoint + flow tests (B1 PR5).

What's pinned:
- /start 302s to Google with our client_id and a random state, plants the
  state on the caller's session, and sets the session + CSRF cookies.
- /start 503s when client credentials aren't configured (graceful no-config).
- /callback rejects on: missing/forged state, provider error, exchange
  failure. Each failure path answers 303 to /auth.html?oauth_error=<reason>
  (cancelled, failed, link_refused); every reason other than a cancel or a
  refused link is the generic "failed" so the endpoint can't be probed.
- /callback happy paths:
    * brand-new Google user — creates User + OAuthIdentity, marks
      email_verified from Google's claim, rotates to an authenticated
      session.
    * existing OAuthIdentity — logs the same user back in, no new row.
    * existing email match + Google says verified — auto-links, marks
      user verified.
    * existing email match + Google says NOT verified — 303 with
      oauth_error=failed.
- The state is single-use: cleared after one /callback attempt regardless
  of outcome, so a replay can't slip through.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy
from fastapi.testclient import TestClient

from cz_mtg_compare.db.config import DatabaseSettings
from cz_mtg_compare.db.models import Base, User
from cz_mtg_compare.web.app import create_app
from cz_mtg_compare.web.auth_config import AuthCookieSettings
from cz_mtg_compare.web.oauth_config import GoogleOAuthSettings
from cz_mtg_compare.web.oauth_google import GoogleUserInfo, OAuthExchangeError
from cz_mtg_compare.web.sessions import hash_session_id


class _RecordingGoogleOAuthClient:
    """Test stand-in. Records calls and returns a pre-canned GoogleUserInfo
    (or raises) on exchange_code — zero network access."""

    def __init__(
        self,
        info: GoogleUserInfo | None = None,
        *,
        raise_on_exchange: bool = False,
    ) -> None:
        self.info = info
        self.raise_on_exchange = raise_on_exchange
        self.auth_url_calls: list[dict[str, str]] = []
        self.exchange_calls: list[dict[str, str]] = []

    def authorization_url(self, *, state: str, redirect_uri: str) -> str:
        self.auth_url_calls.append({"state": state, "redirect_uri": redirect_uri})
        # Use a deterministic URL so tests can assert on it.
        return (
            "https://accounts.google.com/o/oauth2/v2/auth"
            f"?client_id=test-client-id&state={state}"
            f"&redirect_uri={redirect_uri}"
            "&response_type=code&scope=openid+email+profile"
        )

    async def exchange_code(self, *, code: str, redirect_uri: str) -> GoogleUserInfo:
        self.exchange_calls.append({"code": code, "redirect_uri": redirect_uri})
        if self.raise_on_exchange:
            raise OAuthExchangeError("simulated failure")
        assert self.info is not None, "test must set .info before exchange"
        return self.info


def _build_app(
    tmp_path,
    *,
    oauth_client: _RecordingGoogleOAuthClient | None,
    google_settings: GoogleOAuthSettings | None = None,
):
    db_path = tmp_path / "oauth.sqlite"
    async_url = f"sqlite+aiosqlite:///{db_path}"
    sync_url = f"sqlite:///{db_path}"

    sync_engine = sqlalchemy.create_engine(sync_url)
    Base.metadata.create_all(sync_engine)
    sync_engine.dispose()

    auth = AuthCookieSettings(
        secure=False, samesite="lax", session_ttl=timedelta(hours=1)
    )
    settings = google_settings or GoogleOAuthSettings(
        client_id="test-client-id",
        client_secret="test-secret",
        redirect_uri="http://localhost:8080/v1/auth/oauth/google/callback",
    )
    app = create_app(
        db_settings=DatabaseSettings(url=async_url),
        auth_settings=auth,
        google_oauth_settings=settings,
        google_oauth_client=oauth_client,
    )
    return app, sync_url, auth, settings


@pytest.fixture
def app_factory(tmp_path):
    def _factory(
        *,
        oauth_client: _RecordingGoogleOAuthClient | None = None,
        google_settings: GoogleOAuthSettings | None = None,
    ):
        return _build_app(
            tmp_path, oauth_client=oauth_client, google_settings=google_settings
        )

    return _factory


def _insert_user(sync_url: str, *, email: str, email_verified: bool = False) -> str:
    """Insert an existing email/password user. Returns user_id."""
    import secrets
    from datetime import datetime

    user_id = secrets.token_urlsafe(16)
    now = datetime.now(UTC)
    eng = sqlalchemy.create_engine(sync_url)
    with eng.begin() as conn:
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO users (id, email, email_verified, password_hash, created_at, updated_at) "
                "VALUES (:id, :email, :verified, 'fake-hash', :now, :now)"
            ),
            {"id": user_id, "email": email, "verified": int(email_verified), "now": now},
        )
    eng.dispose()
    return user_id


def _insert_oauth_identity(
    sync_url: str, *, user_id: str, provider_user_id: str, email: str
) -> None:
    import secrets
    from datetime import datetime

    now = datetime.now(UTC)
    eng = sqlalchemy.create_engine(sync_url)
    with eng.begin() as conn:
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO oauth_identities "
                "(id, provider, provider_user_id, user_id, email, created_at, updated_at) "
                "VALUES (:id, 'google', :pid, :uid, :email, :now, :now)"
            ),
            {
                "id": secrets.token_urlsafe(16),
                "pid": provider_user_id,
                "uid": user_id,
                "email": email,
                "now": now,
            },
        )
    eng.dispose()


def _row_count(sync_url: str, table: str) -> int:
    eng = sqlalchemy.create_engine(sync_url)
    try:
        with eng.connect() as conn:
            return conn.execute(
                sqlalchemy.text(f"SELECT COUNT(*) FROM {table}")
            ).scalar_one()
    finally:
        eng.dispose()


# --- /start -------------------------------------------------------------


def test_start_redirects_to_google_with_state(app_factory):
    client_stub = _RecordingGoogleOAuthClient()
    app, sync_url, _auth, _settings = app_factory(oauth_client=client_stub)

    with TestClient(app, follow_redirects=False) as client:
        r = client.get("/v1/auth/oauth/google/start")

    assert r.status_code == 302
    location = r.headers["location"]
    assert location.startswith("https://accounts.google.com/")
    assert "client_id=test-client-id" in location
    assert "state=" in location

    # Recorded state matches what was put on the session row.
    state = client_stub.auth_url_calls[0]["state"]
    eng = sqlalchemy.create_engine(sync_url)
    try:
        with eng.connect() as conn:
            row = conn.execute(
                sqlalchemy.text("SELECT oauth_state FROM sessions")
            ).scalar_one()
    finally:
        eng.dispose()
    assert row == state


def test_start_503s_when_not_configured(app_factory):
    """Production deployments that haven't set CLIENT_ID/SECRET should
    serve a clean 503 rather than crash. Test by passing settings with
    missing credentials AND no client."""
    settings = GoogleOAuthSettings(
        client_id=None,
        client_secret=None,
        redirect_uri="http://localhost:8080/v1/auth/oauth/google/callback",
    )
    app, _, _, _ = app_factory(oauth_client=None, google_settings=settings)
    with TestClient(app) as client:
        r = client.get("/v1/auth/oauth/google/start")
    assert r.status_code == 503
    assert "not configured" in r.json()["detail"]


def test_start_sets_session_and_csrf_cookies(app_factory):
    app, _, auth, _ = app_factory(oauth_client=_RecordingGoogleOAuthClient())
    with TestClient(app, follow_redirects=False) as client:
        r = client.get("/v1/auth/oauth/google/start")
    assert r.cookies.get(auth.session_cookie)
    assert r.cookies.get(auth.csrf_cookie)


def test_start_extends_a_reused_anonymous_session(app_factory):
    from datetime import datetime, timedelta

    app, sync_url, auth, _ = app_factory(oauth_client=_RecordingGoogleOAuthClient())
    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/oauth/google/start")
        soon = datetime.now(UTC) + timedelta(seconds=30)
        eng = sqlalchemy.create_engine(sync_url)
        try:
            with eng.begin() as conn:
                conn.execute(
                    sqlalchemy.text("UPDATE sessions SET expires_at = :e"), {"e": soon.replace(tzinfo=None)}
                )
        finally:
            eng.dispose()
        r = client.get("/v1/auth/oauth/google/start")  # same cookies: the session is reused
        assert r.status_code == 302
    assert _row_count(sync_url, "sessions") == 1
    eng = sqlalchemy.create_engine(sync_url)
    try:
        with eng.connect() as conn:
            raw = conn.execute(sqlalchemy.text("SELECT expires_at FROM sessions")).scalar_one()
    finally:
        eng.dispose()
    expires = datetime.fromisoformat(str(raw)).replace(tzinfo=UTC)
    assert expires > datetime.now(UTC) + auth.anon_session_ttl - timedelta(minutes=1)


# --- /callback failure modes -------------------------------------------


SITE_ERROR = "http://localhost:8080/auth.html?oauth_error="


def _assert_site(r, reason: str) -> None:
    assert r.status_code == 303
    assert r.headers["location"] == SITE_ERROR + reason
    assert not r.content  # never a JSON body


def test_callback_redirects_cancelled_consent_to_the_site(app_factory):
    app, _, _, _ = app_factory(oauth_client=_RecordingGoogleOAuthClient())
    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/oauth/google/start")
        r = client.get(
            "/v1/auth/oauth/google/callback",
            params={"error": "access_denied"},
        )
    _assert_site(r, "cancelled")


@pytest.mark.parametrize("error", ["server_error", "invalid_scope", "temporarily_unavailable"])
def test_callback_redirects_other_provider_errors_as_failed(app_factory, error):
    app, _, _, _ = app_factory(oauth_client=_RecordingGoogleOAuthClient())
    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/oauth/google/start")
        r = client.get("/v1/auth/oauth/google/callback", params={"error": error})
    _assert_site(r, "failed")


def test_callback_redirect_follows_the_configured_redirect_origin(app_factory):
    settings = GoogleOAuthSettings(
        client_id="cid",
        client_secret="secret",
        redirect_uri="https://cardtutor.example/v1/auth/oauth/google/callback",
    )
    app, _, _, _ = app_factory(oauth_client=_RecordingGoogleOAuthClient(), google_settings=settings)
    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/oauth/google/start")
        r = client.get("/v1/auth/oauth/google/callback", params={"error": "access_denied"})
    assert r.headers["location"] == "https://cardtutor.example/auth.html?oauth_error=cancelled"


def test_callback_without_a_started_flow_redirects_as_failed(app_factory):
    app, _, _, _ = app_factory(oauth_client=_RecordingGoogleOAuthClient())
    with TestClient(app, follow_redirects=False) as client:  # no /start: no session
        r = client.get("/v1/auth/oauth/google/callback", params={"code": "x", "state": "y"})
    _assert_site(r, "failed")


def test_callback_redirects_missing_state_as_failed(app_factory):
    app, _, _, _ = app_factory(oauth_client=_RecordingGoogleOAuthClient())
    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/oauth/google/start")
        r = client.get(
            "/v1/auth/oauth/google/callback",
            params={"code": "x"},
        )
    _assert_site(r, "failed")


def test_callback_redirects_state_mismatch_and_clears_stored_state(app_factory):
    """State is single-use: even when the mismatch is rejected, the row's
    stored state is cleared, so a follow-up replay with the correct
    state value also fails."""
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(
            provider_user_id="goog-1",
            email="new@example.com",
            email_verified=True,
        )
    )
    app, sync_url, _, _ = app_factory(oauth_client=stub)
    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/oauth/google/start")
        # First attempt with a bogus state must fail.
        bad = client.get(
            "/v1/auth/oauth/google/callback",
            params={"code": "x", "state": "totally-wrong"},
        )
        _assert_site(bad, "failed")

        # The real state was captured by the stub.
        real_state = stub.auth_url_calls[0]["state"]
        # Second attempt with the *correct* state must also fail because
        # the stored value was cleared on the first failure.
        replay = client.get(
            "/v1/auth/oauth/google/callback",
            params={"code": "x", "state": real_state},
        )
        _assert_site(replay, "failed")

    # And no user / identity got created during either attempt.
    assert _row_count(sync_url, "users") == 0
    assert _row_count(sync_url, "oauth_identities") == 0


def test_callback_redirects_exchange_failure_as_failed(app_factory):
    """Authlib errors must not bleed through — generic failed."""
    stub = _RecordingGoogleOAuthClient(raise_on_exchange=True)
    app, _, _, _ = app_factory(oauth_client=stub)
    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/oauth/google/start")
        state = stub.auth_url_calls[0]["state"]
        r = client.get(
            "/v1/auth/oauth/google/callback",
            params={"code": "x", "state": state},
        )
    _assert_site(r, "failed")


# --- /callback happy paths ---------------------------------------------


def test_callback_creates_new_user_and_logs_in(app_factory):
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(
            provider_user_id="goog-new",
            email="new-google@example.com",
            email_verified=True,
            name="New User",
        )
    )
    app, sync_url, _, _ = app_factory(oauth_client=stub)

    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/oauth/google/start")
        state = stub.auth_url_calls[0]["state"]
        r = client.get(
            "/v1/auth/oauth/google/callback",
            params={"code": "auth-code", "state": state},
        )
        assert r.status_code == 302
        # Frontend gets a redirect (back to PUBLIC_BASE_URL).
        assert r.headers["location"].startswith("http")

        me = client.get("/v1/auth/whoami").json()
        assert me["authenticated"] is True

    # User + identity rows landed.
    eng = sqlalchemy.create_engine(sync_url)
    try:
        with eng.connect() as conn:
            user = conn.execute(
                sqlalchemy.text(
                    "SELECT email, email_verified, password_hash FROM users"
                )
            ).one()
            assert user.email == "new-google@example.com"
            assert bool(user.email_verified) is True
            assert user.password_hash is None

            identity = conn.execute(
                sqlalchemy.text(
                    "SELECT provider, provider_user_id, email FROM oauth_identities"
                )
            ).one()
            assert identity.provider == "google"
            assert identity.provider_user_id == "goog-new"
    finally:
        eng.dispose()


def test_callback_logs_in_existing_oauth_identity_without_creating_new_row(
    app_factory,
):
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(
            provider_user_id="goog-existing",
            email="existing@example.com",
            email_verified=True,
        )
    )
    app, sync_url, _, _ = app_factory(oauth_client=stub)
    user_id = _insert_user(sync_url, email="existing@example.com", email_verified=True)
    _insert_oauth_identity(
        sync_url,
        user_id=user_id,
        provider_user_id="goog-existing",
        email="existing@example.com",
    )

    assert _row_count(sync_url, "oauth_identities") == 1

    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/oauth/google/start")
        state = stub.auth_url_calls[0]["state"]
        r = client.get(
            "/v1/auth/oauth/google/callback",
            params={"code": "auth-code", "state": state},
        )
        assert r.status_code == 302
        me = client.get("/v1/auth/whoami").json()
        assert me["user_id"] == user_id

    # No additional identity row inserted.
    assert _row_count(sync_url, "oauth_identities") == 1


def test_callback_auto_links_when_google_verified(app_factory):
    """Existing password user; Google reports email_verified=True →
    attach the identity and flip user.email_verified if it wasn't."""
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(
            provider_user_id="goog-link",
            email="link-me@example.com",
            email_verified=True,
        )
    )
    app, sync_url, _, _ = app_factory(oauth_client=stub)
    user_id = _insert_user(sync_url, email="link-me@example.com", email_verified=False)

    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/oauth/google/start")
        state = stub.auth_url_calls[0]["state"]
        r = client.get(
            "/v1/auth/oauth/google/callback",
            params={"code": "auth-code", "state": state},
        )
    assert r.status_code == 302

    eng = sqlalchemy.create_engine(sync_url)
    try:
        with eng.connect() as conn:
            verified = conn.execute(
                sqlalchemy.text(
                    "SELECT email_verified FROM users WHERE id = :id"
                ),
                {"id": user_id},
            ).scalar_one()
            assert bool(verified) is True

            link = conn.execute(
                sqlalchemy.text(
                    "SELECT user_id FROM oauth_identities WHERE provider_user_id = 'goog-link'"
                )
            ).scalar_one()
            assert link == user_id
    finally:
        eng.dispose()


def test_callback_link_evicts_pre_registered_password_and_sessions(app_factory):
    """Someone registered the victim's address with their own password (never
    verified). When the real owner signs in with Google, that password, the
    squatter's sessions and any outstanding token must stop working."""
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(
            provider_user_id="goog-owner",
            email="victim@example.com",
            email_verified=True,
        )
    )
    app, _, _, _ = app_factory(oauth_client=stub)

    with TestClient(app, follow_redirects=False) as squatter:
        r = squatter.post(
            "/v1/auth/signup",
            json={"email": "victim@example.com", "password": "squatter-password"},
        )
        assert r.status_code == 201
        assert squatter.get("/v1/auth/whoami").json()["authenticated"] is True
        squatter_cookies = dict(squatter.cookies)

        with TestClient(app, follow_redirects=False) as owner:
            owner.get("/v1/auth/oauth/google/start")
            state = stub.auth_url_calls[0]["state"]
            r = owner.get(
                "/v1/auth/oauth/google/callback",
                params={"code": "auth-code", "state": state},
            )
            assert r.status_code == 302
            assert owner.get("/v1/auth/whoami").json()["authenticated"] is True

        # The squatter's old session cookie is no longer authenticated.
        old = TestClient(app, cookies=squatter_cookies)
        assert old.get("/v1/auth/whoami").json()["authenticated"] is False

        # The squatter's password no longer logs in.
        with TestClient(app) as fresh:
            r = fresh.post(
                "/v1/auth/login",
                json={"email": "victim@example.com", "password": "squatter-password"},
            )
            assert r.status_code == 401


def test_callback_link_invalidates_outstanding_tokens(app_factory):
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(
            provider_user_id="goog-owner2",
            email="victim2@example.com",
            email_verified=True,
        )
    )
    app, sync_url, _, _ = app_factory(oauth_client=stub)
    user_id = _insert_user(sync_url, email="victim2@example.com", email_verified=False)
    eng = sqlalchemy.create_engine(sync_url)
    with eng.begin() as conn:
        for table in ("email_verification_tokens", "password_reset_tokens"):
            conn.execute(
                sqlalchemy.text(
                    f"INSERT INTO {table} (id, user_id, token_hash, created_at, expires_at) "
                    "VALUES (:id, :uid, :h, :now, :exp)"
                ),
                {
                    "id": table,
                    "uid": user_id,
                    "h": table,
                    "now": datetime.now(UTC),
                    "exp": datetime.now(UTC) + timedelta(hours=1),
                },
            )

    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/oauth/google/start")
        state = stub.auth_url_calls[0]["state"]
        client.get(
            "/v1/auth/oauth/google/callback",
            params={"code": "auth-code", "state": state},
        )

    with eng.connect() as conn:
        for table in ("email_verification_tokens", "password_reset_tokens"):
            used = conn.execute(
                sqlalchemy.text(f"SELECT used_at FROM {table} WHERE user_id = :u"),
                {"u": user_id},
            ).scalar_one()
            assert used is not None, table
        assert (
            conn.execute(
                sqlalchemy.text("SELECT password_hash FROM users WHERE id = :u"),
                {"u": user_id},
            ).scalar_one()
            is None
        )
    eng.dispose()


def _google_signin(app, stub):
    """Run /start + /callback on a fresh client; returns (client, response)."""
    client = TestClient(app, follow_redirects=False)
    client.get("/v1/auth/oauth/google/start")
    state = stub.auth_url_calls[-1]["state"]
    r = client.get(
        "/v1/auth/oauth/google/callback", params={"code": "auth-code", "state": state}
    )
    return client, r


def test_unverified_google_profile_never_creates_or_logs_in(app_factory):
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(
            provider_user_id="goog-attacker",
            email="owner@example.com",
            email_verified=False,
        )
    )
    app, sync_url, _, _ = app_factory(oauth_client=stub)
    with TestClient(app):  # keeps the app lifespan (DB engine) running
        _unverified_then_owner(app, stub, sync_url)


def _unverified_then_owner(app, stub, sync_url):
    client, r = _google_signin(app, stub)
    _assert_site(r, "failed")
    assert client.get("/v1/auth/whoami").json()["authenticated"] is False
    assert _row_count(sync_url, "users") == 0
    assert _row_count(sync_url, "oauth_identities") == 0

    # The real owner (verified) can still sign up with that address afterwards.
    stub.info = GoogleUserInfo(
        provider_user_id="goog-owner", email="owner@example.com", email_verified=True
    )
    client, r = _google_signin(app, stub)
    assert r.status_code == 302
    assert client.get("/v1/auth/whoami").json()["authenticated"] is True
    assert _row_count(sync_url, "users") == 1


def test_takeover_removes_foreign_google_identity_and_sessions(app_factory):
    """Legacy rows: an unverified account that already carries someone
    else's Google identity. The verified owner signs in: 302, the old
    identity is gone and the old session is dead."""
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(
            provider_user_id="goog-owner", email="legacy@example.com", email_verified=True
        )
    )
    app, sync_url, auth, _ = app_factory(oauth_client=stub)
    user_id = _insert_user(sync_url, email="legacy@example.com", email_verified=False)
    _insert_oauth_identity(
        sync_url, user_id=user_id, provider_user_id="goog-squatter", email="legacy@example.com"
    )
    eng = sqlalchemy.create_engine(sync_url)
    with eng.begin() as conn:
        now = datetime.now(UTC)
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO sessions (id, user_id, csrf_token, created_at, last_seen_at, expires_at) "
                "VALUES (:sid, :u, 'c', :n, :n, :e)"
            ),
            {"sid": hash_session_id("old-session"), "u": user_id, "n": now,
             "e": now + timedelta(hours=1)},
        )
    with TestClient(app) as old:
        old.cookies.set(auth.session_cookie, "old-session")
        assert old.get("/v1/auth/whoami").json()["authenticated"] is True
        client, r = _google_signin(app, stub)
        assert r.status_code == 302
        assert client.get("/v1/auth/whoami").json()["user_id"] == user_id
        assert old.get("/v1/auth/whoami").json()["authenticated"] is False
    with eng.connect() as conn:
        ids = conn.execute(
            sqlalchemy.text("SELECT provider_user_id FROM oauth_identities")
        ).scalars().all()
    eng.dispose()
    assert ids == ["goog-owner"]


def test_linking_a_verified_account_clears_password_and_sessions(app_factory):
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(
            provider_user_id="goog-v", email="verified@example.com", email_verified=True
        )
    )
    app, sync_url, _, _ = app_factory(oauth_client=stub)
    with TestClient(app) as web:
        r = web.post(
            "/v1/auth/signup",
            json={"email": "verified@example.com", "password": "longpassword"},
        )
        assert r.status_code == 201
        eng = sqlalchemy.create_engine(sync_url)
        with eng.begin() as conn:
            conn.execute(sqlalchemy.text("UPDATE users SET email_verified = 1"))
        eng.dispose()

        _client, r = _google_signin(app, stub)
        assert r.status_code == 302
        assert _row_count(sync_url, "oauth_identities") == 1
        # A password registered for this address does not survive the owner's
        # Google login: password cleared, other sessions revoked.
        assert web.get("/v1/auth/whoami").json()["authenticated"] is False
        assert _row_count(sync_url, "sessions") == 1  # only the Google login's own
        with TestClient(app) as fresh:
            r = fresh.post(
                "/v1/auth/login",
                json={"email": "verified@example.com", "password": "longpassword"},
            )
            assert r.status_code == 401


def test_callback_rejects_link_when_google_not_verified(app_factory):
    """Existing password user; Google's email_verified=False → the same
    generic invalid-callback answer as every other failure (no oracle, no
    write)."""
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(
            provider_user_id="goog-unverified",
            email="risky@example.com",
            email_verified=False,
        )
    )
    app, sync_url, _, _ = app_factory(oauth_client=stub)
    _insert_user(sync_url, email="risky@example.com", email_verified=False)

    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/oauth/google/start")
        state = stub.auth_url_calls[0]["state"]
        r = client.get(
            "/v1/auth/oauth/google/callback",
            params={"code": "auth-code", "state": state},
        )

    _assert_site(r, "failed")
    # No identity row created.
    assert _row_count(sync_url, "oauth_identities") == 0


# --- Auth flow plumbing -------------------------------------------------


def test_callback_is_csrf_exempt(app_factory):
    """Callback runs as a top-level browser navigation from Google — it
    can't carry our X-CSRF-Token header. Even with an existing session
    cookie and no CSRF cookie/header, the endpoint must reach the
    handler (and fail on validation, not on CSRF)."""
    stub = _RecordingGoogleOAuthClient()
    app, _, auth, _ = app_factory(oauth_client=stub)

    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/csrf")  # plants both cookies
        client.cookies.delete(auth.csrf_cookie)

        r = client.get(
            "/v1/auth/oauth/google/callback",
            params={"code": "x", "state": "y"},
        )
        # Anything but 403 means CSRF didn't fire. We expect a 400 from
        # the handler's own validation.
        assert r.status_code != 403


def test_start_reuses_existing_session_row(app_factory):
    """If the caller already has a session (anonymous or otherwise),
    /start writes the new state onto THAT row instead of creating a
    second session — proves the session-reuse path."""
    stub = _RecordingGoogleOAuthClient()
    app, sync_url, _, _ = app_factory(oauth_client=stub)

    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/csrf")  # anon session
        before = _row_count(sync_url, "sessions")
        client.get("/v1/auth/oauth/google/start")
        after = _row_count(sync_url, "sessions")
    assert after == before  # same row reused


def test_second_google_account_cannot_take_over_a_google_only_account(app_factory):
    """A verified, password-less account already linked to one Google subject:
    another Google account with the same address is refused (it used to hit the
    unique (provider, user_id) constraint and answer 500)."""
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(
            provider_user_id="goog-second", email="owner@example.com", email_verified=True
        )
    )
    app, sync_url, _, _ = app_factory(oauth_client=stub)
    user_id = _insert_user(sync_url, email="owner@example.com", email_verified=True)
    eng = sqlalchemy.create_engine(sync_url)
    with eng.begin() as conn:
        conn.execute(
            sqlalchemy.text("UPDATE users SET password_hash = NULL WHERE id = :id"),
            {"id": user_id},
        )
    eng.dispose()
    _insert_oauth_identity(
        sync_url, user_id=user_id, provider_user_id="goog-first", email="owner@example.com"
    )

    with TestClient(app):  # keeps the app lifespan (DB engine) running
        client, r = _google_signin(app, stub)
        _assert_site(r, "link_refused")
        assert client.get("/v1/auth/whoami").json()["authenticated"] is False
    assert _row_count(sync_url, "oauth_identities") == 1


def test_takeover_detaches_feedback_and_deletes_search_history(app_factory):
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(provider_user_id="goog-owner", email="legacy@example.com", email_verified=True)
    )
    app, sync_url, _, _ = app_factory(oauth_client=stub)
    squatter = _insert_user(sync_url, email="legacy@example.com", email_verified=False)
    bystander = _insert_user(sync_url, email="other@example.com", email_verified=True)
    now = datetime.now(UTC)
    eng = sqlalchemy.create_engine(sync_url)
    with eng.begin() as conn:
        for uid, n in ((squatter, "s"), (bystander, "b")):
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO search_usage (id, subject, user_id, day, kind, key, label, created_at) "
                    "VALUES (:id, :sub, :u, :d, 'card', 'k', 'Sol Ring', :n)"
                ),
                {"id": f"su-{n}", "sub": f"user:{uid}", "u": uid, "d": now.date(), "n": now},
            )
            conn.execute(
                sqlalchemy.text(
                    "INSERT INTO feedback (id, user_id, email, category, message, created_at) "
                    "VALUES (:id, :u, 'fb@example.com', 'idea', 'hello', :n)"
                ),
                {"id": f"fb-{n}", "u": uid, "n": now},
            )
    with TestClient(app):
        _, r = _google_signin(app, stub)
        assert r.status_code == 302
    with eng.connect() as conn:
        usage = conn.execute(sqlalchemy.text("SELECT user_id FROM search_usage")).scalars().all()
        fb = {
            row.id: (row.user_id, row.email)
            for row in conn.execute(sqlalchemy.text("SELECT id, user_id, email FROM feedback"))
        }
    eng.dispose()
    assert usage == [bystander]
    assert fb["fb-s"] == (None, None)
    assert fb["fb-b"] == (bystander, "fb@example.com")


def test_verified_password_account_keeps_history_when_google_is_linked(app_factory):
    """A verified account already proved the mailbox: first Google sign-in
    replaces the password but must not drop that owner's own history."""
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(provider_user_id="goog-owner", email="owner@example.com", email_verified=True)
    )
    app, sync_url, _, _ = app_factory(oauth_client=stub)
    owner = _insert_user(sync_url, email="owner@example.com", email_verified=True)
    now = datetime.now(UTC)
    eng = sqlalchemy.create_engine(sync_url)
    with eng.begin() as conn:
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO search_usage (id, subject, user_id, day, kind, key, label, created_at) "
                "VALUES ('su-o', :sub, :u, :d, 'card', 'k', 'Sol Ring', :n)"
            ),
            {"sub": f"user:{owner}", "u": owner, "d": now.date(), "n": now},
        )
        conn.execute(
            sqlalchemy.text(
                "INSERT INTO feedback (id, user_id, email, category, message, created_at) "
                "VALUES ('fb-o', :u, 'owner@example.com', 'idea', 'hello', :n)"
            ),
            {"u": owner, "n": now},
        )
    with TestClient(app):
        _, r = _google_signin(app, stub)
        assert r.status_code == 302
    with eng.connect() as conn:
        usage = conn.execute(sqlalchemy.text("SELECT user_id FROM search_usage")).scalars().all()
        fb = conn.execute(sqlalchemy.text("SELECT user_id, email FROM feedback")).one()
        password = conn.execute(
            sqlalchemy.text("SELECT password_hash FROM users WHERE id = :u"), {"u": owner}
        ).scalar_one()
    eng.dispose()
    assert usage == [owner]
    assert tuple(fb) == (owner, "owner@example.com")
    assert password is None  # the existing take-over rule still applies


@pytest.mark.parametrize("params", [{"error": "access_denied"}, {"error": "server_error"}, {"code": "x"}])
def test_every_callback_burns_the_state(app_factory, params):
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(provider_user_id="goog-1", email="new@example.com", email_verified=True)
    )
    app, sync_url, _, _ = app_factory(oauth_client=stub)
    with TestClient(app, follow_redirects=False) as client:
        client.get("/v1/auth/oauth/google/start")
        state = stub.auth_url_calls[0]["state"]
        client.get("/v1/auth/oauth/google/callback", params=params)
        replay = client.get("/v1/auth/oauth/google/callback", params={"code": "x", "state": state})
    _assert_site(replay, "failed")
    assert _row_count(sync_url, "users") == 0


def test_concurrent_callback_for_a_new_user_redirects_failed(app_factory, monkeypatch):
    """The unique-email race: the insert loses against another callback."""
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.ext.asyncio import AsyncSession

    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(provider_user_id="goog-1", email="new@example.com", email_verified=True)
    )
    app, sync_url, _, _ = app_factory(oauth_client=stub)
    real_flush = AsyncSession.flush

    async def losing_flush(self, *args, **kwargs):
        if any(isinstance(o, User) for o in self.new):
            raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed: users.email"))
        return await real_flush(self, *args, **kwargs)

    with TestClient(app):
        monkeypatch.setattr(AsyncSession, "flush", losing_flush)
        _, r = _google_signin(app, stub)
    _assert_site(r, "failed")
    assert _row_count(sync_url, "users") == 0
