"""Google OAuth client.

A Protocol so tests can substitute a recording fake without hitting the
network; the production implementation uses authlib for token exchange
and ID-token validation against Google's JWKS.

This module deliberately doesn't reach into ``app.state`` or pull session
helpers — it's the boundary between our app and Google. The app glue
lives in ``web/app.py`` where it can compose this with sessions, users,
and oauth_identities (``has_provider_identity`` is the one DB helper here).
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from authlib.integrations.httpx_client import AsyncOAuth2Client
import httpx
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet
from joserfc.jwt import JWTClaimsRegistry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import OAuthIdentity

from .oauth_config import GoogleOAuthSettings

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
GOOGLE_SCOPE = "openid email profile"
JWKS_TTL_SECONDS = 3600


@dataclass(frozen=True)
class GoogleUserInfo:
    """Subset of the ID token / userinfo we actually use.

    ``provider_user_id`` is Google's ``sub`` claim — stable, opaque,
    survives email changes.
    """

    provider_user_id: str
    email: str
    email_verified: bool
    name: str | None = None


class OAuthExchangeError(Exception):
    """Raised when the code → token → user-info pipeline fails. The
    endpoint turns this into a generic 400 — Google's error text never
    reaches the response body."""


class GoogleOAuthClient(Protocol):
    """Interface every implementation must satisfy. Keep it minimal so
    tests can fake it with a one-liner."""

    def authorization_url(self, *, state: str, redirect_uri: str) -> str: ...

    async def exchange_code(
        self, *, code: str, redirect_uri: str
    ) -> GoogleUserInfo: ...


class AuthlibGoogleOAuthClient:
    """Production implementation. Validates the ID token signature
    against Google's published JWKS on every exchange — never trust the
    body of the token response without it.
    """

    def __init__(
        self,
        settings: GoogleOAuthSettings,
        *,
        http: Any | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not settings.is_configured:
            raise ValueError("Google OAuth client requires both client_id and client_secret")
        self._settings = settings
        # ``http`` (an httpx.AsyncClient-like with ``get``) is for tests; None
        # opens a short-lived client per JWKS fetch.
        self._http = http
        self._clock = clock
        self._jwks: KeySet | None = None
        self._jwks_fetched_at = 0.0
        # ``aud`` must equal our client_id; ``iss`` must come from Google;
        # ``exp`` and ``iat`` must be present (an absent claim is not checked
        # by joserfc unless it is essential). Expiry / not-before values are
        # validated by the registry with its default leeway of 0 seconds.
        self._claims_registry = JWTClaimsRegistry(
            exp={"essential": True},
            iat={"essential": True},
            aud={"essential": True, "value": settings.client_id},
            iss={"essential": True, "values": list(GOOGLE_ISSUERS)},
        )

    def authorization_url(self, *, state: str, redirect_uri: str) -> str:
        client = AsyncOAuth2Client(
            client_id=self._settings.client_id,
            redirect_uri=redirect_uri,
            scope=GOOGLE_SCOPE,
        )
        url, _ = client.create_authorization_url(GOOGLE_AUTH_URL, state=state)
        return url

    async def exchange_code(
        self, *, code: str, redirect_uri: str
    ) -> GoogleUserInfo:
        async with AsyncOAuth2Client(
            client_id=self._settings.client_id,
            client_secret=self._settings.client_secret,
            redirect_uri=redirect_uri,
        ) as client:
            try:
                token = await client.fetch_token(
                    GOOGLE_TOKEN_URL, code=code, grant_type="authorization_code"
                )
            except Exception as exc:  # noqa: BLE001
                raise OAuthExchangeError("token exchange failed") from exc

        id_token = token.get("id_token")
        if not id_token:
            raise OAuthExchangeError("response missing id_token")

        claims = await self._validate_id_token(id_token)
        return _claims_to_user(claims)

    async def _fetch_jwks(self) -> KeySet:
        try:
            if self._http is not None:
                resp = await self._http.get(GOOGLE_JWKS_URL)
            else:
                async with httpx.AsyncClient(timeout=10.0) as http:
                    resp = await http.get(GOOGLE_JWKS_URL)
            resp.raise_for_status()
            jwks = KeySet.import_key_set(resp.json())
        except (httpx.HTTPError, ValueError, JoseError) as exc:
            raise OAuthExchangeError("could not load Google JWKS") from exc
        self._jwks = jwks
        self._jwks_fetched_at = self._clock()
        return jwks

    async def _validate_id_token(self, id_token: str) -> dict[str, Any]:
        """Keys are cached for an hour; a token signed with an unknown ``kid``
        (Google rotated) triggers one refetch."""
        jwks = self._jwks
        fresh = False
        if jwks is None or self._clock() - self._jwks_fetched_at >= JWKS_TTL_SECONDS:
            jwks = await self._fetch_jwks()
            fresh = True
        kid = _token_kid(id_token)
        if not fresh and kid is not None and kid not in {k.kid for k in jwks.keys}:
            jwks = await self._fetch_jwks()

        try:
            token = jwt.decode(id_token, jwks, algorithms=["RS256"])
            self._claims_registry.validate(token.claims)
        except JoseError as exc:
            raise OAuthExchangeError("id_token validation failed") from exc

        return dict(token.claims)


async def has_provider_identity(db: AsyncSession, user_id: str, provider: str) -> bool:
    """True when the user already holds an identity of ``provider``. A user has
    at most one per provider (``uq_oauth_identities_provider_user``), so a
    sign-in with a different subject must be refused, not linked."""
    row = await db.execute(
        select(OAuthIdentity.id).where(
            OAuthIdentity.user_id == user_id, OAuthIdentity.provider == provider
        )
    )
    return row.first() is not None


def _token_kid(id_token: str) -> str | None:
    try:
        header = id_token.split(".", 1)[0]
        raw = base64.urlsafe_b64decode(header + "=" * (-len(header) % 4))
        kid = json.loads(raw).get("kid")
    except (ValueError, AttributeError):
        return None
    return kid if isinstance(kid, str) else None


def _claims_to_user(claims: dict[str, Any]) -> GoogleUserInfo:
    sub = claims.get("sub")
    email = claims.get("email")
    if not sub or not email:
        raise OAuthExchangeError("id_token missing sub or email")
    return GoogleUserInfo(
        provider_user_id=str(sub),
        email=str(email).lower(),
        email_verified=bool(claims.get("email_verified", False)),
        name=claims.get("name"),
    )
