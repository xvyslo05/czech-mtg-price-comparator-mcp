"""``?lang=en``: e-mails, Google and billing return pages of the English site; ``GET /v1/fx``."""
from __future__ import annotations

from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from cz_mtg_compare import fx
from cz_mtg_compare.web.lang import parse_lang
from cz_mtg_compare.web.mailer import SmtpMailer
from cz_mtg_compare.web.oauth_google import GoogleUserInfo

from ._web_env import PASSWORD, Env
from .test_web_billing import FakeProvider
from .test_web_oauth_google import _build_app, _RecordingGoogleOAuthClient

BASE = "http://127.0.0.1:5173"  # loopback: a public host would trigger the production guard


@pytest.fixture(autouse=True)
def _public_url(monkeypatch):
    monkeypatch.delenv("CZ_MTG_EUR_TO_CZK", raising=False)
    monkeypatch.setenv("CZ_MTG_PUBLIC_BASE_URL", BASE)


@pytest.fixture
def outbox(monkeypatch):
    sent = []

    def record(self, msg):
        sent.append((msg["Subject"], msg.get_content()))

    monkeypatch.setattr(SmtpMailer, "_send_blocking", record)
    monkeypatch.setenv("CZ_MTG_SMTP_HOST", "smtp.test")
    monkeypatch.setenv("CZ_MTG_SMTP_FROM", "noreply@test")
    return sent


def test_only_en_is_english():
    assert [parse_lang(v) for v in ("en", "cs", "de", "EN", "", None)] == ["en", "cs", "cs", "cs", "cs", "cs"]


@pytest.mark.parametrize(
    ("query", "verify_subject", "verify_link", "reset_subject", "reset_link"),
    [
        ("", "Card Tutor – ověření e-mailu", f"{BASE}/verify?token=",
         "Card Tutor – obnovení hesla", f"{BASE}/reset?token="),
        ("?lang=xx", "Card Tutor – ověření e-mailu", f"{BASE}/verify?token=",
         "Card Tutor – obnovení hesla", f"{BASE}/reset?token="),
        ("?lang=en", "Card Tutor – verify your email", f"{BASE}/en/auth.html?action=verify&token=",
         "Card Tutor – reset your password", f"{BASE}/en/auth.html?action=reset&token="),
    ],
)
def test_signup_and_reset_mail_language(
    tmp_path, outbox, query, verify_subject, verify_link, reset_subject, reset_link
):
    app, *_ = _build_app(tmp_path, oauth_client=None)
    with TestClient(app) as client:
        token = client.get("/v1/auth/csrf").json()["csrf_token"]
        r = client.post(f"/v1/auth/signup{query}", json={"email": "a@example.com", "password": PASSWORD},
                        headers={"X-CSRF-Token": token})
        assert r.status_code == 201
        token = client.get("/v1/auth/csrf").json()["csrf_token"]
        r = client.post(f"/v1/auth/password/forgot{query}", json={"email": "a@example.com"},
                        headers={"X-CSRF-Token": token})
        assert r.status_code == 202
    (subject_1, body_1), (subject_2, body_2) = outbox
    assert subject_1 == verify_subject and verify_link in body_1
    assert subject_2 == reset_subject and reset_link in body_2


def test_resent_verification_mail_language(tmp_path, outbox):
    app, *_ = _build_app(tmp_path, oauth_client=None)
    with patch("cz_mtg_compare.web.app.may_send_verification", return_value=True), TestClient(app) as client:
        token = client.get("/v1/auth/csrf").json()["csrf_token"]
        client.post("/v1/auth/signup", json={"email": "b@example.com", "password": PASSWORD},
                    headers={"X-CSRF-Token": token})
        token = client.get("/v1/auth/csrf").json()["csrf_token"]
        r = client.post("/v1/auth/verify/request?lang=en", headers={"X-CSRF-Token": token})
        assert r.json() == {"sent": True}
    assert [subject for subject, _ in outbox] == [
        "Card Tutor – ověření e-mailu", "Card Tutor – verify your email",
    ]


@pytest.mark.parametrize(("query", "prefix"), [("", ""), ("?lang=en", "/en"), ("?lang=//evil", "")])
def test_google_returns_to_the_language_it_started_in(tmp_path, query, prefix):
    stub = _RecordingGoogleOAuthClient(
        info=GoogleUserInfo(provider_user_id="g-1", email="g@example.com", email_verified=True)
    )
    app, *_ = _build_app(tmp_path, oauth_client=stub)
    origin = "http://localhost:8080"
    with TestClient(app, follow_redirects=False) as client:
        def start() -> str:
            location = client.get(f"/v1/auth/oauth/google/start{query}").headers["location"]
            return parse_qs(urlsplit(location).query)["state"][0]

        state = start()
        assert len(state) <= 64  # sessions.oauth_state column
        r = client.get(f"/v1/auth/oauth/google/callback?error=access_denied&state={state}")
        assert r.headers["location"] == f"{origin}{prefix}/auth.html?oauth_error=cancelled"
        # The same callback again: its state is spent, the language of the error page stays.
        r = client.get(f"/v1/auth/oauth/google/callback?code=c&state={state}")
        assert r.headers["location"] == f"{origin}{prefix}/auth.html?oauth_error=failed"
        r = client.get(f"/v1/auth/oauth/google/callback?code=c&state={start()}")
        assert r.headers["location"] == f"{origin}{prefix}/"


@pytest.mark.parametrize(("query", "prefix"), [("", ""), ("?lang=en", "/en")])
async def test_billing_return_pages(tmp_path, query, prefix):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        c, _uid = await env.user()
        assert (await c.post(f"/v1/billing/checkout{query}", json={"plan": "premium"})).status_code == 200
        assert (await c.post(f"/v1/billing/portal{query}")).status_code == 200
    call = prov.checkout_calls[0]
    assert call["success_url"].startswith(f"{BASE}{prefix}/account.html?billing=success&")
    assert call["cancel_url"] == f"{BASE}{prefix}/pricing.html?billing=cancelled"
    assert prov.portal_calls[0]["return_url"] == f"{BASE}{prefix}/account.html"


@pytest.mark.parametrize(("fetched", "expected"), [({"EUR": 24.31}, 24.31), (None, None)])
def test_fx_endpoint_never_serves_the_static_estimate(tmp_path, monkeypatch, fetched, expected):
    async def fetch():
        return fetched

    fx._reset_cache()
    monkeypatch.setattr(fx, "_fetch_cnb", fetch)
    app, *_ = _build_app(tmp_path, oauth_client=None)
    try:
        with TestClient(app) as client:
            r = client.get("/v1/fx")
        assert (r.status_code, r.json()) == (200, {"eur_czk": expected})
    finally:
        fx._reset_cache()


async def test_published_rate_prefers_the_env_override(monkeypatch):
    monkeypatch.setenv("CZ_MTG_EUR_TO_CZK", "25.5")
    assert await fx.published_rate_to_czk("eur") == 25.5
