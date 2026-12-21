"""Email verification token lifecycle.

Plaintext tokens never live in the DB — only SHA-256 digests. That keeps
a backup leak from yielding live tokens, while still letting confirm
look up a row in O(1) (the hash is indexed and unique). Tokens are
single-use (``used_at`` is set on confirm) and short-lived (default 24h,
overridable via env).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from collections import deque
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import EmailVerificationToken, User
from .lang import Lang, site_prefix
from .mailer import Mailer

TOKEN_BYTES = 32

TOKEN_TTL_ENV = "CZ_MTG_EMAIL_VERIFY_TTL_SECONDS"
PUBLIC_BASE_URL_ENV = "CZ_MTG_PUBLIC_BASE_URL"

_DEFAULT_TTL_SECONDS = 60 * 60 * 24  # 24h

# Per user: at most one verification mail per cooldown and MAX_PER_DAY in any
# rolling 24 hours (every issued token counts, used or not).
RESEND_COOLDOWN = timedelta(seconds=120)
MAX_PER_DAY = 5


def token_ttl() -> timedelta:
    raw = os.environ.get(TOKEN_TTL_ENV)
    try:
        seconds = int(raw) if raw else _DEFAULT_TTL_SECONDS
        if seconds <= 0:
            seconds = _DEFAULT_TTL_SECONDS
    except ValueError:
        seconds = _DEFAULT_TTL_SECONDS
    return timedelta(seconds=seconds)


def public_base_url() -> str:
    """Where verification links should point. Dev default is the local
    server; production sets ``CZ_MTG_PUBLIC_BASE_URL`` to the deployed
    host (e.g. https://card-compare.cz)."""
    return os.environ.get(PUBLIC_BASE_URL_ENV, "http://localhost:8080").rstrip("/")


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def issue_token(db: AsyncSession, user: User) -> str:
    """Insert a new verification token row for the user. Returns the
    *plaintext* token — the caller emails it to the user. Only the hash
    is persisted."""
    raw = secrets.token_urlsafe(TOKEN_BYTES)
    row = EmailVerificationToken(
        user_id=user.id,
        token_hash=_hash_token(raw),
        expires_at=_utcnow() + token_ttl(),
    )
    db.add(row)
    await db.flush()
    return raw


class AddressMailCap:
    """In-memory, per-process cap on verification mails per address: it
    survives account deletion (the per-user DB rules do not). Keys are HMACs
    of the lowercased address, so no address is kept; reset on restart.

    ``allow`` checks and records in one synchronous step (no await), so
    parallel requests cannot both pass."""

    def __init__(
        self,
        max_per_day: int = MAX_PER_DAY,
        max_keys: int = 10_000,
        clock=time.monotonic,
    ) -> None:
        self.max_per_day = max_per_day
        self.max_keys = max_keys
        self.clock = clock
        self._key = secrets.token_bytes(16)
        # per key: (time, was_resend) of each mail in the last 24 hours
        self._sent: dict[str, deque[tuple[float, bool]]] = {}

    def allow(self, address: str, *, cooldown: float = 0.0) -> bool:
        """``cooldown`` > 0 marks a resend: it also needs the last *resend*
        to be older than that (the signup mail does not count)."""
        now = self.clock()
        key = hmac.new(self._key, address.lower().encode(), hashlib.sha256).hexdigest()
        sent = self._sent.get(key)
        if sent is None:
            if len(self._sent) >= self.max_keys:
                self._sent = {
                    k: v for k, v in self._sent.items() if v[-1][0] > now - 86400
                }
                while len(self._sent) >= self.max_keys:
                    del self._sent[next(iter(self._sent))]
            sent = self._sent[key] = deque()
        while sent and sent[0][0] <= now - 86400:
            sent.popleft()
        if len(sent) >= self.max_per_day or any(
            resend and t > now - cooldown for t, resend in sent
        ):
            return False
        sent.append((now, cooldown > 0))
        return True


async def may_send_verification(db: AsyncSession, user: User) -> bool:
    """False when the user was mailed within ``RESEND_COOLDOWN`` or already
    got ``MAX_PER_DAY`` mails in the last 24 hours."""
    now = _utcnow()
    result = await db.execute(
        select(EmailVerificationToken.created_at).where(
            EmailVerificationToken.user_id == user.id,
            EmailVerificationToken.created_at > now - timedelta(days=1),
        )
    )
    created = [c if c.tzinfo is not None else c.replace(tzinfo=UTC) for c in result.scalars()]
    if len(created) >= MAX_PER_DAY:
        return False
    return not any(c > now - RESEND_COOLDOWN for c in created)


async def invalidate_verification_tokens(db: AsyncSession, user_id: str) -> None:
    """Mark every unused verification token of the user as used."""
    await db.execute(
        update(EmailVerificationToken)
        .where(
            EmailVerificationToken.user_id == user_id,
            EmailVerificationToken.used_at.is_(None),
        )
        .values(used_at=_utcnow())
    )


async def consume_token(db: AsyncSession, raw_token: str) -> User | None:
    """Look up a token, mark it used, and return its user. Returns None
    when the token is missing, expired, already used, or its user has
    been deleted — callers should treat all four as the same generic
    failure so the endpoint can't be probed for token validity by
    timing or message differences."""
    digest = _hash_token(raw_token)
    result = await db.execute(
        select(EmailVerificationToken).where(EmailVerificationToken.token_hash == digest)
    )
    row = result.scalar_one_or_none()
    if row is None:
        return None
    if row.used_at is not None:
        return None
    if row.is_expired():
        return None

    user = await db.get(User, row.user_id)
    if user is None:
        return None

    row.used_at = _utcnow()
    user.email_verified = True
    await db.flush()
    return user


def build_verification_url(
    raw_token: str, base_url: str | None = None, lang: Lang = "cs"
) -> str:
    base = (base_url or public_base_url()).rstrip("/")
    if lang == "en":
        # A plain file URL: only the Czech /verify and /reset have a server rewrite.
        return f"{base}{site_prefix(lang)}/auth.html?action=verify&token={raw_token}"
    return f"{base}/verify?token={raw_token}"


async def send_verification_email(
    mailer: Mailer,
    *,
    to: str,
    raw_token: str,
    base_url: str | None = None,
    lang: Lang = "cs",
) -> None:
    await mailer.send_verification_email(
        to=to,
        verification_url=build_verification_url(raw_token, base_url=base_url, lang=lang),
        lang=lang,
    )
