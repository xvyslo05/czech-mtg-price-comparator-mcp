"""Periodic housekeeping: retention of search history and expired rows.

Runs once at startup and then every ``MAINTENANCE_INTERVAL_S`` from the app
lifespan. The quota only ever reads rows of the current quota day, so
deleting old rows cannot change what is charged."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from sqlalchemy import delete, exists, or_, select
from sqlalchemy.exc import SQLAlchemyError

from ..db.models import (
    EmailVerificationToken,
    OAuthIdentity,
    PasswordResetToken,
    SearchUsage,
    Session,
    User,
)
from ..scryfall import prune_cache
from .account import delete_user_account
from .quota import QuotaService

log = logging.getLogger(__name__)

SEARCH_HISTORY_RETENTION_DAYS = 90
TOKEN_RETENTION_DAYS = 7
UNVERIFIED_ACCOUNT_RETENTION_DAYS = 7
MAINTENANCE_INTERVAL_S = 24 * 60 * 60


async def run_maintenance(factory, quota: QuotaService, *, prune: bool = True) -> None:
    """One housekeeping pass. ``prune`` (the Scryfall cache directory) is off for
    the startup pass: on a large cache it would eat into the deploy health window."""
    now = quota.clock()
    today = now.astimezone(quota.settings.tz).date()
    token_cutoff = now - timedelta(days=TOKEN_RETENTION_DAYS)
    try:
        async with factory() as db:
            await db.execute(
                delete(SearchUsage).where(
                    SearchUsage.day < today - timedelta(days=SEARCH_HISTORY_RETENTION_DAYS)
                )
            )
            await db.execute(delete(Session).where(Session.expires_at < now))
            for token in (EmailVerificationToken, PasswordResetToken):
                await db.execute(
                    delete(token).where(
                        token.created_at < token_cutoff,
                        or_(token.used_at.is_not(None), token.expires_at < now),
                    )
                )
            # Accounts never verified (and not signed in via Google) are purged
            # with everything account deletion removes.
            stale = (
                await db.execute(
                    select(User).where(
                        User.email_verified.is_(False),
                        User.created_at < now - timedelta(days=UNVERIFIED_ACCOUNT_RETENTION_DAYS),
                        ~exists().where(OAuthIdentity.user_id == User.id),
                    )
                )
            ).scalars().all()
            for user in stale:
                await delete_user_account(db, user)
            await db.commit()
    except SQLAlchemyError as exc:
        log.warning("maintenance skipped: %s", type(exc).__name__)
    if quota.enabled:
        await quota.cleanup_anonymous(factory)
    if prune:
        try:
            await asyncio.to_thread(prune_cache)
        except Exception as exc:  # noqa: BLE001 - housekeeping must never raise
            log.warning("scryfall cache prune failed: %s", type(exc).__name__)


async def maintenance_loop(factory, quota: QuotaService) -> None:
    """Run forever, one pass per interval; a failing pass is logged, never raised."""
    while True:
        await asyncio.sleep(MAINTENANCE_INTERVAL_S)
        try:
            await run_maintenance(factory, quota)
        except Exception as exc:  # noqa: BLE001 — must never stop the loop
            log.warning("maintenance failed: %s", type(exc).__name__)
