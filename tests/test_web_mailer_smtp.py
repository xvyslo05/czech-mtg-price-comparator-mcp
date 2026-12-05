"""SmtpMailer composition and mailer_from_env selection (no network)."""

from __future__ import annotations

import ssl
from unittest.mock import MagicMock, patch

import pytest

from cz_mtg_compare.web.mailer import LoggingMailer, SmtpMailer, mailer_from_env

SMTP_ENV = [
    "CZ_MTG_SMTP_HOST",
    "CZ_MTG_SMTP_PORT",
    "CZ_MTG_SMTP_USER",
    "CZ_MTG_SMTP_PASSWORD",
    "CZ_MTG_SMTP_FROM",
    "CZ_MTG_SMTP_SECURITY",
]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in SMTP_ENV:
        monkeypatch.delenv(name, raising=False)


def _client_mock(cls):
    client = cls.return_value
    client.__enter__.return_value = client  # like smtplib: __enter__ returns self
    client.__exit__.return_value = False
    return client


def _assert_verifying(context):
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


async def test_verification_message_composition():
    mailer = SmtpMailer(host="smtp.test", port=587, sender="noreply@test")
    with patch("cz_mtg_compare.web.mailer.smtplib.SMTP") as smtp:
        client = _client_mock(smtp)
        await mailer.send_verification_email(to="a@b.cz", verification_url="https://x/verify?token=T1")
    msg = client.send_message.call_args.args[0]
    assert msg["To"] == "a@b.cz"
    assert msg["From"] == "noreply@test"
    assert msg["Subject"] == "Card Tutor – ověření e-mailu"
    assert "https://x/verify?token=T1" in msg.get_content()


async def test_reset_message_composition():
    mailer = SmtpMailer(host="smtp.test", port=587, sender="noreply@test")
    with patch("cz_mtg_compare.web.mailer.smtplib.SMTP") as smtp:
        client = _client_mock(smtp)
        await mailer.send_password_reset_email(to="a@b.cz", reset_url="https://x/reset?token=T2")
    msg = client.send_message.call_args.args[0]
    assert msg["Subject"] == "Card Tutor – obnovení hesla"
    assert "https://x/reset?token=T2" in msg.get_content()


async def test_starttls_branch_logs_in_when_user_set():
    mailer = SmtpMailer(host="h", port=587, sender="f@t", user="u", password="p")
    with patch("cz_mtg_compare.web.mailer.smtplib.SMTP") as smtp:
        client = _client_mock(smtp)
        await mailer.send_password_reset_email(to="a@b.cz", reset_url="u")
    smtp.assert_called_once_with("h", 587, timeout=15)
    client.starttls.assert_called_once()
    _assert_verifying(client.starttls.call_args.kwargs.get("context"))
    client.login.assert_called_once_with("u", "p")


async def test_ssl_branch():
    mailer = SmtpMailer(host="h", port=465, sender="f@t", security="ssl")
    with patch("cz_mtg_compare.web.mailer.smtplib.SMTP_SSL") as smtp_ssl, patch(
        "cz_mtg_compare.web.mailer.smtplib.SMTP"
    ) as smtp:
        client = _client_mock(smtp_ssl)
        await mailer.send_password_reset_email(to="a@b.cz", reset_url="u")
    assert smtp_ssl.call_args.args == ("h", 465)
    assert smtp_ssl.call_args.kwargs["timeout"] == 15
    _assert_verifying(smtp_ssl.call_args.kwargs.get("context"))
    smtp.assert_not_called()
    client.starttls.assert_not_called()
    client.login.assert_not_called()
    client.send_message.assert_called_once()


async def test_none_branch_skips_starttls():
    mailer = SmtpMailer(host="h", port=25, sender="f@t", security="none")
    with patch("cz_mtg_compare.web.mailer.smtplib.SMTP") as smtp:
        client = _client_mock(smtp)
        await mailer.send_password_reset_email(to="a@b.cz", reset_url="u")
    client.starttls.assert_not_called()
    client.send_message.assert_called_once()


def test_constructor_does_not_connect():
    with patch("cz_mtg_compare.web.mailer.smtplib.SMTP") as smtp:
        SmtpMailer(host="h", port=587, sender="f@t")
    smtp.assert_not_called()


def test_from_env_defaults_to_logging():
    assert isinstance(mailer_from_env(), LoggingMailer)


def test_from_env_needs_host_and_from(monkeypatch):
    monkeypatch.setenv("CZ_MTG_SMTP_HOST", "h")
    assert isinstance(mailer_from_env(), LoggingMailer)


def test_from_env_builds_smtp_with_defaults(monkeypatch):
    monkeypatch.setenv("CZ_MTG_SMTP_HOST", "h")
    monkeypatch.setenv("CZ_MTG_SMTP_FROM", "f@t")
    mailer = mailer_from_env()
    assert isinstance(mailer, SmtpMailer)
    assert (mailer.port, mailer.security, mailer.user) == (587, "starttls", None)


def test_from_env_ssl_default_port(monkeypatch):
    monkeypatch.setenv("CZ_MTG_SMTP_HOST", "h")
    monkeypatch.setenv("CZ_MTG_SMTP_FROM", "f@t")
    monkeypatch.setenv("CZ_MTG_SMTP_SECURITY", "ssl")
    assert mailer_from_env().port == 465


def test_from_env_bad_values_raise(monkeypatch):
    monkeypatch.setenv("CZ_MTG_SMTP_HOST", "h")
    monkeypatch.setenv("CZ_MTG_SMTP_FROM", "f@t")
    monkeypatch.setenv("CZ_MTG_SMTP_SECURITY", "tls")
    with pytest.raises(ValueError):
        mailer_from_env()
    monkeypatch.setenv("CZ_MTG_SMTP_SECURITY", "starttls")
    monkeypatch.setenv("CZ_MTG_SMTP_PORT", "abc")
    with pytest.raises(ValueError):
        mailer_from_env()
