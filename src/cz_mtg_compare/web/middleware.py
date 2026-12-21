"""Session-loading + CSRF middlewares.

Wired into ``create_app`` via ``app.add_middleware``. Both reach into
``request.app.state.session_factory`` (populated by the lifespan in
``app.py``) so they don't need their own copy of the DB engine.

Both are pure ASGI middlewares (not ``BaseHTTPMiddleware``): the latter wraps
``receive`` and swallows ``http.disconnect``, which would make
``request.is_disconnected()`` in endpoints (the quota gate) always False.
"""

from __future__ import annotations

import hmac
import logging

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from ..db.models import Session
from .auth_config import AuthCookieSettings
from .sessions import hash_session_id, load_session

log = logging.getLogger(__name__)

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

# Routes that intentionally bypass CSRF (they have no side effects, or
# they're the very endpoints clients call to *get* the CSRF token, or
# they carry their own bearer-style proof — e.g. an email-verification
# token — that an attacker would have to steal anyway).
CSRF_EXEMPT_PATHS: frozenset[str] = frozenset(
    {
        "/v1/auth/csrf",
        "/v1/auth/verify/confirm",
        # Same reasoning as verify/confirm: the emailed reset token is the
        # bearer proof. The endpoint never logs anyone in or sets cookies,
        # so a forged request can only change the forger's own account.
        "/v1/auth/password/reset",
        # OAuth callback is a top-level browser navigation from the
        # provider — the browser cannot attach our X-CSRF-Token header
        # and JS on a foreign origin can't read our session cookie. The
        # ``state`` parameter handed to the provider on /start is the
        # equivalent defense; the callback handler verifies it.
        "/v1/auth/oauth/google/callback",
        # Stripe calls this server-to-server with no session or cookies; the
        # Stripe-Signature HMAC over the raw body is the proof.
        "/v1/billing/webhook",
    }
)


class SessionLoaderMiddleware:
    """Reads the session cookie, looks up the row, and attaches it (or
    ``None``) to ``request.state``. Subsequent handlers and the CSRF
    middleware both read from this attribute."""

    def __init__(self, app: ASGIApp, settings: AuthCookieSettings) -> None:
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        state["session"] = None
        state["user_id"] = None

        request = Request(scope)
        session_id = request.cookies.get(self.settings.session_cookie)
        if session_id:
            factory = getattr(request.app.state, "session_factory", None)
            if factory is not None:
                async with factory() as db:
                    session = await load_session(db, self.settings, session_id)
                    if session is not None:
                        # Commit first: expunging a dirty row would drop the
                        # ``last_seen_at`` write (a no-op commit when the
                        # throttle in ``load_session`` left it untouched).
                        try:
                            await db.commit()
                        except Exception as exc:  # noqa: BLE001
                            # Recording last_seen_at must never fail the
                            # request (row deleted concurrently, lock timeout):
                            # roll back and read the row as it is now.
                            log.warning(
                                "session touch failed: %s", type(exc).__name__
                            )
                            await db.rollback()
                            session = await db.get(Session, hash_session_id(session_id))
                    if session is not None:
                        state["session"] = session
                        state["user_id"] = session.user_id
                        # Detach so subsequent DB writes in the request
                        # handler don't observe a row attached to a closed
                        # session. We only need the data, not the
                        # SQLAlchemy identity here.
                        db.expunge(session)
        await self.app(scope, receive, send)


class CSRFMiddleware:
    """Double-submit CSRF check on state-changing methods.

    Threat model: a CSRF attack only matters when the victim has
    server-side state the attacker wants to abuse (a logged-in session,
    a pre-login anonymous session that tracks something). For requests
    with no session cookie at all, the attacker's forged request would
    be just as unauthenticated as anything they could make from their
    own browser — there's nothing to escalate. So CSRF only fires when
    the request carries a session cookie.

    For requests that DO carry a session:
    - Header must equal CSRF cookie (double-submit).
    - When a session row is loaded, the header must also equal
      session.csrf_token — revoking the row immediately kills the token.

    Skipped for safe methods (GET/HEAD/OPTIONS) and explicitly listed
    exempt paths.
    """

    def __init__(self, app: ASGIApp, settings: AuthCookieSettings) -> None:
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        rejection = self._check(request)
        if rejection is not None:
            await rejection(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def _check(self, request: Request) -> JSONResponse | None:
        if request.method in SAFE_METHODS or request.url.path in CSRF_EXEMPT_PATHS:
            return None

        # No session cookie → nothing to protect → let through.
        if self.settings.session_cookie not in request.cookies:
            return None

        header_token = request.headers.get("x-csrf-token") or ""
        cookie_token = request.cookies.get(self.settings.csrf_cookie) or ""

        if not header_token or not cookie_token:
            return JSONResponse(
                status_code=403,
                content={"detail": "csrf token missing"},
            )
        if not hmac.compare_digest(header_token.encode(), cookie_token.encode()):
            return JSONResponse(
                status_code=403,
                content={"detail": "csrf token mismatch"},
            )

        session = getattr(request.state, "session", None)
        if session is not None and not hmac.compare_digest(session.csrf_token.encode(), header_token.encode()):
            return JSONResponse(
                status_code=403,
                content={"detail": "csrf token does not match session"},
            )

        return None
