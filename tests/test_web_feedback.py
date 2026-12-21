"""POST /v1/feedback: validation, storage, honeypot, CSRF, rate limit, GitHub mirror,
account deletion."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
import sqlalchemy
from fastapi.testclient import TestClient

from cz_mtg_compare import http_client
from cz_mtg_compare.db.config import DatabaseSettings
from cz_mtg_compare.db.models import Base, Feedback
from cz_mtg_compare.web import feedback as feedback_module
from cz_mtg_compare.web.app import create_app
from cz_mtg_compare.web.auth_config import AuthCookieSettings
from cz_mtg_compare.web.feedback import FeedbackSettings, build_issue
from cz_mtg_compare.web.rate_limit import RateLimitSettings

PASSWORD = "longpassword"
ISSUES_URL = "https://api.github.com/repos/owner/repo/issues"
GOOD = {"category": "bug", "message": "The search page hangs on Lightning Bolt."}


class _Mailer:
    async def send_verification_email(self, *, to: str, verification_url: str, lang: str = "cs") -> None:
        pass

    async def send_password_reset_email(self, *, to: str, reset_url: str, lang: str = "cs") -> None:
        pass


@pytest.fixture(autouse=True)
def _fresh_http_client():
    http_client._client = None
    yield
    http_client._client = None


@pytest.fixture(autouse=True)
def _no_mirror_env(monkeypatch):
    monkeypatch.delenv("CZ_MTG_FEEDBACK_GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("CZ_MTG_FEEDBACK_GITHUB_REPO", raising=False)


def _make(tmp_path, clock=None, **rate):
    db_path = tmp_path / "fb.sqlite"
    engine = sqlalchemy.create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    app = create_app(
        db_settings=DatabaseSettings(url=f"sqlite+aiosqlite:///{db_path}"),
        auth_settings=AuthCookieSettings(secure=False, samesite="lax", session_ttl=timedelta(hours=1)),
        mailer=_Mailer(),
        rate_limit_settings=RateLimitSettings(auth_per_minute=rate.get("auth", 1000)),
        **({"clock": clock} if clock else {}),
    )
    return app, engine


@pytest.fixture
def env(tmp_path):
    app, engine = _make(tmp_path)
    yield app, engine
    engine.dispose()


@pytest.fixture
def client(env):
    with TestClient(env[0]) as c:
        yield c


def _rows(engine):
    with engine.connect() as conn:
        return conn.execute(sqlalchemy.select(Feedback.__table__)).mappings().all()


def _login(client):
    token = client.get("/v1/auth/csrf").json()["csrf_token"]
    r = client.post("/v1/auth/signup", json={"email": "u@example.com", "password": PASSWORD},
                    headers={"X-CSRF-Token": token})
    assert r.status_code == 201
    return r.json()["user_id"], {"X-CSRF-Token": client.cookies.get("cz_csrf")}


def _mirror(monkeypatch):
    monkeypatch.setenv("CZ_MTG_FEEDBACK_GITHUB_TOKEN", "ghp_secret")
    monkeypatch.setenv("CZ_MTG_FEEDBACK_GITHUB_REPO", "owner/repo")


def test_anonymous_feedback_stored(client, env):
    r = client.post("/v1/feedback", json={**GOOD, "email": "a@example.com", "page": "/pricing.html"})
    assert r.status_code == 201 and r.json() == {"ok": True}
    (row,) = _rows(env[1])
    assert row["user_id"] is None
    assert row["email"] == "a@example.com"
    assert row["page"] == "/pricing.html"
    assert row["category"] == "bug"
    assert row["message"] == GOOD["message"]
    assert row["github_issue_url"] is None


def test_logged_in_feedback_records_user(client, env):
    user_id, headers = _login(client)
    r = client.post("/v1/feedback", json={**GOOD, "category": "idea"}, headers=headers)
    assert r.status_code == 201
    (row,) = _rows(env[1])
    assert row["user_id"] == user_id
    assert row["email"] is None


def test_message_is_trimmed_and_blank_optionals_become_null(client, env):
    r = client.post("/v1/feedback", json={**GOOD, "message": "   " + GOOD["message"] + "  \n",
                                          "email": "  ", "page": ""})
    assert r.status_code == 201
    (row,) = _rows(env[1])
    assert row["message"] == GOOD["message"]
    assert row["email"] is None and row["page"] is None


@pytest.mark.parametrize("body", [
    {"category": "nope", "message": "long enough message"},
    {"message": "long enough message"},
    {"category": "bug"},
    {"category": "bug", "message": "short"},
    {"category": "bug", "message": "   short   "},
    {"category": "bug", "message": "x" * 4001},
    {"category": "bug", "message": "long enough message", "email": "not-an-email"},
    {"category": "bug", "message": "long enough message", "email": "a@b@example.com"},
    {"category": "bug", "message": "long enough message", "email": "a" * 250 + "@example.com"},
    {"category": "bug", "message": "long enough message", "page": "/" + "p" * 300},
])
def test_validation_failures_store_nothing(client, env, body):
    assert client.post("/v1/feedback", json=body).status_code == 422
    assert _rows(env[1]) == []


def test_boundary_lengths_accepted(client, env):
    assert client.post("/v1/feedback", json={"category": "other", "message": "x" * 10}).status_code == 201
    assert client.post("/v1/feedback", json={"category": "other", "message": "x" * 4000,
                                             "page": "p" * 300}).status_code == 201
    assert len(_rows(env[1])) == 2


@respx.mock
def test_honeypot_stores_nothing_and_calls_nothing(client, env, monkeypatch):
    _mirror(monkeypatch)
    _, engine = env
    route = respx.post(ISSUES_URL).respond(201, json={"html_url": "x"})
    r = client.post("/v1/feedback", json={**GOOD, "website": "http://spam.example"})
    assert r.status_code == 201 and r.json() == {"ok": True}
    assert _rows(engine) == []
    assert not route.called


def test_csrf_required_with_session(client, env):
    _login(client)
    r = client.post("/v1/feedback", json=GOOD)
    assert r.status_code == 403
    r = client.post("/v1/feedback", json=GOOD, headers={"X-CSRF-Token": "wrong"})
    assert r.status_code == 403
    assert _rows(env[1]) == []


def test_rate_limited_in_auth_bucket(tmp_path):
    app, engine = _make(tmp_path, auth=2)
    try:
        with TestClient(app) as c:
            assert c.post("/v1/feedback", json=GOOD).status_code == 201
            assert c.post("/v1/feedback", json=GOOD).status_code == 201
            r = c.post("/v1/feedback", json=GOOD)
            assert r.status_code == 429
            assert "Retry-After" in r.headers
        assert len(_rows(engine)) == 2
    finally:
        engine.dispose()


def test_config_advertises_feedback(client):
    assert client.get("/v1/config").json()["feedback"] == {"enabled": True}


@respx.mock
def test_mirror_disabled_makes_no_http_call(client, env, monkeypatch):
    monkeypatch.setenv("CZ_MTG_FEEDBACK_GITHUB_TOKEN", "ghp_secret")  # repo missing
    route = respx.post(ISSUES_URL).respond(201, json={"html_url": "x"})
    _app, engine = env
    with TestClient(create_app(
            db_settings=DatabaseSettings(url=str(engine.url).replace("sqlite:", "sqlite+aiosqlite:")),
            auth_settings=AuthCookieSettings(secure=False, samesite="lax"),
            mailer=_Mailer(), rate_limit_settings=RateLimitSettings(auth_per_minute=1000))) as c:
        assert c.post("/v1/feedback", json=GOOD).status_code == 201
    assert not route.called


@respx.mock
def test_mirror_request_shape_and_url_stored(tmp_path, monkeypatch):
    _mirror(monkeypatch)
    app, engine = _make(tmp_path)
    route = respx.post(ISSUES_URL).respond(
        201, json={"html_url": "https://github.com/owner/repo/issues/7"})
    try:
        with TestClient(app) as c:
            user_id, headers = _login(c)
            body = {"category": "shop", "message": "Add shop X please\nsecond line",
                    "email": "secret@example.com", "page": "/decklist.html"}
            assert c.post("/v1/feedback", json=body, headers=headers).status_code == 201
        (row,) = _rows(engine)
        assert row["github_issue_url"] == "https://github.com/owner/repo/issues/7"
        req = route.calls.last.request
        assert req.headers["authorization"] == "Bearer ghp_secret"
        assert req.headers["accept"] == "application/vnd.github+json"
        assert req.headers["x-github-api-version"] == "2022-11-28"
        payload = json.loads(req.content)
        assert payload["title"] == "[shop] Add shop X please second line"
        assert payload["labels"] == ["feedback"]
        text = payload["body"]
        assert "```\nAdd shop X please\nsecond line\n```" in text
        assert "`/decklist.html`" in text
        assert "Logged in: yes" in text
        assert row["id"] in text
        assert "secret@example.com" not in text and "secret@example.com" not in payload["title"]
        assert user_id not in text
    finally:
        engine.dispose()


def test_title_truncated_to_60_chars():
    issue = build_issue(category="idea", message="a" * 100, page=None, logged_in=False, feedback_id="id1")
    assert issue["title"] == "[idea] " + "a" * 60
    assert "Logged in: no" in issue["body"]
    assert "Page:" not in issue["body"]


def test_fence_cannot_be_broken_out_of():
    msg = "``` \n@someone look\n````\n# heading ``````` end"
    issue = build_issue(category="bug", message=msg, page="/a`b``c`", logged_in=False, feedback_id="id1")
    lines = issue["body"].split("\n")
    assert lines[0] == "`" * 8
    closing = lines.index("`" * 8, 1)
    assert "@someone look" in lines[1:closing][1]
    assert all(not ln.startswith("`" * 8) for ln in lines[1:closing])
    assert "Page: ``` /a`b``c` ```" in issue["body"]  # fence longer than its longest run


@respx.mock
@pytest.mark.parametrize("failure", ["500", "transport", "badjson"])
def test_github_failure_keeps_row_and_logs_safely(tmp_path, monkeypatch, caplog, failure):
    _mirror(monkeypatch)
    app, engine = _make(tmp_path)
    if failure == "500":
        respx.post(ISSUES_URL).respond(500, json={"message": "boom"})
    elif failure == "transport":
        respx.post(ISSUES_URL).mock(side_effect=httpx.ConnectError("down"))
    else:
        respx.post(ISSUES_URL).respond(201, json={"nope": 1})
    try:
        with caplog.at_level(logging.WARNING), TestClient(app) as c:
            r = c.post("/v1/feedback", json={**GOOD, "message": "very private words here"})
        assert r.status_code == 201
        (row,) = _rows(engine)
        assert row["github_issue_url"] is None
        warnings = [rec.getMessage() for rec in caplog.records if "github mirror" in rec.getMessage()]
        assert len(warnings) == 1
        assert "ghp_secret" not in warnings[0] and "private words" not in warnings[0]
    finally:
        engine.dispose()


@pytest.mark.parametrize("repo", ["owner", "owner/repo/extra", "own er/repo", "owner/", "/repo", "o/r?x=1"])
def test_malformed_repo_raises_at_startup(tmp_path, monkeypatch, repo):
    monkeypatch.setenv("CZ_MTG_FEEDBACK_GITHUB_REPO", repo)
    with pytest.raises(ValueError, match="CZ_MTG_FEEDBACK_GITHUB_REPO"):
        _make(tmp_path)


def test_settings_from_env(monkeypatch):
    assert not FeedbackSettings.from_env().mirror_enabled
    _mirror(monkeypatch)
    assert FeedbackSettings.from_env().mirror_enabled


def test_account_deletion_anonymizes_feedback(client, env):
    _user_id, headers = _login(client)
    client.post("/v1/feedback", json={**GOOD, "email": "u@example.com"}, headers=headers)
    other = TestClient(env[0])
    with other:
        other.post("/v1/feedback", json=GOOD)
    r = client.post("/v1/auth/account/delete", json={"password": PASSWORD}, headers=headers)
    assert r.status_code == 204
    rows = _rows(env[1])
    assert len(rows) == 2
    assert all(row["user_id"] is None and row["email"] is None for row in rows)
    assert {row["message"] for row in rows} == {GOOD["message"]}


class _Now:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 2, 23, 59, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def test_daily_cap_blocks_and_resets_next_utc_day(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback_module, "MAX_FEEDBACK_PER_DAY", 3)
    now = _Now()
    app, engine = _make(tmp_path, clock=now)
    try:
        with TestClient(app) as c:
            for _ in range(3):
                assert c.post("/v1/feedback", json=GOOD).status_code == 201
            r = c.post("/v1/feedback", json=GOOD)
            assert r.status_code == 429
            assert r.json() == {"detail": "feedback temporarily unavailable"}
            assert len(_rows(engine)) == 3
            # honeypot is unaffected
            assert c.post("/v1/feedback", json={**GOOD, "website": "x"}).status_code == 201
            assert len(_rows(engine)) == 3
            now.now += timedelta(minutes=2)  # next UTC day
            assert c.post("/v1/feedback", json=GOOD).status_code == 201
            assert len(_rows(engine)) == 4
    finally:
        engine.dispose()


@respx.mock
def test_cap_hit_makes_no_github_call(tmp_path, monkeypatch):
    _mirror(monkeypatch)
    monkeypatch.setattr(feedback_module, "MAX_FEEDBACK_PER_DAY", 1)
    monkeypatch.setattr(feedback_module, "MAX_ISSUES_PER_DAY", 5)
    route = respx.post(ISSUES_URL).respond(201, json={"html_url": "https://github.com/owner/repo/issues/1"})
    app, engine = _make(tmp_path, clock=_Now())
    try:
        with TestClient(app) as c:
            assert c.post("/v1/feedback", json=GOOD).status_code == 201
            assert c.post("/v1/feedback", json=GOOD).status_code == 429
        assert route.call_count == 1
        assert len(_rows(engine)) == 1
    finally:
        engine.dispose()


@respx.mock
def test_issue_cap_mirrors_only_first_rows_of_day(tmp_path, monkeypatch):
    _mirror(monkeypatch)
    monkeypatch.setattr(feedback_module, "MAX_ISSUES_PER_DAY", 2)
    route = respx.post(ISSUES_URL).respond(201, json={"html_url": "https://github.com/owner/repo/issues/1"})
    app, engine = _make(tmp_path, clock=_Now())
    try:
        with TestClient(app) as c:
            for _ in range(2):
                assert c.post("/v1/feedback", json=GOOD).status_code == 201
            assert route.call_count == 2
            assert c.post("/v1/feedback", json=GOOD).status_code == 201
            assert route.call_count == 2
        rows = _rows(engine)
        assert len(rows) == 3
        assert sorted(r["github_issue_url"] is None for r in rows) == [False, False, True]
    finally:
        engine.dispose()
