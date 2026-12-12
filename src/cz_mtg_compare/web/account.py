"""Self-service account erasure."""

from __future__ import annotations

from sqlalchemy import delete, update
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


async def delete_user_account(db: AsyncSession, user: User) -> None:
    """Delete the user and every row that references it, children first.

    Explicit because SQLite runs with foreign keys off here, so
    ``ondelete="CASCADE"`` only fires on Postgres. Flushes but does not
    commit: the caller owns the transaction and may add more deletes.
    """
    user_id = user.id
    for model in (
        Session,
        EmailVerificationToken,
        PasswordResetToken,
        OAuthIdentity,
        SearchUsage,
        SavedList,
        Subscription,
    ):
        await db.execute(delete(model).where(model.user_id == user_id))
    # Keep the message, drop everything that identifies the sender.
    await db.execute(
        update(Feedback).where(Feedback.user_id == user_id).values(user_id=None, email=None)
    )
    await db.execute(delete(User).where(User.id == user_id))
    await db.flush()
    if user in db:
        db.expunge(user)
