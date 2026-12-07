"""store sessions.id as SHA-256 of the cookie value

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-07

Existing rows hold the raw cookie value as ``id``; rewrite each to its
SHA-256 hex digest so logged-in users stay logged in. The downgrade is a
no-op: a digest cannot be turned back into the cookie value, and older code
would simply treat those sessions as unknown (users sign in again).
"""
from __future__ import annotations

import hashlib
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    sessions = sa.table("sessions", sa.column("id", sa.String(length=64)))
    for (raw,) in bind.execute(sa.select(sessions.c.id)).all():
        bind.execute(
            sa.update(sessions)
            .where(sessions.c.id == raw)
            .values(id=hashlib.sha256(raw.encode("utf-8")).hexdigest())
        )


def downgrade() -> None:
    """Irreversible by design; intentionally a no-op."""
