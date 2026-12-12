"""Account data export (GDPR articles 15 and 20): everything we hold about
one account as a JSON document. Credentials and internal secrets (password
hash, session ids, CSRF and OAuth state, token hashes, IP and quota hashes)
are never selected, so they cannot leak by accident."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import (
    EmailVerificationToken,
    Feedback,
    OAuthIdentity,
    PasswordResetToken,
    SavedList,
    SearchUsage,
    Session,
    Subscription,
    User,
)


def _ts(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:  # SQLite drops the offset; stored values are UTC
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _day(value: date) -> str:
    return value.isoformat()


async def build_account_export(db: AsyncSession, user: User, now: datetime) -> dict[str, Any]:
    user_id = user.id
    identities = (
        await db.execute(
            select(
                OAuthIdentity.provider,
                OAuthIdentity.provider_user_id,
                OAuthIdentity.email,
                OAuthIdentity.created_at,
            )
            .where(OAuthIdentity.user_id == user_id)
            .order_by(OAuthIdentity.created_at)
        )
    ).all()
    sessions = (
        await db.execute(
            select(Session.created_at, Session.last_seen_at, Session.expires_at)
            .where(Session.user_id == user_id)
            .order_by(Session.created_at)
        )
    ).all()
    searches = (
        await db.execute(
            select(SearchUsage.day, SearchUsage.kind, SearchUsage.label, SearchUsage.created_at)
            .where(SearchUsage.user_id == user_id)
            .order_by(SearchUsage.created_at)
        )
    ).all()
    saved = (
        await db.execute(
            select(SavedList.name, SavedList.text, SavedList.created_at, SavedList.updated_at)
            .where(SavedList.user_id == user_id)
            .order_by(SavedList.created_at)
        )
    ).all()
    sub = (
        await db.execute(select(Subscription).where(Subscription.user_id == user_id))
    ).scalar_one_or_none()
    # Anonymous feedback is linked to the account by e-mail only when the
    # address is verified; otherwise registering someone else's address would
    # expose their feedback.
    mine = Feedback.user_id == user_id
    if user.email_verified:
        mine = or_(
            mine,
            (Feedback.user_id.is_(None)) & (func.lower(Feedback.email) == user.email.lower()),
        )
    feedback = (
        await db.execute(
            select(
                Feedback.created_at,
                Feedback.category,
                Feedback.message,
                Feedback.page,
                Feedback.email,
                Feedback.github_issue_url,
                Feedback.user_id,
            )
            .where(mine)
            .order_by(Feedback.created_at)
        )
    ).all()
    email_tokens = []
    for kind, model in (("verify", EmailVerificationToken), ("reset", PasswordResetToken)):
        rows = (
            await db.execute(
                select(model.created_at, model.expires_at, model.used_at)
                .where(model.user_id == user_id)
                .order_by(model.created_at)
            )
        ).all()
        email_tokens += [
            {"kind": kind, "created_at": _ts(c), "expires_at": _ts(x), "used_at": _ts(u)}
            for c, x, u in rows
        ]
    # BillingEvent (processed Stripe webhook ids) has no user column, so
    # there is nothing of it to export.
    return {
        "exported_at": _ts(now),
        "account": {
            "user_id": user.id,
            "email": user.email,
            "email_verified": user.email_verified,
            "created_at": _ts(user.created_at),
            "updated_at": _ts(user.updated_at),
        },
        "login_methods": {
            "password_set": user.password_hash is not None,
            "oauth": [
                {"provider": p, "provider_user_id": pid, "email": e, "linked_at": _ts(c)}
                for p, pid, e, c in identities
            ],
        },
        "sessions": [
            {"created_at": _ts(c), "last_seen_at": _ts(s), "expires_at": _ts(x)}
            for c, s, x in sessions
        ],
        "email_tokens": email_tokens,
        "search_history": [
            {"day": _day(d), "kind": k, "text": label, "searched_at": _ts(c)}
            for d, k, label, c in searches
        ],
        "subscription": None
        if sub is None
        else {
            "plan": sub.plan,
            "status": sub.status,
            "current_period_end": _ts(sub.current_period_end),
            "cancel_at_period_end": sub.cancel_at_period_end,
            "created_at": _ts(sub.created_at),
            "updated_at": _ts(sub.updated_at),
            "stripe_customer_id": sub.stripe_customer_id,
            "stripe_subscription_id": sub.stripe_subscription_id,
        },
        "saved_lists": [
            {"name": n, "text": t, "created_at": _ts(c), "updated_at": _ts(u)}
            for n, t, c, u in saved
        ],
        "feedback": [
            {
                "created_at": _ts(c),
                "category": cat,
                "message": m,
                "page": p,
                "email": e,
                "published_url": url,
                "linked_by": "account" if uid else "email",
            }
            for c, cat, m, p, e, url, uid in feedback
        ],
    }
