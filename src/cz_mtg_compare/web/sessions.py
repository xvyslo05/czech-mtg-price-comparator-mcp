"""Session lifecycle helpers.

Keep the cookie surface area (read/write/clear) out of route handlers and
middlewares — both call into this module so the rules stay in one place.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import Response
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import Session
from .auth_config import AuthCookieSettings

LAST_SEEN_INTERVAL = timedelta(seconds=60)


def hash_session_id(raw: str) -> str:
    """Database key of a session: SHA-256 of the cookie value, so a leaked
    database or backup holds no usable session cookies."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def create_session(
    db: AsyncSession,
    settings: AuthCookieSettings,
    *,
    user_id: str | None = None,
) -> Session:
    """Insert a fresh session row. Caller is responsible for committing if
    they hold an open transaction; this function flushes so ``id`` is set.

    ``id`` is the hash; the cookie value exists only as the transient
    ``raw_id`` attribute of the returned object. Anonymous sessions get the
    short ``anon_session_ttl``."""
    ttl = settings.session_ttl if user_id is not None else settings.anon_session_ttl
    session = Session.new(user_id=user_id, ttl=ttl)
    raw = secrets.token_urlsafe(32)
    session.id = hash_session_id(raw)
    session.raw_id = raw  # type: ignore[attr-defined]  # not a column
    db.add(session)
    await db.flush()
    return session


async def delete_session(db: AsyncSession, session: Session) -> None:
    await db.delete(session)
    await db.flush()


async def load_session(
    db: AsyncSession,
    settings: AuthCookieSettings,
    session_id: str,
) -> Session | None:
    """Return a non-expired session by id, refreshing ``last_seen_at``.
    Returns None if the row is missing or expired; expired rows are deleted
    eagerly so they don't accumulate (committed here: the caller's
    transaction would otherwise roll the delete back when it exits)."""
    row = await db.get(Session, hash_session_id(session_id))
    if row is None:
        return None
    now = datetime.now(timezone.utc)
    if row.is_expired(now=now):
        await db.delete(row)
        await db.commit()
        return None
    # Writing on every request would commit a row per call; once a minute is enough.
    last_seen = row.last_seen_at
    if last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=timezone.utc)
    if now - last_seen >= LAST_SEEN_INTERVAL:
        row.last_seen_at = now
    return row


def attach_cookies(
    response: Response,
    settings: AuthCookieSettings,
    *,
    session_id: str,
    csrf_token: str,
    anonymous: bool = False,
) -> None:
    """Set both cookies on the response with the project's standard
    flags. The session cookie is HttpOnly (JS must never read it); the
    CSRF cookie is readable so the SPA can mirror it into the
    X-CSRF-Token header on state-changing requests."""
    ttl = settings.anon_session_ttl if anonymous else settings.session_ttl
    max_age = int(ttl.total_seconds())
    response.set_cookie(
        key=settings.session_cookie,
        value=session_id,
        max_age=max_age,
        httponly=True,
        secure=settings.secure,
        samesite=settings.samesite,
        domain=settings.domain,
        path="/",
    )
    response.set_cookie(
        key=settings.csrf_cookie,
        value=csrf_token,
        max_age=max_age,
        httponly=False,
        secure=settings.secure,
        samesite=settings.samesite,
        domain=settings.domain,
        path="/",
    )


def clear_cookies(response: Response, settings: AuthCookieSettings) -> None:
    """Expire both cookies. ``secure``/``samesite`` must match the set_cookie
    flags: browsers ignore the deletion of a ``__Host-`` cookie without Secure."""
    for key, httponly in ((settings.session_cookie, True), (settings.csrf_cookie, False)):
        response.delete_cookie(
            key,
            path="/",
            domain=settings.domain,
            secure=settings.secure,
            httponly=httponly,
            samesite=settings.samesite,
        )
