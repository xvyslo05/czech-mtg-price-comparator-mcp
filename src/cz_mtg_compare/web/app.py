"""FastAPI delivery surface for card comparison, decklists, user accounts and billing.

The route list, request and response shapes and error codes are documented in
``docs/dev/http-api.md``. In short: ``/v1/cards/*`` (search, compare, lookup,
autocomplete, prints, images), ``/v1/decklists/*`` (check, optimize, optimize/stream),
``/v1/shops*``, ``/v1/quota``, ``/v1/account/*``, ``/v1/auth/*``,
``/v1/billing/*`` and ``/v1/feedback``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, time, timedelta
from difflib import SequenceMatcher
from typing import Annotated, Any
from urllib.parse import urlsplit

import anyio
import httpx
from fastapi import FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from pydantic import AfterValidator, ValidationError
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from starlette.background import BackgroundTask

from .. import http_client
from ..adapters.base import AccountFeatureNotSupported
from ..db.config import DatabaseSettings
from ..db.engine import create_engine_from_settings, session_factory_from_engine
from ..db.models import Feedback, OAuthIdentity, SearchUsage, Session, User
from ..decklist import DecklistError, parse_decklist
from ..fx import published_rate_to_czk
from ..models import (
    MAX_NAME_LENGTH,
    Offer,
    SearchResult,
    ShopId,
    ShopStatus,
    clean_name,
)
from ..name_match import normalize_name
from ..optimizer import DecklistOptimization, unique_decklist_entries
from ..scryfall import CardInfo
from ..service import (
    CHECK_SUGGESTION_MIN_RATIO,  # noqa: F401 — shared with the compare name resolution
    LIST_LOOKUP_CONCURRENCY,
    CardCompareService,
    SuggestionUnavailable,
    default_service,
    is_game_card,
    is_plausible_suggestion,
    shop_listed_name,
)
from .account import delete_user_account
from .account_export import build_account_export
from .auth_config import AuthCookieSettings
from .auth_schemas import (
    AccountDeleteRequest,
    AccountProfile,
    AuthenticatedUser,
    LoginRequest,
    PasswordChangeRequest,
    PasswordForgotRequest,
    PasswordResetRequest,
    SignupRequest,
    VerifyConfirmRequest,
)
from .billing import (
    cancel_before_account_deletion,
    provider_from_env,
    register_billing_routes,
)
from .billing_provider import BillingProviderError
from .catalog import shop_catalog
from .email_verification import (
    RESEND_COOLDOWN,
    AddressMailCap,
    consume_token,
    invalidate_verification_tokens,
    issue_token,
    may_send_verification,
    send_verification_email,
)
from .feedback import register_feedback_routes
from .hardening import (
    BodySizeLimitMiddleware,
    SecurityHeadersMiddleware,
    UnhandledErrorMiddleware,
    validation_error_handler,
)
from .lang import Lang, parse_lang, site_prefix
from .mailer import LoggingMailer, MailBudget, Mailer, mailer_from_env
from .maintenance import maintenance_loop, run_maintenance
from .middleware import CSRFMiddleware, SessionLoaderMiddleware
from .oauth_config import GoogleOAuthSettings
from .oauth_google import (
    AuthlibGoogleOAuthClient,
    GoogleOAuthClient,
    GoogleUserInfo,
    OAuthExchangeError,
    has_provider_identity,
)
from .password_reset import (
    build_reset_url,
    consume_reset_token,
    has_recent_token,
    invalidate_user_tokens,
    issue_reset_token,
    reset_limit_reached,
)
from .passwords import hash_password, needs_rehash, verify_password
from .quota import (
    DailyCounter,
    QuotaService,
    QuotaSettings,
    card_key,
    positive_int_env,
    register_quota_routes,
)
from .rate_limit import RateLimitMiddleware, RateLimitSettings, UserWindowLimit
from .saved_lists import register_saved_list_routes
from .schemas import (
    AutocompleteResponse,
    CardImage,
    CardImagesRequest,
    CardImagesResponse,
    CompareResponse,
    DecklistCheckEntry,
    DecklistCheckRequest,
    DecklistCheckResponse,
    OptimizeDecklistRequest,
    PrintsResponse,
)
from .sessions import attach_cookies, clear_cookies, create_session, delete_session
from .startup_guard import check_production_config, is_production

log = logging.getLogger(__name__)

# SearchQuery's limit (``models.MAX_NAME_LENGTH``): overlong names fail as a
# clean 422 before reaching the service layer.
AUTOCOMPLETE_MIN_LENGTH = 2
AUTOCOMPLETE_LIMIT = 10
# /v1/health gives the database this long to answer a one-row read.
HEALTH_DB_TIMEOUT_S = 2.0
# Account data exports per user and hour.
EXPORTS_PER_HOUR = 5
# The collection lookup behind /v1/cards/images.
IMAGES_TIMEOUT_S = 8.0
# Whole name check (batched lookups plus per-name fallbacks).
CHECK_TIMEOUT_S = 45.0
# Names per check that may use per-name Scryfall requests after the batch missed.
CHECK_FALLBACK_BUDGET = 25
# Scryfall requests (autocomplete and candidate lookups) one check may spend on
# finding suggestions for names that are tokens, typos or otherwise unusable.
CHECK_SUGGESTION_BUDGET = 20
# A suggestion is pre-selectable only as a typo fix at least this similar.
CHECK_CONFIDENT_RATIO = 0.85
# A card name in the query string: whitespace collapsed, control characters refused (422).
CardName = Annotated[
    str, Query(min_length=1, max_length=MAX_NAME_LENGTH), AfterValidator(clean_name)
]
# Wrong passwords per account e-mail in this window before each client address
# is held to one attempt per window for that e-mail.
LOGIN_FAILURES_PER_ACCOUNT = 10
LOGIN_WINDOW_S = 900


def _is_confident_suggestion(typed: str, card: CardInfo) -> bool:
    """Legend shorthand ("Ragavan" -> "Ragavan, Nimble Pilferer") or a typo fix."""
    typed_n = normalize_name(typed)
    names = {normalize_name(card.name), normalize_name(shop_listed_name(card))}
    return any(
        n.startswith(typed_n + ",")
        or SequenceMatcher(None, typed_n, n).ratio() >= CHECK_CONFIDENT_RATIO
        for n in names
    )

# Verified against when a login names an unknown or password-less account,
# so those attempts cost the same argon2 work as a wrong password.
_DUMMY_PASSWORD_HASH = hash_password("cz-mtg-compare-dummy-password")

# Each argon2 call allocates 64 MiB; bound how many run at once so a burst of
# logins cannot spike memory or starve the default thread pool (the mailer).
_PASSWORD_WORK = asyncio.Semaphore(2)

# Marks an OAuth ``state`` whose flow started on the English site.
_STATE_EN_SUFFIX = ".en"


async def _hash_work(fn: Callable[..., Any], *args: Any) -> Any:
    async with _PASSWORD_WORK:
        return await asyncio.to_thread(fn, *args)


class _SlotReleasingStreamingResponse(StreamingResponse):
    """A streaming response that calls ``on_close`` (idempotent) once the ASGI
    call ends, however it ends."""

    def __init__(self, content, on_close: Callable[[], None], **kwargs: Any) -> None:
        super().__init__(content, **kwargs)
        self._on_close = on_close

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._on_close()


def create_app(
    service: CardCompareService | None = None,
    db_settings: DatabaseSettings | None = None,
    auth_settings: AuthCookieSettings | None = None,
    mailer: Mailer | None = None,
    google_oauth_settings: GoogleOAuthSettings | None = None,
    google_oauth_client: GoogleOAuthClient | None = None,
    rate_limit_settings: RateLimitSettings | None = None,
    quota_settings: QuotaSettings | None = None,
    billing_provider: Any | None = None,
    clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    svc = service or default_service
    settings = db_settings or DatabaseSettings.from_env()
    auth = auth_settings or AuthCookieSettings.from_env()
    mailer_instance: Mailer = mailer or mailer_from_env()
    google_settings = google_oauth_settings or GoogleOAuthSettings.from_env()
    # Only construct the real client when fully configured; tests inject
    # their own. When the deployment hasn't set credentials, leave the
    # client at None and let the endpoints surface a 503.
    google_client: GoogleOAuthClient | None = google_oauth_client
    if google_client is None and google_settings.is_configured:
        google_client = AuthlibGoogleOAuthClient(google_settings)
    now_fn = clock or (lambda: datetime.now(UTC))
    quota = QuotaService(quota_settings or QuotaSettings.from_env(), now_fn)
    # Only settings read from the environment are checked; injected ones are the caller's call.
    check_production_config(
        database_url=settings.url if db_settings is None else None,
        logging_mailer=mailer is None and isinstance(mailer_instance, LoggingMailer),
        quota_secret_missing=(
            quota_settings is None
            and quota.enabled
            and not os.environ.get("CZ_MTG_QUOTA_HASH_SECRET")
        ),
        cookie_insecure=auth_settings is None and not auth.secure,
        quota_disabled=quota_settings is None and not quota.enabled,
    )
    billing = billing_provider if billing_provider is not None else provider_from_env(now_fn)
    # The production guard keys off this variable; starting the ASGI app
    # directly (uvicorn cz_mtg_compare.web.app:app) must not skip it.
    if (
        db_settings is None
        and auth_settings is None
        and not os.environ.get("CZ_MTG_PUBLIC_BASE_URL", "").strip()
    ):
        raise RuntimeError(
            "CZ_MTG_PUBLIC_BASE_URL is not set. Set it to the public origin "
            "(https://cardtutor.example) or, for local work, a loopback URL "
            "(http://127.0.0.1:8080)."
        )
    mail_cap = AddressMailCap()
    mail_budget = MailBudget.from_env(now_fn)
    signup_counter = DailyCounter()
    export_limit = UserWindowLimit(EXPORTS_PER_HOUR, 3600)
    login_failures = UserWindowLimit(LOGIN_FAILURES_PER_ACCOUNT, LOGIN_WINDOW_S)
    login_retries = UserWindowLimit(1, LOGIN_WINDOW_S)
    signup_per_ip = positive_int_env("CZ_MTG_SIGNUP_PER_IP_PER_DAY", 5)
    public_base_url = urlsplit(google_settings.redirect_uri)._replace(path="").geturl().rstrip("/")

    def _cookie_value(request: Request, session: Any) -> str:
        """The cookie value of a session: freshly created ones carry it; an
        existing one is keyed by its hash in the DB, so echo the request's cookie."""
        return getattr(session, "raw_id", None) or request.cookies[auth.session_cookie]

    async def _drop_caller_session(request: Request, db: Any) -> None:
        """Delete the caller's existing session row (if any) so a new
        login/signup rotates it. The middleware expunged the loaded
        instance, so reload by id."""
        current = request.state.session
        if current is not None:
            old = await db.get(Session, current.id)
            if old is not None:
                await delete_session(db, old)

    async def _settle(db: Any, *, commit: bool = False) -> bool:
        """Flush or commit; False (rolled back) when a concurrent request won a
        unique constraint, e.g. two callbacks creating the same new user."""
        try:
            await (db.commit() if commit else db.flush())
        except IntegrityError:
            await db.rollback()
            return False
        return True

    async def _reset_password_mail_quietly(email: str, lang: Lang) -> None:
        # Runs after the response, so known and unknown addresses cost the
        # caller the same; must never raise or log the URL or the address.
        try:
            async with app.state.session_factory() as db:
                user = (
                    await db.execute(select(User).where(User.email == email))
                ).scalar_one_or_none()
                if (
                    user is None
                    or await has_recent_token(db, user)
                    or await reset_limit_reached(db, user)
                ):
                    return
                if not mail_budget.spend():
                    log.warning("daily mail budget exhausted; password reset mail not sent")
                    return
                raw_token = await issue_reset_token(db, user)
                await db.commit()
                to = user.email
            await mailer_instance.send_password_reset_email(
                to=to, reset_url=build_reset_url(raw_token, lang), lang=lang
            )
        except Exception as exc:  # noqa: BLE001 — best-effort delivery
            log.warning("password reset mail failed: %s", type(exc).__name__)

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine_from_settings(settings)
        app.state.db_engine = engine
        app.state.session_factory = session_factory_from_engine(engine)
        await run_maintenance(app.state.session_factory, quota, prune=False)
        maintenance = asyncio.create_task(
            maintenance_loop(app.state.session_factory, quota)
        )
        try:
            yield
        finally:
            maintenance.cancel()
            await asyncio.gather(maintenance, return_exceptions=True)
            await engine.dispose()
            await http_client.close_client()

    app = FastAPI(
        title="cz-mtg-compare",
        version="0.7.0",
        description=(
            "Czech MTG price aggregator. Read-only HTTP surface over the same "
            "engine that powers the MCP server (search_card, optimize_decklist, "
            "lookup_card, list_shops). See issue #9 for the roadmap."
        ),
        lifespan=_lifespan,
        # No public API docs in production.
        **(
            {"docs_url": None, "redoc_url": None, "openapi_url": None}
            if is_production()
            else {}
        ),
    )

    app.state.mail_cap = mail_cap

    # The calls below add CSRF, SessionLoader, RateLimit, BodySizeLimit,
    # UnhandledError and SecurityHeaders in that order. Starlette applies the
    # last one added first, so at request time SessionLoader runs before CSRF
    # and the CSRF check can read request.state.session.
    app.add_middleware(CSRFMiddleware, settings=auth)
    app.add_middleware(SessionLoaderMiddleware, settings=auth)
    # Reject excessive traffic before session DB reads or upstream requests.
    app.add_middleware(
        RateLimitMiddleware,
        settings=rate_limit_settings or RateLimitSettings.from_env(),
    )
    # Oversized bodies are refused before anything reads them.
    app.add_middleware(BodySizeLimitMiddleware)
    # An unhandled exception becomes a 500 here, inside the headers middleware
    # (Starlette's own 500 handler sits outside all user middleware).
    app.add_middleware(UnhandledErrorMiddleware)
    # Outermost: every response (413, 429, 403, 500 included) gets the security headers.
    app.add_middleware(SecurityHeadersMiddleware)

    app.add_exception_handler(RequestValidationError, validation_error_handler)

    @app.exception_handler(ValueError)
    async def _value_error_handler(_request: Request, exc: ValueError) -> JSONResponse:
        # Only decklist errors carry text meant for the caller; anything else
        # may hold pydantic or internal details.
        detail = str(exc) if isinstance(exc, DecklistError) else "invalid request"
        return JSONResponse(status_code=400, content={"detail": detail})

    @app.exception_handler(AccountFeatureNotSupported)
    async def _capability_handler(
        _request: Request, exc: AccountFeatureNotSupported
    ) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "shop": exc.shop_id,
                "feature": exc.feature,
            },
        )

    @app.get("/v1/health", tags=["meta"])
    async def health() -> JSONResponse:
        """Liveness plus a database round trip, so uptime monitoring sees a
        broken database. A real table read, not ``SELECT 1``: SQLite answers that
        without touching the file, so a missing schema or a corrupt file would
        pass. The body never carries error detail."""
        try:
            async with asyncio.timeout(HEALTH_DB_TIMEOUT_S):
                async with app.state.session_factory() as db:
                    await db.execute(select(User.id).limit(1))
        except Exception as exc:  # noqa: BLE001 - any failure means unavailable
            log.warning("health check failed: %s", type(exc).__name__)
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return JSONResponse(content={"status": "ok"})

    @app.get("/v1/config", tags=["meta"])
    def public_config() -> dict[str, Any]:
        """Public feature availability, never provider credentials or secrets."""
        return {
            "beta": quota.settings.beta_free_premium,
            "auth": {"email_password": True, "google": google_client is not None},
            "feedback": {"enabled": True},
            "billing": {
                "enabled": billing is not None,
                "provider": getattr(billing, "name", None),
            },
            "search": {
                "free": not quota.enabled,
                "quota_enabled": quota.enabled,
                "max_name_length": MAX_NAME_LENGTH,
            },
        }

    @app.get("/v1/fx", tags=["meta"])
    async def exchange_rates() -> dict[str, float | None]:
        """CZK per 1 EUR for the website's currency switch; null when only the
        built-in estimate is left (the site then stays in CZK)."""
        return {"eur_czk": await published_rate_to_czk("EUR")}

    @app.get("/v1/shops/catalog", tags=["shops"])
    def list_shop_catalog():
        return shop_catalog(svc.aggregator.shop_ids)

    @app.get("/v1/shops", response_model=list[ShopStatus], tags=["shops"])
    def list_shops() -> list[ShopStatus]:
        return svc.list_shops()

    @app.get("/v1/shops/capabilities", tags=["shops"])
    def shop_capabilities() -> list[dict[str, Any]]:
        # Whether the operator configured shop credentials is not public.
        return [
            {k: v for k, v in entry.items() if k != "credentials_configured"}
            for entry in svc.shop_account_capabilities()
        ]

    def _refuse_cross_site(request: Request) -> JSONResponse | None:
        """403 for a request another site started. No header (non-browser
        client, older browser) passes."""
        if request.headers.get("sec-fetch-site", "same-origin") in ("same-origin", "none"):
            return None
        return JSONResponse(status_code=403, content={"detail": "cross-site request"})

    async def _resolve_for_quota(request: Request, name: str) -> tuple[CardInfo | None, str]:
        """The resolved card (handed on to the service so it is resolved once)
        and the name the quota counts the card under: the Scryfall-confirmed
        one when the typed name resolves, else the typed name. A caller who is
        out of searches for today gets the cached card only."""
        card = await svc.resolve_card(name, cached_only=not await quota.may_lookup(request))
        return card, name if card is None else shop_listed_name(card)

    @app.get("/v1/cards/search", response_model=list[Offer], tags=["cards"])
    async def search_card(
        request: Request,
        name: CardName,
        edition: str | None = Query(default=None, max_length=MAX_NAME_LENGTH),
        in_stock_only: bool = True,
        include_non_playable: bool = False,
        shops: list[ShopId] | None = Query(default=None),
        exclude_shops: list[ShopId] | None = Query(default=None),
    ) -> list[Offer] | JSONResponse:
        if (refused := _refuse_cross_site(request)) is not None:
            return refused
        resolved: dict[str, CardInfo | None] = {}  # set when the quota resolved the name

        async def run(effective: list[ShopId] | None) -> list[Offer]:
            return await svc.search_card(
                **resolved,
                name=name,
                edition=edition,
                in_stock_only=in_stock_only,
                include_non_playable=include_non_playable,
                shops=effective,
                exclude_shops=exclude_shops,
            )

        if not quota.enabled:
            return await run(shops)
        card, canonical = await _resolve_for_quota(request, name)
        resolved.update(card=card)
        gated = await quota.gate(
            request,
            kind="card",
            key=card_key(canonical),
            label=canonical,
            run=run,
            chargeable=lambda offers: len(offers) > 0,
            shops=shops,
            empty_means_all=True,  # search_card treats [] as all shops
        )
        return gated if isinstance(gated, JSONResponse) else gated.result

    @app.get("/v1/cards/compare", response_model=CompareResponse, tags=["cards"])
    async def compare_card(
        request: Request,
        name: CardName,
        edition: str | None = Query(default=None, max_length=MAX_NAME_LENGTH),
        in_stock_only: bool = True,
        include_non_playable: bool = False,
        shops: list[ShopId] | None = Query(default=None),
        exclude_shops: list[ShopId] | None = Query(default=None),
    ) -> CompareResponse | JSONResponse:
        """Offers and diagnostics from this request, including failed shops."""
        if (refused := _refuse_cross_site(request)) is not None:
            return refused
        resolved: dict[str, CardInfo | None] = {}  # set when the quota resolved the name

        async def run(effective: list[ShopId] | None) -> SearchResult:
            return await svc.compare_card(
                **resolved,
                name=name,
                edition=edition,
                in_stock_only=in_stock_only,
                include_non_playable=include_non_playable,
                shops=effective,
                exclude_shops=exclude_shops,
            )

        if not quota.enabled:
            return CompareResponse(**(await run(shops)).model_dump(), quota=None)
        card, canonical = await _resolve_for_quota(request, name)
        resolved.update(card=card)
        gated = await quota.gate(
            request,
            kind="card",
            key=card_key(canonical),
            label=canonical,
            run=run,
            chargeable=lambda result: len(result.offers) > 0,
            shops=shops,
        )
        if isinstance(gated, JSONResponse):
            return gated
        return CompareResponse(
            **gated.result.model_dump(), quota=quota.compare_quota(gated)
        )

    @app.get("/v1/cards/lookup", response_model=CardInfo | None, tags=["cards"])
    async def lookup_card(
        name: CardName,
        exact: bool = False,
    ) -> CardInfo | JSONResponse | None:
        if svc.scryfall_backing_off():
            # Answer from the disk cache while Scryfall backs off; only an
            # uncached name gets the 502.
            cached = svc.scryfall.exact_cached([name]).get(name.lower())
            if cached is not None:
                return cached
            return JSONResponse(status_code=502, content={"detail": "Lookup unavailable"})
        try:
            return await svc.lookup_card(name, exact=exact)
        except (httpx.HTTPError, ValueError, TimeoutError) as exc:
            svc.start_scryfall_backoff(exc)
            log.warning("scryfall lookup failed: %s", type(exc).__name__)
            return JSONResponse(status_code=502, content={"detail": "Lookup unavailable"})

    @app.get(
        "/v1/cards/autocomplete",
        response_model=AutocompleteResponse,
        tags=["cards"],
    )
    async def autocomplete_card(
        q: str = Query(min_length=AUTOCOMPLETE_MIN_LENGTH, max_length=MAX_NAME_LENGTH),
    ) -> AutocompleteResponse | JSONResponse:
        """Card-name suggestions for a search box; never more than 10."""
        query = q.strip()
        if len(query) < AUTOCOMPLETE_MIN_LENGTH:
            return AutocompleteResponse(suggestions=[])
        try:
            suggestions = await svc.scryfall.autocomplete(query, limit=AUTOCOMPLETE_LIMIT)
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("scryfall autocomplete failed: %s", type(exc).__name__)
            return JSONResponse(
                status_code=502,
                content={"detail": "Autocomplete unavailable"},
            )
        return AutocompleteResponse(suggestions=suggestions)

    @app.get("/v1/cards/prints", response_model=PrintsResponse, tags=["cards"])
    async def card_prints(
        name: CardName,
    ) -> PrintsResponse | JSONResponse:
        """Paper printings of an exact card name, newest first, one per set."""
        exact_name = name.strip()
        if not exact_name:
            return PrintsResponse(prints=[])
        try:
            prints = await svc.scryfall.prints(exact_name)
        except (httpx.HTTPError, ValueError, TimeoutError) as exc:
            log.warning("scryfall prints failed: %s", type(exc).__name__)
            return JSONResponse(
                status_code=502,
                content={"detail": "Prints unavailable"},
            )
        return PrintsResponse(prints=prints)

    @app.post("/v1/cards/images", response_model=CardImagesResponse, tags=["cards"])
    async def card_images(payload: CardImagesRequest) -> CardImagesResponse:
        """Images for a list of exact card names. Open to everyone and never
        charged; names without a game card image are left out."""
        unique: dict[str, str] = {}  # lowercased -> first spelling
        for name in payload.names:
            unique.setdefault(name.lower(), name)
        names = list(unique.values())
        if svc.scryfall_backing_off():
            cards = svc.scryfall.exact_cached(names)
        else:
            try:
                cards = await asyncio.wait_for(svc.scryfall.exact_many(names), IMAGES_TIMEOUT_S)
            except (httpx.HTTPError, ValueError, TimeoutError) as exc:
                svc.start_scryfall_backoff(exc)
                log.warning("scryfall card images failed: %s", type(exc).__name__)
                # A timeout carries no partial; stale cache files count too.
                cards = {**svc.scryfall.exact_cached(names), **getattr(exc, "partial", {})}
        return CardImagesResponse(
            images=[
                CardImage(name=name, card=shop_listed_name(card), image_url=card.image_url)
                for key, name in unique.items()
                if is_game_card(card := cards.get(key)) and card.image_url
            ]
        )

    @app.post(
        "/v1/decklists/check",
        response_model=DecklistCheckResponse,
        tags=["decklists"],
    )
    async def check_decklist(
        payload: DecklistCheckRequest, request: Request
    ) -> DecklistCheckResponse | JSONResponse:
        """Verify card names against Scryfall. Same access as the bulk search
        but never charges (``reserve`` writes nothing, ``charge`` is not called)."""
        if (denied := await quota.bulk_precheck(request)) is not None:
            return denied
        parsed, unique_entries = _unique_entries(payload.decklist)
        if quota.enabled:
            # Same key as the search of this list, so a list already searched
            # today passes; no ``cards=``: the search enforces the plan's cap.
            key, _, _ = _decklist_quota_key(payload.decklist)
            reservation = await quota.reserve(request, kind="decklist", key=key)
            if isinstance(reservation, JSONResponse):
                return reservation

        def unverified(name: str, count: int) -> DecklistCheckEntry:
            return DecklistCheckEntry(name=name, count=count, status="ok", card=name)

        async def lookup() -> list[DecklistCheckEntry]:
            # Scryfall failing or backing off: fail open like the optimizer, every
            # name passes unverified (the parser already rejected over-long names).
            if svc.scryfall_backing_off():
                # Names cached on disk are still verified; the rest pass unverified.
                cached = svc.scryfall.exact_cached([e.name for e in unique_entries])
                return [
                    DecklistCheckEntry(
                        name=e.name, count=e.quantity, status="ok", card=shop_listed_name(card)
                    )
                    if is_game_card(card := cached.get(e.name.lower()))
                    else unverified(e.name, e.quantity)
                    for e in unique_entries
                ]
            exact = await svc.scryfall.exact_many([e.name for e in unique_entries])
            # Only the first CHECK_FALLBACK_BUDGET collection misses (list order)
            # get per-name requests; the rest pass unverified as "ok" so one
            # caller cannot flood the shared Scryfall throttle.
            budget = {
                e.name.lower()
                for e in [e for e in unique_entries if e.name.lower() not in exact][:CHECK_FALLBACK_BUDGET]
            }

            suggestion_calls = CHECK_SUGGESTION_BUDGET

            def spend() -> bool:
                nonlocal suggestion_calls
                suggestion_calls -= 1
                return suggestion_calls >= 0

            async def verify(name: str, count: int) -> DecklistCheckEntry:
                card = exact.get(name.lower())
                if card is None and (name.lower() not in budget or svc.scryfall_backing_off()):
                    return unverified(name, count)
                card = card or await svc.scryfall.resolve(name, exact=True)
                if is_game_card(card):
                    return DecklistCheckEntry(name=name, count=count, status="ok", card=shop_listed_name(card))
                if card is None:
                    # No exact hit: a plausible fuzzy game card is a suggestion.
                    card = await svc.scryfall.resolve(name, exact=False)
                    if is_game_card(card) and is_plausible_suggestion(name, shop_listed_name(card)):
                        return await suggestion(name, count, card)
                # A token or other non-game hit is never "ok" or suggested; a
                # typo or a name too short ("Ragavan") may still complete to a card.
                try:
                    card = await svc.suggest_game_card(name, spend)
                except SuggestionUnavailable:
                    # Budget spent or Scryfall failing: unverified, not unknown.
                    return unverified(name, count)
                if card is None:
                    return DecklistCheckEntry(name=name, count=count, status="unknown")
                return await suggestion(name, count, card)

            slots = asyncio.Semaphore(LIST_LOOKUP_CONCURRENCY)

            async def one(name: str, count: int) -> DecklistCheckEntry:
                try:
                    async with slots:
                        return await verify(name, count)
                except (httpx.HTTPError, ValueError, TimeoutError) as exc:
                    svc.start_scryfall_backoff(exc)
                    log.warning("scryfall name check failed: %s", type(exc).__name__)
                    return unverified(name, count)

            async def suggestion(name: str, count: int, card: CardInfo) -> DecklistCheckEntry:
                """A suggestion entry; ``confident`` only for a legend shorthand
                or a typo fix. A shorthand ("Bolt") is swapped for the most
                popular card containing it, when Scryfall answers in budget."""
                suggested = shop_listed_name(card)
                confident = _is_confident_suggestion(name, card)
                typed_n = normalize_name(name)
                if not confident and len(typed_n) >= 3 and typed_n in normalize_name(suggested) and spend():
                    try:
                        for popular in await svc.scryfall.popular_containing(name):
                            listed = shop_listed_name(popular)
                            if is_game_card(popular) and typed_n in normalize_name(listed):
                                suggested = listed
                                break
                    except (httpx.HTTPError, ValueError):
                        pass  # keep the text-similarity suggestion
                return DecklistCheckEntry(
                    name=name, count=count, status="suggestion", card=suggested, confident=confident
                )

            return list(await asyncio.gather(*(one(e.name, e.quantity) for e in unique_entries)))

        try:
            entries = await asyncio.wait_for(lookup(), CHECK_TIMEOUT_S)
        except (httpx.HTTPError, ValueError, TimeoutError) as exc:
            svc.start_scryfall_backoff(exc)
            log.warning("scryfall name check failed: %s", type(exc).__name__)
            entries = [unverified(e.name, e.quantity) for e in unique_entries]
        return DecklistCheckResponse(entries=entries, unparsed=parsed.errors)

    @app.post(
        "/v1/decklists/optimize",
        response_model=DecklistOptimization,
        tags=["decklists"],
    )
    async def optimize_decklist(
        payload: OptimizeDecklistRequest, request: Request
    ) -> DecklistOptimization | JSONResponse:
        async def run(effective: list[ShopId] | None) -> DecklistOptimization:
            try:
                return await svc.optimize_decklist(
                    decklist=payload.decklist,
                    in_stock_only=payload.in_stock_only,
                    include_non_playable=payload.include_non_playable,
                    shops=effective,
                    exclude_shops=payload.exclude_shops,
                    strategy=payload.strategy,
                    min_condition=payload.min_condition,
                )
            except (DecklistError, ValidationError):
                raise  # a ValidationError may carry internal details
            except ValueError as exc:  # cap / option messages are meant for the caller
                raise DecklistError(str(exc)) from exc

        if (denied := await quota.bulk_precheck(request)) is not None:
            return denied
        # The unique-card cap first, as on the other list routes: a refusal
        # spends no attempt and takes no run slot.
        _unique_entries(payload.decklist)
        if not quota.enabled:
            return await run(payload.shops)
        # Parse first: ValueError -> 400 without touching the quota. Strategy
        # and shop filters are not part of the key (switching them is free).
        key, pieces, unique = _decklist_quota_key(payload.decklist)
        gated = await quota.gate(
            request,
            kind="decklist",
            key=key,
            label=_decklist_label(unique, pieces),
            run=run,
            chargeable=lambda _result: True,
            shops=payload.shops,
            empty_means_all=True,  # the optimizer treats [] as all shops
            cards=unique,
            exclusive=True,
        )
        return gated if isinstance(gated, JSONResponse) else gated.result

    def _unique_entries(decklist: str):
        """``unique_decklist_entries`` with its cap message marked caller-safe."""
        try:
            return unique_decklist_entries(decklist)
        except (DecklistError, ValidationError):
            raise  # a ValidationError may carry internal details
        except ValueError as exc:
            raise DecklistError(str(exc)) from exc

    def _decklist_quota_key(decklist: str) -> tuple[str, int, int]:
        """(quota key, total pieces, distinct card count) of a decklist."""
        entries = parse_decklist(decklist).entries
        lines = sorted(f"{e.quantity} {normalize_name(e.name)}" for e in entries)
        key = hashlib.sha256("\n".join(lines).encode()).hexdigest()
        return key, sum(e.quantity for e in entries), len({e.name.lower() for e in entries})

    def _czech_plural(n: int, one: str, few: str, many: str) -> str:
        return f"{n} {one if n == 1 else few if 2 <= n <= 4 else many}"

    def _decklist_label(cards: int, pieces: int) -> str:
        """History label, e.g. ``Seznam: 12 karet, 60 kusů``."""
        return (
            f"Seznam: {_czech_plural(cards, 'karta', 'karty', 'karet')}, "
            f"{_czech_plural(pieces, 'kus', 'kusy', 'kusů')}"
        )

    def _ndjson(event: dict[str, Any]) -> bytes:
        return (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode()

    @app.post("/v1/decklists/optimize/stream", tags=["decklists"])
    async def optimize_decklist_stream(
        payload: OptimizeDecklistRequest, request: Request
    ) -> Response:
        """Same checks and body as ``/v1/decklists/optimize``. Denials are plain
        JSON responses; on success an NDJSON stream: ``start``, one ``card``
        per finished card, then ``result`` (or ``error``)."""
        # Dedupe like the optimizer does and enforce its card cap now: a
        # ValueError here is a 400 (as on the non-stream route), not an
        # error event after the headers are sent.
        if (denied := await quota.bulk_precheck(request)) is not None:
            return denied
        _, unique_entries = _unique_entries(payload.decklist)
        reservation = None
        run_token: int | None = None
        label = ""
        shops = payload.shops
        if quota.enabled:
            key, pieces, unique = _decklist_quota_key(payload.decklist)
            label = _decklist_label(unique, pieces)
            reservation = await quota.reserve(
                request,
                kind="decklist",
                key=key,
                shops=payload.shops,
                empty_means_all=True,
                cards=unique,
                attempt=True,
            )
            if isinstance(reservation, JSONResponse):
                return reservation
            run_token = quota.acquire_run(reservation.caller)
            if run_token is None:
                return quota.running_response(reservation)
            shops = reservation.effective_shops
        names = [e.name for e in unique_entries]

        async def events():
            queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

            def on_progress(done: int, total: int, name: str, offers: int) -> None:
                queue.put_nowait(
                    {"event": "card", "done": done, "total": total, "name": name, "offers": offers}
                )

            task = asyncio.ensure_future(
                svc.optimize_decklist(
                    decklist=payload.decklist,
                    in_stock_only=payload.in_stock_only,
                    include_non_playable=payload.include_non_playable,
                    shops=shops,
                    exclude_shops=payload.exclude_shops,
                    strategy=payload.strategy,
                    on_progress=on_progress,
                    min_condition=payload.min_condition,
                )
            )
            task.add_done_callback(lambda _t: queue.put_nowait(None))
            try:
                yield _ndjson({"event": "start", "total": len(names), "cards": names})
                while (item := await queue.get()) is not None:
                    yield _ndjson(item)
                if task.cancelled() or task.exception() is not None:
                    exc = None if task.cancelled() else task.exception()
                    log.warning("decklist stream failed: %s", type(exc).__name__)
                    yield _ndjson({"event": "error", "detail": "search failed"})
                    return
                result = task.result()
                quota_body: dict[str, Any] | None = None
                charged = False
                usage_id: str | None = None
                try:
                    if reservation is not None:
                        # A charge must not outlive a lost client. Shield the
                        # insert (a cancel between commit and the follow-up
                        # count would leave a row nobody can refund), then
                        # refund when the client is gone. The row is kept only
                        # if the result event is actually handed to the stream.
                        with anyio.CancelScope(shield=True):
                            outcome = await quota.charge(request, reservation, label=label)
                            if not isinstance(outcome, JSONResponse) and outcome.charged:
                                usage_id = outcome.usage_id
                                if await quota._disconnected(request):
                                    await quota._refund(request, usage_id)
                                    usage_id = None
                                    return
                        if isinstance(outcome, JSONResponse):
                            body = json.loads(outcome.body)
                            if outcome.status_code == 402:
                                yield _ndjson(
                                    {"event": "error", "code": body["code"], "quota": body["quota"]}
                                )
                            else:
                                yield _ndjson({"event": "error", "detail": body["detail"]})
                            return
                        charged = outcome.charged
                        quota_body = quota.compare_quota(outcome).model_dump(mode="json")
                    yield _ndjson(
                        {
                            "event": "result",
                            "data": result.model_dump(mode="json"),
                            "quota": quota_body,
                            "charged": charged,
                        }
                    )
                except BaseException:
                    # Cancelled/closed before the result went out: undo the charge.
                    if usage_id is not None:
                        with anyio.CancelScope(shield=True):
                            await quota._refund(request, usage_id)
                    raise
            finally:
                if run_token is not None:
                    quota.release_run(reservation.caller, run_token)
                # Client gone (or generator closed): stop the in-flight shop searches.
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        def release_slot() -> None:
            if run_token is not None:
                quota.release_run(reservation.caller, run_token)

        # The slot is also given back when the response ends without ever
        # starting ``events()`` (client gone before the first byte): its own
        # ``finally`` would never run then.
        return _SlotReleasingStreamingResponse(
            events(),
            release_slot,
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get("/v1/auth/csrf", tags=["auth"])
    async def issue_csrf(request: Request) -> JSONResponse:
        """Mint or refresh a CSRF token. Creates an anonymous session if
        the request has none. Returns the token in the body AND sets
        both the session and CSRF cookies on the response.

        Exempt from CSRF verification (see CSRF_EXEMPT_PATHS) because
        unauthenticated clients have no token to send yet."""
        factory = request.app.state.session_factory
        session = request.state.session

        async with factory() as db:
            if session is None:
                session = await create_session(db, auth, user_id=None)
                await db.commit()

            payload = {"csrf_token": session.csrf_token}
            response = JSONResponse(content=payload)
            attach_cookies(
                response,
                auth,
                session_id=_cookie_value(request, session),
                csrf_token=session.csrf_token,
                anonymous=session.user_id is None,
            )
            return response

    @app.get("/v1/auth/whoami", tags=["auth"])
    async def whoami(request: Request) -> dict[str, Any]:
        """Report the caller's auth state. Returns
        ``{"authenticated": false}`` for anonymous and missing sessions —
        callers shouldn't have to distinguish those two cases."""
        session = request.state.session
        if session is None or session.user_id is None:
            return {"authenticated": False, "user_id": None}
        return {"authenticated": True, "user_id": session.user_id}

    @app.get("/v1/auth/me", response_model=AccountProfile, tags=["auth"])
    async def account_profile(request: Request) -> JSONResponse:
        """The current account only; no identifier supplied by the client."""
        headers = {"Cache-Control": "no-store"}
        session = request.state.session
        if session is None or session.user_id is None:
            return JSONResponse(
                status_code=401,
                content={"detail": "authentication required"},
                headers=headers,
            )
        async with request.app.state.session_factory() as db:
            user = await db.get(User, session.user_id)
            if user is None:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "authentication required"},
                    headers=headers,
                )
            google = await db.execute(
                select(OAuthIdentity.id).where(
                    OAuthIdentity.user_id == user.id,
                    OAuthIdentity.provider == "google",
                )
            )
            created_at = user.created_at
            if created_at.tzinfo is None:
                # SQLite drops the offset on round-trip; stored values are UTC.
                created_at = created_at.replace(tzinfo=UTC)
            return JSONResponse(
                content=AccountProfile(
                    user_id=user.id,
                    email=user.email,
                    email_verified=user.email_verified,
                    has_password=user.password_hash is not None,
                    google_linked=google.first() is not None,
                    created_at=created_at,
                ).model_dump(mode="json"),
                headers=headers,
            )

    @app.get("/v1/auth/account/export", tags=["auth"])
    async def account_export(request: Request) -> JSONResponse:
        """Download everything held about the signed-in account (GDPR 15, 20)."""
        headers = {"Cache-Control": "no-store"}
        session = request.state.session
        if session is None or session.user_id is None:
            return JSONResponse(
                status_code=401, content={"detail": "authentication required"}, headers=headers
            )
        # A lax cookie rides along on a top-level GET from another site; refuse
        # before the budget is counted. No header (non-browser client) is fine.
        if (refused := _refuse_cross_site(request)) is not None:
            refused.headers.update(headers)
            return refused
        retry = export_limit.hit(session.user_id)
        if retry:
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many requests"},
                headers={**headers, "Retry-After": str(retry)},
            )
        now = now_fn().astimezone(UTC)
        async with request.app.state.session_factory() as db:
            user = await db.get(User, session.user_id)
            if user is None:
                return JSONResponse(
                    status_code=401, content={"detail": "authentication required"}, headers=headers
                )
            body = await build_account_export(db, user, now)
        headers["Content-Disposition"] = (
            f'attachment; filename="cardtutor-export-{now.date().isoformat()}.json"'
        )
        return JSONResponse(content=body, headers=headers)

    @app.post(
        "/v1/auth/signup",
        response_model=AuthenticatedUser,
        status_code=201,
        tags=["auth"],
    )
    async def signup(
        payload: SignupRequest,
        request: Request,
        lang: str | None = Query(default=None),
    ) -> JSONResponse:
        """Create a new email/password account and log the user in.

        Email is stored lowercase to avoid duplicate accounts like
        Alice@Example.com vs alice@example.com. The password is hashed
        with argon2id; the plaintext is never logged or persisted.

        A session is minted and the cookies are set on the response, so
        the client is immediately authenticated — same as a fresh
        login. The session has full privileges before email verification
        (PR4); that's intentional for v1 so users can use the product
        right away. Verification gates land with PR4 if a route needs
        them.
        """
        email = payload.email.lower()
        factory = request.app.state.session_factory

        now_utc = now_fn().astimezone(UTC)
        signup_day = now_utc.date()
        signup_subject = quota.ip_subject(request)
        if not mail_budget.available():
            log.warning("daily mail budget exhausted; signup refused")
            return JSONResponse(
                status_code=503, content={"detail": "signup temporarily unavailable"}
            )

        # Count the attempt before the argon2 hash and the commit: concurrent
        # signups from one address cannot all pass an "is there room" check.
        # Every attempt counts, also one refused with 409 (duplicate address).
        if not signup_counter.hit(signup_subject, signup_day, signup_per_ip):
            retry = max(1, math.ceil(
                (datetime.combine(signup_day + timedelta(days=1), time.min, UTC) - now_utc)
                .total_seconds()
            ))
            return JSONResponse(
                status_code=429,
                content={"detail": "too many signups"},
                headers={"Retry-After": str(retry)},
            )

        async with factory() as db:
            existing = await db.execute(select(User).where(User.email == email))
            if existing.scalar_one_or_none() is not None:
                return JSONResponse(
                    status_code=409,
                    content={"detail": "email already registered"},
                )

            user = User(
                email=email,
                password_hash=await _hash_work(hash_password, payload.password),
            )
            db.add(user)
            await db.flush()

            await _drop_caller_session(request, db)
            session = await create_session(db, auth, user_id=user.id)
            raw_token = await issue_token(db, user)
            await db.commit()

            # Send AFTER commit so a delivery error doesn't leave the
            # user with no DB row but a delivered email pointing at a
            # ghost. Mailer failures are caught below — signup still
            # succeeds; the user can request a resend from settings. Over the
            # per-address cap (account delete + re-register loops) no mail goes.
            if mail_cap.allow(user.email) and mail_budget.spend():
                try:
                    await send_verification_email(
                        mailer_instance,
                        to=user.email,
                        raw_token=raw_token,
                        lang=parse_lang(lang),
                    )
                except Exception as exc:  # noqa: BLE001 — best-effort delivery
                    log.warning(
                        "verification email delivery failed: %s", type(exc).__name__
                    )

            body = AuthenticatedUser(
                user_id=user.id, email=user.email, email_verified=user.email_verified
            ).model_dump()
            response = JSONResponse(status_code=201, content=body)
            attach_cookies(
                response,
                auth,
                session_id=session.raw_id,
                csrf_token=session.csrf_token,
            )
            return response

    @app.post(
        "/v1/auth/login",
        response_model=AuthenticatedUser,
        tags=["auth"],
    )
    async def login(payload: LoginRequest, request: Request) -> JSONResponse:
        """Verify credentials and mint a fresh session.

        Always returns the same error on bad email AND bad password so
        the response can't be used as a user-enumeration oracle. On
        successful login the caller's previous session row, if any, is
        deleted and a new one created in the same transaction.
        """
        email = payload.email.lower()
        factory = request.app.state.session_factory
        # After too many wrong passwords for one e-mail (from anywhere), each client
        # address gets one attempt per window for it, so the owner is never locked out.
        retry_key = f"{email}|{quota.ip_subject(request)}"
        if login_failures.full(email):
            retry = login_retries.hit(retry_key)
            if retry:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many requests"},
                    headers={"Retry-After": str(retry)},
                )

        invalid_credentials = JSONResponse(
            status_code=401,
            content={"detail": "invalid email or password"},
        )

        async with factory() as db:
            result = await db.execute(select(User).where(User.email == email))
            user = result.scalar_one_or_none()
            if user is None or user.password_hash is None:
                await _hash_work(verify_password, _DUMMY_PASSWORD_HASH, payload.password)
                login_failures.hit(email)
                return invalid_credentials
            if not await _hash_work(
                verify_password, user.password_hash, payload.password
            ):
                login_failures.hit(email)
                return invalid_credentials

            # Upgrade the hash if argon2's defaults have moved on since
            # the row was last written. Safe to do here because we
            # already have the plaintext in hand and have just
            # validated it.
            if needs_rehash(user.password_hash):
                user.password_hash = await _hash_work(hash_password, payload.password)

            await _drop_caller_session(request, db)
            session = await create_session(db, auth, user_id=user.id)
            await db.commit()
            login_failures.forget(email)
            login_retries.forget(retry_key)

            body = AuthenticatedUser(
                user_id=user.id, email=user.email, email_verified=user.email_verified
            ).model_dump()
            response = JSONResponse(content=body)
            attach_cookies(
                response,
                auth,
                session_id=session.raw_id,
                csrf_token=session.csrf_token,
            )
            return response

    @app.post("/v1/auth/verify/request", status_code=202, tags=["auth"])
    async def verify_request(
        request: Request, lang: str | None = Query(default=None)
    ) -> JSONResponse:
        """Re-issue a verification token for the logged-in user and
        re-send the email. No-op (still 202) when the user is already
        verified — keeps the client side dumb."""
        session = request.state.session
        if session is None or session.user_id is None:
            return JSONResponse(
                status_code=401,
                content={"detail": "authentication required"},
            )

        factory = request.app.state.session_factory
        async with factory() as db:
            user = await db.get(User, session.user_id)
            if user is None:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "authentication required"},
                )
            if user.email_verified:
                return JSONResponse(status_code=202, content={"sent": False})

            # Throttled calls look exactly like successful ones: no token, no mail.
            if not await may_send_verification(db, user):
                return JSONResponse(status_code=202, content={"sent": True})
            # The budget is checked before the per-address slot is taken, so a
            # refusal never consumes one; ``spend`` cannot fail after ``available``.
            if not mail_budget.available():
                log.warning("daily mail budget exhausted; verification mail not sent")
                return JSONResponse(status_code=202, content={"sent": True})
            if not mail_cap.allow(user.email, cooldown=RESEND_COOLDOWN.total_seconds()):
                return JSONResponse(status_code=202, content={"sent": True})
            mail_budget.spend()

            raw_token = await issue_token(db, user)
            await db.commit()

            try:
                await send_verification_email(
                    mailer_instance,
                    to=user.email,
                    raw_token=raw_token,
                    lang=parse_lang(lang),
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("verification email delivery failed: %s", type(exc).__name__)

            return JSONResponse(status_code=202, content={"sent": True})

    @app.post("/v1/auth/verify/confirm", tags=["auth"])
    async def verify_confirm(
        payload: VerifyConfirmRequest, request: Request
    ) -> JSONResponse:
        """Spend a verification token. The token itself is the bearer
        credential — no session required (the typical UX is "user clicks
        a link on a device that isn't logged in"). Returns a generic
        error for any failure mode so the endpoint can't be probed for
        which tokens are valid vs already used vs expired."""
        factory = request.app.state.session_factory
        invalid = JSONResponse(
            status_code=400,
            content={"detail": "invalid or expired token"},
        )

        async with factory() as db:
            user = await consume_token(db, payload.token)
            if user is None:
                return invalid
            await db.commit()
            body = AuthenticatedUser(
                user_id=user.id, email=user.email, email_verified=user.email_verified
            ).model_dump()
            return JSONResponse(content=body)

    @app.get("/v1/auth/oauth/google/start", tags=["auth"])
    async def oauth_google_start(
        request: Request, lang: str | None = Query(default=None)
    ) -> Response:
        """Begin a Google OAuth flow. Creates an anonymous session (or
        reuses the caller's) to hold the random ``state`` that protects
        the callback, then 302s to Google. CSRF doesn't gate GET, so the
        only protection on this endpoint is the state we plant — and
        verify on /callback.
        """
        if google_client is None:
            return JSONResponse(
                status_code=503,
                content={"detail": "google oauth not configured"},
            )

        factory = request.app.state.session_factory
        existing = request.state.session
        state_token = secrets.token_urlsafe(32)
        if parse_lang(lang) == "en":
            # The state is the only thing that survives the trip to Google.
            state_token += _STATE_EN_SUFFIX

        async with factory() as db:
            if existing is None:
                session = await create_session(db, auth, user_id=None)
            else:
                session = await db.get(type(existing), existing.id)
                if session is None:  # raced with expiry
                    session = await create_session(db, auth, user_id=None)
            session.oauth_state = state_token
            if session.user_id is None:
                # A reused anonymous session must outlive the Google round trip.
                wanted = datetime.now(UTC) + auth.anon_session_ttl
                current = session.expires_at
                if current.tzinfo is None:
                    current = current.replace(tzinfo=UTC)
                if current < wanted:
                    session.expires_at = wanted
            await db.commit()
            session_id = _cookie_value(request, session)
            csrf_token = session.csrf_token
            session_is_anonymous = session.user_id is None

        auth_url = google_client.authorization_url(
            state=state_token, redirect_uri=google_settings.redirect_uri
        )
        response = RedirectResponse(url=auth_url, status_code=302)
        attach_cookies(
            response,
            auth,
            session_id=session_id,
            csrf_token=csrf_token,
            anonymous=session_is_anonymous,
        )
        return response

    @app.get("/v1/auth/oauth/google/callback", tags=["auth"])
    async def oauth_google_callback(
        request: Request,
        code: str | None = Query(default=None),
        state: str | None = Query(default=None),
        error: str | None = Query(default=None),
    ) -> Response:
        """Finish a Google OAuth flow. Verifies the state, exchanges the
        code for an ID token, then either creates a new local user,
        attaches the identity to an existing email/password account
        (only when Google reports ``email_verified``), or logs in an
        already-linked user."""
        if google_client is None:
            return JSONResponse(
                status_code=503,
                content={"detail": "google oauth not configured"},
            )

        cur_session = request.state.session
        factory = request.app.state.session_factory
        expected_state = cur_session.oauth_state if cur_session is not None else None
        # Language of the site the flow started on; "." is not in the token's alphabet.
        # Without a stored state (a repeated callback, no cookie) the query's suffix picks
        # the language of the error page: only one of two fixed prefixes, nothing is trusted.
        site = public_base_url + site_prefix(
            "en" if (expected_state or state or "").endswith(_STATE_EN_SUFFIX) else "cs"
        )

        def to_site(reason: str) -> RedirectResponse:
            # The browser lands on the website, never on a JSON body. The
            # reasons (cancelled, failed, link_refused) are a contract with the frontend,
            # see docs/dev/auth-and-security.md.
            return RedirectResponse(
                url=f"{site}/auth.html?oauth_error={reason}", status_code=303
            )

        generic_invalid = to_site("failed")

        # Single-use: snapshot the expected state and clear the row
        # BEFORE looking at anything else. Every callback burns the slot, so
        # an attacker who can replay the callback URL or brute-force the
        # state value can't keep trying.
        if expected_state:
            async with factory() as db:
                row = await db.get(type(cur_session), cur_session.id)
                if row is not None:
                    row.oauth_state = None
                    await db.commit()

        if error == "access_denied":
            return to_site("cancelled")
        if error is not None or not code or not state or not expected_state:
            return generic_invalid

        # Constant-time compare mirrors the CSRF middleware's pattern.
        import hmac as _hmac

        if not _hmac.compare_digest(expected_state.encode(), state.encode()):
            return generic_invalid

        try:
            info: GoogleUserInfo = await google_client.exchange_code(
                code=code, redirect_uri=google_settings.redirect_uri
            )
        except OAuthExchangeError:
            return generic_invalid

        # A profile that does not vouch for its address never creates an
        # account, links an identity or logs anyone in.
        if not info.email_verified:
            return generic_invalid

        async with factory() as db:
            # 1) existing oauth_identities row?
            identity_q = await db.execute(
                select(OAuthIdentity).where(
                    OAuthIdentity.provider == "google",
                    OAuthIdentity.provider_user_id == info.provider_user_id,
                )
            )
            identity = identity_q.scalar_one_or_none()

            if identity is not None:
                user = await db.get(User, identity.user_id)
                if user is None:  # orphaned — shouldn't happen with FK cascade
                    return generic_invalid
            else:
                # 2) match by email?
                user_q = await db.execute(
                    select(User).where(User.email == info.email)
                )
                user = user_q.scalar_one_or_none()

                if user is None:
                    # 3) brand new user.
                    user = User(
                        email=info.email,
                        email_verified=True,
                        password_hash=None,
                    )
                    db.add(user)
                    if not await _settle(db):
                        return generic_invalid
                elif user.password_hash is not None or not user.email_verified:
                    # The address was registered with a password (verified or
                    # not): whoever did that may not own it, and a squatter's
                    # password must not survive the real owner's Google login.
                    # Drop the password, sessions and outstanding tokens
                    # before the real owner takes over.
                    squatted = not user.email_verified
                    user.email_verified = True
                    user.password_hash = None
                    await db.execute(delete(Session).where(Session.user_id == user.id))
                    await invalidate_user_tokens(db, user.id)
                    await invalidate_verification_tokens(db, user.id)
                    # Identities linked to the squatted account are theirs too.
                    await db.execute(
                        delete(OAuthIdentity).where(OAuthIdentity.user_id == user.id)
                    )
                    # An unverified holder may be a squatter: their history must
                    # not become the owner's, so drop their searches and detach
                    # their feedback the way delete_user_account does. A verified
                    # account already proved the mailbox: its history is the
                    # owner's and stays. The subscription row is kept either way:
                    # an unverified account cannot check out, and a verified one
                    # keeps its billing relationship.
                    if squatted:
                        await db.execute(delete(SearchUsage).where(SearchUsage.user_id == user.id))
                        await db.execute(
                            update(Feedback)
                            .where(Feedback.user_id == user.id)
                            .values(user_id=None, email=None)
                        )

                # A verified, password-less account that already has a Google
                # identity with another subject: a second Google account must
                # not take it over (one identity per provider and user).
                if await has_provider_identity(db, user.id, "google"):
                    return to_site("link_refused")

                db.add(
                    OAuthIdentity(
                        provider="google",
                        provider_user_id=info.provider_user_id,
                        user_id=user.id,
                        email=info.email,
                    )
                )
                if not await _settle(db):
                    return generic_invalid

            # Rotate session: drop the old anon row, mint a fresh one
            # bound to this user. Same pattern as the email/password
            # login endpoint.
            old = await db.get(type(cur_session), cur_session.id)
            if old is not None:
                await delete_session(db, old)
            new_session = await create_session(db, auth, user_id=user.id)
            if not await _settle(db, commit=True):
                return generic_invalid

            session_id = new_session.raw_id
            csrf_token = new_session.csrf_token

        response = RedirectResponse(url=f"{site}/", status_code=302)
        attach_cookies(response, auth, session_id=session_id, csrf_token=csrf_token)
        return response

    @app.post("/v1/auth/password/forgot", status_code=202, tags=["auth"])
    async def password_forgot(
        payload: PasswordForgotRequest,
        request: Request,
        lang: str | None = Query(default=None),
    ) -> JSONResponse:
        """Mail a reset link when the account exists. Always 202
        ``{"sent": true}``: the lookup, the token checks, the token itself and
        the mail all happen in a background task, so neither the work nor the
        response time reveals whether the email is registered."""
        task = BackgroundTask(
            _reset_password_mail_quietly, payload.email.lower(), parse_lang(lang)
        )
        return JSONResponse(status_code=202, content={"sent": True}, background=task)

    @app.post("/v1/auth/password/reset", tags=["auth"])
    async def password_reset(
        payload: PasswordResetRequest, request: Request
    ) -> JSONResponse:
        """Set a new password from an emailed token. Does not log in or
        touch cookies; all of the user's sessions are revoked."""
        async with request.app.state.session_factory() as db:
            user = await consume_reset_token(db, payload.token)
            if user is None:
                return JSONResponse(
                    status_code=400, content={"detail": "invalid or expired token"}
                )
            user.password_hash = await _hash_work(hash_password, payload.password)
            user.email_verified = True
            await invalidate_user_tokens(db, user.id)
            await db.execute(delete(Session).where(Session.user_id == user.id))
            await db.commit()
            login_failures.forget(user.email.lower())  # the new password must work at once
        return JSONResponse(content={"ok": True})

    @app.post("/v1/auth/password/change", status_code=204, tags=["auth"])
    async def password_change(
        payload: PasswordChangeRequest, request: Request
    ) -> Response:
        """Change the password of the logged-in account; other sessions
        are revoked, the current one stays."""
        unauthenticated = JSONResponse(
            status_code=401, content={"detail": "authentication required"}
        )
        session = request.state.session
        if session is None or session.user_id is None:
            return unauthenticated
        async with request.app.state.session_factory() as db:
            user = await db.get(User, session.user_id)
            if user is None:
                return unauthenticated
            if user.password_hash is None:
                return JSONResponse(status_code=409, content={"detail": "password not set"})
            if not await _hash_work(
                verify_password, user.password_hash, payload.current_password
            ):
                return JSONResponse(
                    status_code=400, content={"detail": "invalid current password"}
                )
            user.password_hash = await _hash_work(hash_password, payload.new_password)
            await db.execute(
                delete(Session).where(
                    Session.user_id == user.id, Session.id != session.id
                )
            )
            await invalidate_user_tokens(db, user.id)
            await db.commit()
        return Response(status_code=204)

    @app.post("/v1/auth/account/delete", status_code=204, tags=["auth"])
    async def account_delete(
        payload: AccountDeleteRequest, request: Request
    ) -> Response:
        """Erase the logged-in account and clear its cookies. Accounts
        with a password must confirm it."""
        unauthenticated = JSONResponse(
            status_code=401, content={"detail": "authentication required"}
        )
        session = request.state.session
        if session is None or session.user_id is None:
            return unauthenticated
        async with request.app.state.session_factory() as db:
            user = await db.get(User, session.user_id)
            if user is None:
                return unauthenticated
            if user.password_hash is not None and (
                payload.password is None
                or not await _hash_work(
                    verify_password, user.password_hash, payload.password
                )
            ):
                return JSONResponse(
                    status_code=400, content={"detail": "invalid current password"}
                )
            try:
                await cancel_before_account_deletion(db, user.id, billing)
            except BillingProviderError:
                return JSONResponse(
                    status_code=502, content={"detail": "could not cancel subscription"}
                )
            await delete_user_account(db, user)
            await db.commit()
        response = Response(status_code=204)
        clear_cookies(response, auth)
        return response

    @app.post("/v1/auth/logout", status_code=204, tags=["auth"])
    async def logout(request: Request) -> Response:
        """Delete the current session (if any) and clear cookies.

        Returns 204 regardless of whether a session was present — the
        client should treat it as "you are now logged out" either way.
        """
        session = request.state.session
        factory = request.app.state.session_factory
        if session is not None:
            async with factory() as db:
                # Reattach the session row to this DB session so we can
                # delete it — SessionLoaderMiddleware expunged it after
                # loading.
                row = await db.get(type(session), session.id)
                if row is not None:
                    await delete_session(db, row)
                    await db.commit()

        response = Response(status_code=204)
        clear_cookies(response, auth)
        return response

    register_quota_routes(app, quota)
    register_saved_list_routes(app, clock=now_fn)
    register_feedback_routes(app, clock=now_fn, sender_subject=quota.ip_subject)
    register_billing_routes(
        app, provider=billing, quota_settings=quota.settings, clock=now_fn
    )

    return app


app = create_app()
