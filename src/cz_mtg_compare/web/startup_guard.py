"""Refuse to start a production deployment with development fallbacks.

Production is recognised by ``CZ_MTG_PUBLIC_BASE_URL`` naming a non-loopback
host (the same test the dev fake billing guard uses). Local development and
tests leave it unset or loopback and are never affected."""

from __future__ import annotations

import ipaddress
import os
from urllib.parse import urlsplit

from sqlalchemy.engine import make_url

from ..models import ALL_SHOPS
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


def _trusts_every_peer(entry: str) -> bool:
    """``*``, or a network with prefix length 0 (``0.0.0.0/0``, ``::/0``)."""
    if entry == "*":
        return True
    try:
        return ipaddress.ip_network(entry, strict=False).prefixlen == 0
    except ValueError:
        return False  # a plain host name or junk: not this check's business


def check_production_config(
    *,
    database_url: str | None,
    logging_mailer: bool,
    quota_secret_missing: bool,
    cookie_insecure: bool,
    quota_disabled: bool = False,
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
    if quota_disabled:
        missing.append("CZ_MTG_QUOTA_ENABLED must not be false")
    shop_vars = [
        f"CZ_MTG_{shop.upper()}_{suffix}"
        for shop in ALL_SHOPS
        for suffix in ("USER", "PASS", "PASSWORD")
    ]
    # Cardmarket API credentials (adapters/cardmarket.py); MKM_EUR_TO_CZK and
    # MKM_API_BASE are harmless settings.
    mkm_vars = ["MKM_APP_TOKEN", "MKM_APP_SECRET", "MKM_ACCESS_TOKEN", "MKM_ACCESS_TOKEN_SECRET"]
    for name in [*shop_vars, *mkm_vars]:
        if os.environ.get(name, "").strip():
            missing.append(f"{name} must be unset (public searches would use the operator's shop account)")
    base_url = os.environ.get("CZ_MTG_PUBLIC_BASE_URL", "").strip()
    if urlsplit(base_url).scheme == "http":
        missing.append("CZ_MTG_PUBLIC_BASE_URL must be https")
    proxies = [e.strip() for e in os.environ.get("CZ_MTG_TRUSTED_PROXIES", "").split(",")]
    if any(_trusts_every_peer(e) for e in proxies if e):
        missing.append("CZ_MTG_TRUSTED_PROXIES must not trust every peer (*, 0.0.0.0/0, ::/0): name the proxy address")
    if os.environ.get("CZ_MTG_COOKIE_SAMESITE", "").strip().lower() == "none":
        missing.append("CZ_MTG_COOKIE_SAMESITE must not be none")
    if os.environ.get("CZ_MTG_DATABASE_ECHO", "").strip().lower() in {"1", "true", "yes"}:
        missing.append("CZ_MTG_DATABASE_ECHO must not be true (it logs session ids)")
    if missing:
        raise RuntimeError(
            "CZ_MTG_PUBLIC_BASE_URL is a non-loopback host (production) but: "
            + "; ".join(missing)
        )
