"""Refuse to start a production deployment with development fallbacks.

Production is recognised by ``CZ_MTG_PUBLIC_BASE_URL`` naming a non-loopback
host (the same test the dev fake billing guard uses). Local development and
tests leave it unset or loopback and are never affected."""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from sqlalchemy.engine import make_url

from .billing import LOOPBACK_HOSTS


def is_production() -> bool:
    """True for a non-loopback ``CZ_MTG_PUBLIC_BASE_URL``. A value that is
    set but is not an http(s) URL with a host (``cardtutor.cz``, no scheme)
    raises instead of silently counting as development."""
    explicit = os.environ.get("CZ_MTG_PUBLIC_BASE_URL", "").strip()
    if not explicit:
        return False
    try:
        parts = urlsplit(explicit)
        host = parts.hostname
    except ValueError:
        parts, host = None, None
    if parts is None or parts.scheme not in {"http", "https"} or not host:
        raise RuntimeError(
            "CZ_MTG_PUBLIC_BASE_URL must be an http(s) URL with a host, "
            f"e.g. https://cardtutor.example (got {explicit!r})"
        )
    return host not in LOOPBACK_HOSTS


def is_in_memory_database(url: str) -> bool:
    """SQLite without a file: empty path (``sqlite+aiosqlite://``),
    ``:memory:`` or ``mode=memory``."""
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite":
        return False
    return parsed.database in (None, "", ":memory:") or parsed.query.get("mode") == "memory"


def check_production_config(
    *,
    database_url: str | None,
    logging_mailer: bool,
    quota_secret_missing: bool,
    cookie_insecure: bool,
) -> None:
    """Raise ``RuntimeError`` naming every missing item. ``database_url`` is
    None when the caller injected its own database settings."""
    if not is_production():
        return
    missing: list[str] = []
    if database_url is not None and is_in_memory_database(database_url):
        missing.append("CZ_MTG_DATABASE_URL (unset or in-memory)")
    if logging_mailer:
        missing.append("CZ_MTG_SMTP_HOST and CZ_MTG_SMTP_FROM (mails would only be logged)")
    if quota_secret_missing:
        missing.append("CZ_MTG_QUOTA_HASH_SECRET")
    if cookie_insecure:
        missing.append("CZ_MTG_COOKIE_SECURE must not be false")
    if missing:
        raise RuntimeError(
            "CZ_MTG_PUBLIC_BASE_URL is a non-loopback host (production) but: "
            + "; ".join(missing)
        )
