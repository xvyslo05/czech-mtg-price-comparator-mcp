"""Outbound mail.

A thin pluggable interface so the rest of the codebase never imports an
SMTP client directly. ``mailer_from_env()`` returns the built-in
``SmtpMailer`` when ``CZ_MTG_SMTP_HOST`` and ``CZ_MTG_SMTP_FROM`` are set,
else a ``LoggingMailer`` that emits the message to the log — good enough
for dev / staging and for the CI smoke suite. Other providers (SES,
Resend) can be passed to ``create_app(mailer=...)``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import smtplib
import ssl
from collections.abc import Callable
from datetime import UTC, date, datetime
from email.message import EmailMessage
from typing import Protocol

from .lang import Lang

log = logging.getLogger(__name__)


class Mailer(Protocol):
    """Anything that can asynchronously send the account emails.

    Kept as a Protocol so callers don't have to subclass — a recording
    fake in tests is a one-liner.
    """

    async def send_verification_email(
        self, *, to: str, verification_url: str, lang: Lang = "cs"
    ) -> None: ...

    async def send_password_reset_email(
        self, *, to: str, reset_url: str, lang: Lang = "cs"
    ) -> None: ...


class LoggingMailer:
    """Default mailer. Writes the verification URL to the logger at INFO.

    Wins for local dev: the operator can copy the URL from stdout
    without setting up SMTP. Loses in production where mails actually
    need to be delivered — swap it for a real Mailer there.
    """

    async def send_verification_email(
        self, *, to: str, verification_url: str, lang: Lang = "cs"
    ) -> None:
        log.info("verification email: to=%s url=%s", to, verification_url)

    async def send_password_reset_email(
        self, *, to: str, reset_url: str, lang: Lang = "cs"
    ) -> None:
        log.info("password reset email: to=%s url=%s", to, reset_url)


class MailBudget:
    """Process-wide daily budget for verification and password-reset mails
    (UTC day). In memory: resets on restart and is per worker process."""

    def __init__(self, limit: int = 500, clock: Callable[[], datetime] | None = None) -> None:
        self.limit = limit
        self.clock = clock or (lambda: datetime.now(UTC))
        self._day: date | None = None
        self._spent = 0

    @classmethod
    def from_env(cls, clock: Callable[[], datetime] | None = None) -> MailBudget:
        raw = os.environ.get("CZ_MTG_MAIL_DAILY_BUDGET")
        try:
            limit = int(raw) if raw is not None else 500
            if limit < 1:
                raise ValueError
        except ValueError as exc:
            raise ValueError("CZ_MTG_MAIL_DAILY_BUDGET must be a positive integer") from exc
        return cls(limit, clock)

    def _roll(self) -> None:
        today = self.clock().astimezone(UTC).date()
        if self._day != today:
            self._day, self._spent = today, 0

    def available(self) -> bool:
        self._roll()
        return self._spent < self.limit

    def spend(self) -> bool:
        """Take one mail from today's budget; False when it is exhausted."""
        if not self.available():
            return False
        self._spent += 1
        return True


# (subject, body) per language; ``{url}`` is the one-time link.
_VERIFICATION_TEXTS: dict[Lang, tuple[str, str]] = {
    "cs": (
        "Card Tutor – ověření e-mailu",
        "Ahoj,\n\n"
        "pro ověření e-mailu otevři tento odkaz:\n"
        "{url}\n\n"
        "Pokud sis účet nezakládal(a), tento e-mail ignoruj.\n",
    ),
    "en": (
        "Card Tutor – verify your email",
        "Hi,\n\n"
        "to verify your email address, open this link:\n"
        "{url}\n\n"
        "If you did not create an account, ignore this email.\n",
    ),
}
_RESET_TEXTS: dict[Lang, tuple[str, str]] = {
    "cs": (
        "Card Tutor – obnovení hesla",
        "Ahoj,\n\n"
        "pro nastavení nového hesla otevři tento odkaz:\n"
        "{url}\n\n"
        "Pokud jsi o obnovení hesla nežádal(a), tento e-mail ignoruj.\n",
    ),
    "en": (
        "Card Tutor – reset your password",
        "Hi,\n\n"
        "to set a new password, open this link:\n"
        "{url}\n\n"
        "If you did not ask for a password reset, ignore this email.\n",
    ),
}

_SECURITY_MODES = ("starttls", "ssl", "none")
_SMTP_TIMEOUT_SECONDS = 15


class SmtpMailer:
    """Plain-text mail over SMTP using the stdlib client.

    The constructor never connects (``create_app()`` runs at import
    time); each send opens a connection in a worker thread. Errors
    propagate to the caller. The message body, URL and password are
    never logged.
    """

    def __init__(
        self,
        *,
        host: str,
        port: int,
        sender: str,
        user: str | None = None,
        password: str | None = None,
        security: str = "starttls",
    ) -> None:
        if security not in _SECURITY_MODES:
            raise ValueError(f"CZ_MTG_SMTP_SECURITY must be one of {', '.join(_SECURITY_MODES)}")
        self.host = host
        self.port = port
        self.sender = sender
        self.user = user
        self.password = password
        self.security = security

    def _message(self, *, to: str, subject: str, body: str) -> EmailMessage:
        msg = EmailMessage()
        msg["From"] = self.sender
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body)
        return msg

    def _send_blocking(self, msg: EmailMessage) -> None:
        # Default context verifies the server certificate and hostname; the
        # stdlib's own default for smtplib is unverified.
        context = ssl.create_default_context()
        if self.security == "ssl":
            client = smtplib.SMTP_SSL(
                self.host, self.port, timeout=_SMTP_TIMEOUT_SECONDS, context=context
            )
        else:
            client = smtplib.SMTP(self.host, self.port, timeout=_SMTP_TIMEOUT_SECONDS)
        with client:
            if self.security == "starttls":
                client.starttls(context=context)
            if self.user:
                client.login(self.user, self.password or "")
            client.send_message(msg)

    async def send_verification_email(
        self, *, to: str, verification_url: str, lang: Lang = "cs"
    ) -> None:
        subject, body = _VERIFICATION_TEXTS[lang]
        msg = self._message(to=to, subject=subject, body=body.format(url=verification_url))
        await asyncio.to_thread(self._send_blocking, msg)

    async def send_password_reset_email(
        self, *, to: str, reset_url: str, lang: Lang = "cs"
    ) -> None:
        subject, body = _RESET_TEXTS[lang]
        msg = self._message(to=to, subject=subject, body=body.format(url=reset_url))
        await asyncio.to_thread(self._send_blocking, msg)


def mailer_from_env() -> Mailer:
    """``SmtpMailer`` when ``CZ_MTG_SMTP_HOST`` and ``CZ_MTG_SMTP_FROM`` are
    set, else ``LoggingMailer``. Raises ``ValueError`` on a bad
    ``CZ_MTG_SMTP_SECURITY`` or ``CZ_MTG_SMTP_PORT`` so misconfiguration
    fails at startup."""
    host = os.environ.get("CZ_MTG_SMTP_HOST")
    sender = os.environ.get("CZ_MTG_SMTP_FROM")
    if not host or not sender:
        return LoggingMailer()
    security = os.environ.get("CZ_MTG_SMTP_SECURITY", "starttls")
    if security not in _SECURITY_MODES:
        raise ValueError(f"CZ_MTG_SMTP_SECURITY must be one of {', '.join(_SECURITY_MODES)}")
    raw_port = os.environ.get("CZ_MTG_SMTP_PORT")
    try:
        port = int(raw_port) if raw_port else (465 if security == "ssl" else 587)
    except ValueError as exc:
        raise ValueError("CZ_MTG_SMTP_PORT must be an integer") from exc
    return SmtpMailer(
        host=host,
        port=port,
        sender=sender,
        user=os.environ.get("CZ_MTG_SMTP_USER") or None,
        password=os.environ.get("CZ_MTG_SMTP_PASSWORD") or None,
        security=security,
    )
