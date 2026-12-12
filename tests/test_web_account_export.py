"""GET /v1/auth/account/export: content, secrets stay out, auth and rate limit."""
from __future__ import annotations

import json

import sqlalchemy

from cz_mtg_compare.db.models import (
    EmailVerificationToken,
    Feedback,
    OAuthIdentity,
    SearchUsage,
    Session,
    User,
)

from ._web_env import Env, utc

EXPORT = "/v1/auth/account/export"


def _insert(env: Env, model, **values) -> None:
    with env.engine.begin() as conn:
        conn.execute(sqlalchemy.insert(model.__table__).values(**values))


async def test_export_content_and_no_secrets(tmp_path):
    async with Env(tmp_path) as env:
        c, uid = await env.user("owner@example.com")
        _, other_uid = await env.user("other@example.com", ip="203.0.113.9")
        now = env.clock.now
        _insert(env, OAuthIdentity, id="i1", provider="google", provider_user_id="google-subject-1",
                user_id=uid, email="owner.g@example.com", created_at=now, updated_at=now)
        for user_id, label in ((uid, "Sol Ring"), (other_uid, "Other Card")):
            _insert(env, SearchUsage, id=f"u-{user_id}", subject=f"user:{user_id}", user_id=user_id,
                    day=now.date(), kind="card", key=f"secret-key-{label}", label=label, created_at=now)
        _insert(env, SearchUsage, id="anon", subject="ip:abcdef0123456789", user_id=None,
                day=now.date(), kind="card", key="anon-key", label="Anon Card", created_at=now)
        for user_id, msg in ((uid, "great site"), (other_uid, "other message")):
            _insert(env, Feedback, id=f"f-{user_id}", user_id=user_id, email="fb@example.com",
                    category="idea", message=msg, page="/compare", created_at=now)
        env.set_subscription(uid, plan="premium", status="active", sub_id="sub_123", customer_id="cus_123")

        r = await c.get(EXPORT)
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/json")
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["content-disposition"] == 'attachment; filename="cardtutor-export-2026-12-01.json"'
        data = r.json()
        assert list(data) == ["exported_at", "account", "login_methods", "sessions",
                              "email_tokens", "search_history", "subscription", "saved_lists",
                              "feedback"]
        assert data["exported_at"] == "2026-12-01T10:00:00Z"
        assert data["account"]["email"] == "owner@example.com"
        assert data["account"]["user_id"] == uid
        assert data["account"]["email_verified"] is True
        assert data["login_methods"]["password_set"] is True
        assert data["login_methods"]["oauth"] == [
            {"provider": "google", "provider_user_id": "google-subject-1", "email": "owner.g@example.com",
             "linked_at": "2026-12-01T10:00:00Z"}
        ]
        assert len(data["sessions"]) == 1
        assert set(data["sessions"][0]) == {"created_at", "last_seen_at", "expires_at"}
        assert data["search_history"] == [
            {"day": "2026-12-01", "kind": "card", "text": "Sol Ring", "searched_at": "2026-12-01T10:00:00Z"}
        ]
        assert data["subscription"]["plan"] == "premium"
        assert data["subscription"]["stripe_customer_id"] == "cus_123"
        assert data["subscription"]["stripe_subscription_id"] == "sub_123"
        assert [f["message"] for f in data["feedback"]] == ["great site"]
        assert data["saved_lists"] == []
        assert data["feedback"][0]["category"] == "idea"

        # Everything that must never leave: assert on the serialized body.
        with env.engine.connect() as conn:
            forbidden = [
                conn.execute(sqlalchemy.select(User.__table__.c.password_hash)
                             .where(User.__table__.c.id == uid)).scalar_one(),
                c.cookies.get("cz_session"), c.cookies.get("cz_csrf"),
                "secret-key-Sol Ring", "ip:abcdef0123456789",
                other_uid, "other@example.com", "Other Card", "other message", "Anon Card",
            ]
            forbidden += [row[0] for row in conn.execute(sqlalchemy.select(Session.__table__.c.id))]
            forbidden += [row[0] for row in conn.execute(sqlalchemy.select(Session.__table__.c.csrf_token))]
            forbidden += [row[0] for row in conn.execute(
                sqlalchemy.select(EmailVerificationToken.__table__.c.token_hash))]
            forbidden += [row[0] for row in conn.execute(sqlalchemy.select(SearchUsage.__table__.c.subject))]
        assert len(forbidden) > 8
        for secret in forbidden:
            assert secret, "fixture should provide a value"
            assert secret not in r.text, secret
        for word in ("password_hash", "csrf", "token_hash", "\"subject\"", "oauth_state", "\"key\""):
            assert word not in json.dumps(data).replace("password_set", ""), word


async def test_export_requires_a_session(tmp_path):
    async with Env(tmp_path) as env:
        anon = env.client()
        r = await anon.get(EXPORT)
        assert r.status_code == 401
        assert r.headers["cache-control"] == "no-store"
        await anon.get("/v1/auth/csrf")  # anonymous session, no user
        assert (await anon.get(EXPORT)).status_code == 401


async def test_export_rate_limit_per_user_and_hour(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user("a@example.com")
        b, _ = await env.user("b@example.com", ip="203.0.113.9")
        for _ in range(5):
            assert (await c.get(EXPORT)).status_code == 200
        r = await c.get(EXPORT)
        assert r.status_code == 429
        assert 1 <= int(r.headers["retry-after"]) <= 3600
        assert (await b.get(EXPORT)).status_code == 200  # another user is unaffected


async def test_export_oauth_only_user(tmp_path):
    async with Env(tmp_path) as env:
        c, uid = await env.user("g@example.com")
        now = env.clock.now
        with env.engine.begin() as conn:
            conn.execute(sqlalchemy.update(User.__table__).where(User.__table__.c.id == uid)
                         .values(password_hash=None))
        _insert(env, OAuthIdentity, id="i1", provider="google", provider_user_id="sub-x",
                user_id=uid, email="g@example.com", created_at=now, updated_at=now)
        data = (await c.get(EXPORT)).json()
        assert data["login_methods"]["password_set"] is False
        assert [o["provider"] for o in data["login_methods"]["oauth"]] == ["google"]


async def test_export_user_without_history(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user("new@example.com")
        env.clock.advance(minutes=5)
        data = (await c.get(EXPORT)).json()
        assert data["search_history"] == []
        assert data["feedback"] == []
        assert data["subscription"] is None
        assert data["login_methods"]["oauth"] == []
        assert data["exported_at"] == utc(2026, 12, 1, 10, 5).isoformat().replace("+00:00", "Z")


async def test_export_refuses_cross_site_navigation_without_counting(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user("x@example.com")
        for site in ("cross-site", "same-site"):
            r = await c.get(EXPORT, headers={"Sec-Fetch-Site": site})
            assert r.status_code == 403 and r.json() == {"detail": "cross-site request"}
        for _ in range(5):  # none of the refusals used the budget
            assert (await c.get(EXPORT, headers={"Sec-Fetch-Site": "same-origin"})).status_code == 200
        assert (await c.get(EXPORT, headers={"Sec-Fetch-Site": "none"})).status_code == 429


async def test_export_second_session_shares_the_hourly_limit(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user("two@example.com")
        c2 = env.client(ip="203.0.113.77")
        token = (await c2.get("/v1/auth/csrf")).json()["csrf_token"]
        r = await c2.post("/v1/auth/login", json={"email": "two@example.com", "password": "longpassword"},
                          headers={"X-CSRF-Token": token})
        assert r.status_code == 200
        for _ in range(3):
            assert (await c.get(EXPORT)).status_code == 200
        for _ in range(2):
            assert (await c2.get(EXPORT)).status_code == 200
        assert (await c.get(EXPORT)).status_code == 429
        assert (await c2.get(EXPORT)).status_code == 429


async def test_export_for_a_deleted_user_is_401(tmp_path):
    async with Env(tmp_path) as env:
        c, uid = await env.user("gone@example.com")
        with env.engine.begin() as conn:
            conn.execute(sqlalchemy.delete(User.__table__).where(User.__table__.c.id == uid))
        assert (await c.get(EXPORT)).status_code == 401


async def test_export_feedback_linked_by_verified_email_only(tmp_path):
    async with Env(tmp_path) as env:
        now = env.clock.now
        for n, (verified, email) in enumerate(((True, "Fb@Example.com"), (False, "fb2@example.com"))):
            c, uid = await env.user(email.lower(), verified=verified, ip=f"203.0.113.{20 + n}")
            _insert(env, Feedback, id=f"anon-{n}", user_id=None, email=email.upper(), category="bug",
                    message=f"anonymous {n}", page=None, github_issue_url="https://example.com/issues/1",
                    created_at=now)
            _insert(env, Feedback, id=f"own-{n}", user_id=uid, email=None, category="idea",
                    message=f"own {n}", page=None, github_issue_url=None, created_at=now)
            _insert(env, Feedback, id=f"stranger-{n}", user_id=None, email="stranger@example.com",
                    category="idea", message="stranger", page=None, github_issue_url=None, created_at=now)
            fb = {f["message"]: f for f in (await c.get(EXPORT)).json()["feedback"]}
            assert "stranger" not in fb
            assert fb[f"own {n}"]["linked_by"] == "account"
            if verified:
                assert fb["anonymous 0"]["linked_by"] == "email"
                assert fb["anonymous 0"]["published_url"] == "https://example.com/issues/1"
            else:
                assert f"anonymous {n}" not in fb


async def test_export_has_provider_subject_and_token_times_without_hashes(tmp_path):
    async with Env(tmp_path) as env:
        c, uid = await env.user("tok@example.com")
        now = env.clock.now
        _insert(env, OAuthIdentity, id="i1", provider="google", provider_user_id="sub-42",
                user_id=uid, email="tok@example.com", created_at=now, updated_at=now)
        data = (await c.get(EXPORT)).json()
        assert data["login_methods"]["oauth"][0]["provider_user_id"] == "sub-42"
        assert [t["kind"] for t in data["email_tokens"]] == ["verify"]  # the signup token
        assert set(data["email_tokens"][0]) == {"kind", "created_at", "expires_at", "used_at"}
        with env.engine.connect() as conn:
            hashes = [r[0] for r in conn.execute(
                sqlalchemy.select(EmailVerificationToken.__table__.c.token_hash))]
        assert hashes and all(h not in json.dumps(data) for h in hashes)
