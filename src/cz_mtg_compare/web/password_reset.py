"""Password reset token lifecycle.

Mirrors ``email_verification``: only SHA-256 digests are stored and tokens
are single-use. Helpers flush but never commit; the endpoint owns the
transaction.
"""

from __future__ import annotations

import os
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import PasswordResetToken, User
from .email_verification import TOKEN_BYTES, _hash_token, public_base_url
from .lang import Lang, site_prefix

TOKEN_TTL_ENV = "CZ_MTG_PASSWORD_RESET_TTL_SECONDS"
_DEFAULT_TTL_SECONDS = 60 * 60  # 1h
# A user with a live token newer than this gets no new token or mail.
RESEND_COOLDOWN = timedelta(seconds=120)
# Reset mails per account in any rolling 24 hours (every issued token counts).
MAX_PER_DAY = 5


def reset_ttl() -> timedelta:
    raw = os.environ.get(TOKEN_TTL_ENV)
    try:
        seconds = int(raw) if raw else _DEFAULT_TTL_SECONDS
        if seconds <= 0:
            seconds = _DEFAULT_TTL_SECONDS
    except ValueError:
        seconds = _DEFAULT_TTL_SECONDS
    return timedelta(seconds=seconds)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def has_recent_token(db: AsyncSession, user: User) -> bool:
    """True when the user has an unused, unexpired token created within
    ``RESEND_COOLDOWN``."""
    result = await db.execute(
        select(PasswordResetToken).where(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.used_at.is_(None),
        )
    )
    cutoff = _utcnow() - RESEND_COOLDOWN
    return any(
        not row.is_expired() and _aware(row.created_at) > cutoff
        for row in result.scalars()
    )


async def reset_limit_reached(db: AsyncSession, user: User) -> bool:
    """True when the user already got ``MAX_PER_DAY`` reset tokens in the last 24 hours."""
    count = (
        await db.execute(
            select(func.count())
            .select_from(PasswordResetToken)
            .where(
                PasswordResetToken.user_id == user.id,
                PasswordResetToken.created_at > _utcnow() - timedelta(days=1),
            )
        )
    ).scalar_one()
    return count >= MAX_PER_DAY


async def issue_reset_token(db: AsyncSession, user: User) -> str:
    """Insert a token row and return the plaintext for the mail."""
    raw = secrets.token_urlsafe(TOKEN_BYTES)
    db.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=_hash_token(raw),
            expires_at=_utcnow() + reset_ttl(),
        )
    )
    await db.flush()
    return raw


async def invalidate_user_tokens(db: AsyncSession, user_id: str) -> None:
    """Mark every unused reset token of the user as used."""
    await db.execute(
        update(PasswordResetToken)
        .where(PasswordResetToken.user_id == user_id, PasswordResetToken.used_at.is_(None))
        .values(used_at=_utcnow())
    )


async def consume_reset_token(db: AsyncSession, raw_token: str) -> User | None:
    """Mark the token used and return its user. None for a missing, used
    or expired token or a deleted user: callers treat all alike."""
    result = await db.execute(
        select(PasswordResetToken).where(
            PasswordResetToken.token_hash == _hash_token(raw_token)
        )
    )
    row = result.scalar_one_or_none()
    if row is None or row.used_at is not None or row.is_expired():
        return None
    user = await db.get(User, row.user_id)
    if user is None:
        return None
    # Single conditional UPDATE: of two concurrent consumers only one matches.
    claimed = await db.execute(
        update(PasswordResetToken)
        .where(PasswordResetToken.id == row.id, PasswordResetToken.used_at.is_(None))
        .values(used_at=_utcnow())
    )
    if claimed.rowcount != 1:
        return None
    await db.flush()
    return user


def build_reset_url(raw_token: str, lang: Lang = "cs") -> str:
    if lang == "en":
        return f"{public_base_url()}{site_prefix(lang)}/auth.html?action=reset&token={raw_token}"
    return f"{public_base_url()}/reset?token={raw_token}"
