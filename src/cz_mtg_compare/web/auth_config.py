"""Auth-related runtime configuration.

Cookie names, session TTL, and the Secure / SameSite / domain knobs all
land here. The defaults are production-safe (Secure=True, SameSite=lax,
HttpOnly on the session cookie); local-dev runs over HTTP toggle Secure
off via ``CZ_MTG_COOKIE_SECURE=false``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta

SESSION_COOKIE_ENV = "CZ_MTG_SESSION_COOKIE_NAME"
CSRF_COOKIE_ENV = "CZ_MTG_CSRF_COOKIE_NAME"
SESSION_TTL_ENV = "CZ_MTG_SESSION_TTL_SECONDS"
COOKIE_SECURE_ENV = "CZ_MTG_COOKIE_SECURE"
COOKIE_DOMAIN_ENV = "CZ_MTG_COOKIE_DOMAIN"
COOKIE_SAMESITE_ENV = "CZ_MTG_COOKIE_SAMESITE"
ANON_SESSION_TTL_ENV = "CZ_MTG_ANON_SESSION_TTL_SECONDS"

_DEFAULT_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days
_DEFAULT_ANON_TTL_SECONDS = 2 * 60 * 60  # 2 hours


def _bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class AuthCookieSettings:
    session_cookie: str = "cz_session"
    csrf_cookie: str = "cz_csrf"
    session_ttl: timedelta = timedelta(seconds=_DEFAULT_TTL_SECONDS)
    # Sessions without a user (anonymous visitors); login rotates to ``session_ttl``.
    anon_session_ttl: timedelta = timedelta(seconds=_DEFAULT_ANON_TTL_SECONDS)
    secure: bool = True
    samesite: str = "lax"  # one of "lax", "strict", "none"
    domain: str | None = None

    @classmethod
    def from_env(cls) -> AuthCookieSettings:
        ttl_raw = os.environ.get(SESSION_TTL_ENV)
        try:
            ttl_seconds = int(ttl_raw) if ttl_raw else _DEFAULT_TTL_SECONDS
            if ttl_seconds <= 0:
                ttl_seconds = _DEFAULT_TTL_SECONDS
        except ValueError:
            ttl_seconds = _DEFAULT_TTL_SECONDS

        anon_raw = os.environ.get(ANON_SESSION_TTL_ENV)
        try:
            anon_seconds = int(anon_raw) if anon_raw is not None else _DEFAULT_ANON_TTL_SECONDS
            if anon_seconds < 1:
                raise ValueError
        except ValueError as exc:
            raise ValueError(f"{ANON_SESSION_TTL_ENV} must be a positive integer") from exc

        samesite = os.environ.get(COOKIE_SAMESITE_ENV, "lax").lower()
        if samesite not in {"lax", "strict", "none"}:
            samesite = "lax"

        secure = _bool_env(COOKIE_SECURE_ENV, True)
        domain = os.environ.get(COOKIE_DOMAIN_ENV) or None
        # ``__Host-`` cookies must be Secure, Path=/ and carry no Domain; with
        # a Domain set the browser would drop them, so the plain names stay.
        host_prefix = "__Host-" if secure and domain is None else ""
        return cls(
            session_cookie=os.environ.get(SESSION_COOKIE_ENV, f"{host_prefix}cz_session"),
            csrf_cookie=os.environ.get(CSRF_COOKIE_ENV, f"{host_prefix}cz_csrf"),
            session_ttl=timedelta(seconds=ttl_seconds),
            anon_session_ttl=timedelta(seconds=anon_seconds),
            secure=secure,
            samesite=samesite,
            domain=domain,
        )
