"""ORM models.

Kept deliberately portable: no postgres-only types in this PR. The
migration layer (alembic) decides what the canonical schema is per
backend; the model definitions stay backend-agnostic so the same code
runs on SQLite (tests and the production VPS); Postgres is supported but not
verified.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

SESSION_ID_BYTES = 32
CSRF_TOKEN_BYTES = 32


class Base(DeclarativeBase):
    pass


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _new_uuid() -> str:
    return str(uuid.uuid4())


def _new_session_id() -> str:
    return secrets.token_urlsafe(SESSION_ID_BYTES)


def _new_csrf_token() -> str:
    return secrets.token_urlsafe(CSRF_TOKEN_BYTES)


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    email_verified: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("0"), nullable=False
    )
    # Nullable so OAuth-only accounts (PR5/6) can coexist. Email/password
    # signups always populate it; the signup endpoint enforces that.
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    # Mirrors migration 0001: a named unique constraint plus a plain index.
    __table_args__ = (UniqueConstraint("email", name="uq_users_email"),)

    def __repr__(self) -> str:
        return f"User(id={self.id!r}, email={self.email!r}, verified={self.email_verified})"


class OAuthIdentity(Base):
    """A link from a third-party identity (Google, GitHub, ...) to a local
    ``User``. The ``(provider, provider_user_id)`` pair is the stable
    identity key the upstream issuer provides — emails can change but
    the subject id can't. ``(provider, user_id)`` is unique so a single
    local user can hold at most one identity per provider; that keeps
    audit logs comprehensible and matches typical product UX.

    ``email`` is the snapshot of the provider's email at link time. It's
    advisory — ``User.email`` is the source of truth for delivery and
    lookup; this column survives changes upstream and powers UI like
    "you linked Google as alice@example.com".
    """

    __tablename__ = "oauth_identities"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "provider", "provider_user_id", name="uq_oauth_identities_provider_subject"
        ),
        UniqueConstraint(
            "provider", "user_id", name="uq_oauth_identities_provider_user"
        ),
    )


class EmailVerificationToken(Base):
    """One-time token proving the user controls the inbox they signed up
    with. The plaintext token is sent in the verification email; only the
    SHA-256 hash lives in the DB so a backup leak doesn't expose live
    tokens. Single-use: ``used_at`` is set on confirm and rejected on
    every subsequent attempt.
    """

    __tablename__ = "email_verification_tokens"
    __table_args__ = (UniqueConstraint("token_hash", name="uq_email_verification_token_hash"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def is_expired(self, *, now: datetime | None = None) -> bool:
        # Same tzinfo normalization as Session.is_expired — SQLite drops
        # the offset on round-trip and we want one comparison contract.
        expires = self.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        current = now or _utcnow()
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        return current >= expires


class PasswordResetToken(Base):
    """One-time token mailed to the account owner to set a new password.
    Same storage rules as ``EmailVerificationToken``: only the SHA-256
    hash is persisted and ``used_at`` makes it single-use.
    """

    __tablename__ = "password_reset_tokens"
    __table_args__ = (UniqueConstraint("token_hash", name="uq_password_reset_token_hash"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def is_expired(self, *, now: datetime | None = None) -> bool:
        expires = self.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        current = now or _utcnow()
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        return current >= expires


class Session(Base):
    """Server-side session.

    The cookie sent to the browser carries only the opaque ``id``; everything
    else lives in this row. Anonymous sessions (``user_id`` null) exist so
    pre-login CSRF tokens have a stable home — they get upgraded in-place to
    authenticated sessions on login.
    """

    __tablename__ = "sessions"
    __table_args__ = (Index("ix_sessions_expires_at", "expires_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_new_session_id)
    user_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    csrf_token: Mapped[str] = mapped_column(
        String(64), nullable=False, default=_new_csrf_token
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    # Per-flow OAuth state token, set on /oauth/<provider>/start and
    # cleared on a successful matching /oauth/<provider>/callback.
    # Nullable so non-OAuth sessions don't carry dead data.
    oauth_state: Mapped[str | None] = mapped_column(String(64), nullable=True)

    def is_expired(self, *, now: datetime | None = None) -> bool:
        # SQLite strips tzinfo on round-trip. Treat naive values as UTC so
        # the comparison works regardless of backend; Postgres preserves
        # the offset and lands in the same branch.
        expires = self.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        current = now or _utcnow()
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        return current >= expires

    @classmethod
    def new(
        cls,
        *,
        user_id: str | None = None,
        ttl: timedelta,
    ) -> Session:
        now = _utcnow()
        return cls(
            user_id=user_id,
            created_at=now,
            last_seen_at=now,
            expires_at=now + ttl,
        )


class SearchUsage(Base):
    """One charged search: a distinct card (or decklist) per subject per
    quota day. ``subject`` is ``user:<uuid>`` or ``ip:<hmac prefix>`` (the
    raw IP is never stored). ``user_id`` is set only for user subjects so
    account deletion and the history endpoint can find the rows."""

    __tablename__ = "search_usage"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    subject: Mapped[str] = mapped_column(String(80), nullable=False)
    user_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    day: Mapped[date] = mapped_column(Date, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    key: Mapped[str] = mapped_column(String(160), nullable=False)
    label: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "subject", "day", "kind", "key", name="uq_search_usage_subject_day_kind_key"
        ),
        Index("ix_search_usage_subject_day", "subject", "day"),
    )


class Subscription(Base):
    """The user's Stripe subscription as last synced from Stripe (one row
    per user). Entitlement is derived from it at read time."""

    __tablename__ = "subscriptions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    stripe_customer_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    plan: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(
        String(32), default="none", server_default=text("'none'"), nullable=False
    )
    current_period_end: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancel_at_period_end: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("0"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("user_id", name="uq_subscriptions_user_id"),
        UniqueConstraint("stripe_customer_id", name="uq_subscriptions_customer_id"),
        UniqueConstraint(
            "stripe_subscription_id", name="uq_subscriptions_subscription_id"
        ),
    )


class BillingEvent(Base):
    """Processed Stripe webhook event ids (idempotency ledger)."""

    __tablename__ = "billing_events"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    type: Mapped[str] = mapped_column(String(80), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )


class Feedback(Base):
    """User feedback. Stored here first; the GitHub issue (if mirrored) is
    only a copy. No IP address or user agent is kept."""

    __tablename__ = "feedback"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    user_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    category: Mapped[str] = mapped_column(String(16), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    page: Mapped[str | None] = mapped_column(String(300), nullable=True)
    github_issue_url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )


class SavedList(Base):
    """A card list a verified user saved under a name (the bulk-search text,
    stored exactly as sent). Kept until the user deletes it or the account."""

    __tablename__ = "saved_lists"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    user_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # Parsed once when the text is written; reads never parse.
    cards: Mapped[int] = mapped_column(Integer, nullable=False)
    pieces: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
