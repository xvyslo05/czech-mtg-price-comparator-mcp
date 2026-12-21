"""Billing: entitlement, subscription sync, provider selection and routes.

Stripe is the source of truth; webhook payloads only tell us *which*
subscription changed, the state itself is always re-read from the API, so
duplicate and out-of-order events converge on the current state."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from ..db.models import BillingEvent, Subscription, User
from .billing_provider import (
    BillingProvider,
    BillingProviderError,
    BillingSignatureError,
    DevBillingProvider,
    SubscriptionState,
    WebhookEvent,
)
from .email_verification import public_base_url
from .lang import parse_lang, site_prefix
from .plans import PAID_PLANS, PLANS, Plan, plan_by_id
from .stripe_client import StripeBillingProvider

if TYPE_CHECKING:  # quota.py imports entitled_plan from here
    from .quota import QuotaSettings

log = logging.getLogger(__name__)

ENTITLED_STATUSES = frozenset({"active", "trialing", "past_due"})
TERMINAL_STATUSES = frozenset({"canceled", "incomplete_expired"})
# Missed-webhook failsafe: access ends this long after current_period_end
# unless a newer sync pushed the period forward.
PERIOD_GRACE = timedelta(days=3)

STRIPE_SECRET_ENV = "CZ_MTG_STRIPE_SECRET_KEY"
STRIPE_WEBHOOK_SECRET_ENV = "CZ_MTG_STRIPE_WEBHOOK_SECRET"
DEV_FAKE_ENV = "CZ_MTG_BILLING_DEV_FAKE"
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,255}$")


# --- entitlement -------------------------------------------------------


def _aware(value: datetime) -> datetime:
    # SQLite drops the offset on round-trip; stored values are UTC.
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _aware(value).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def entitled_plan_for(
    status: str | None,
    plan_id: str | None,
    period_end: datetime | None,
    now: datetime,
) -> Plan | None:
    """The paid plan these subscription facts grant at ``now``, else None."""
    if status not in ENTITLED_STATUSES:
        return None
    plan = plan_by_id(plan_id)
    if plan is None or plan.lookup_key is None:
        return None
    if period_end is not None and now >= _aware(period_end) + PERIOD_GRACE:
        return None
    return plan


def entitled_plan(sub: Subscription | None, now: datetime) -> Plan | None:
    """Single place deciding whether a user currently has a paid plan."""
    if sub is None:
        return None
    return entitled_plan_for(sub.status, sub.plan, sub.current_period_end, now)


# --- provider selection ----------------------------------------------------


def provider_from_env(clock: Callable[[], datetime]) -> BillingProvider | None:
    secret = os.environ.get(STRIPE_SECRET_ENV, "").strip()
    webhook = os.environ.get(STRIPE_WEBHOOK_SECRET_ENV, "").strip()
    dev = os.environ.get(DEV_FAKE_ENV, "").strip().lower() in {"1", "true", "yes"}
    if secret and webhook:
        if dev:
            log.warning("%s ignored: Stripe is configured", DEV_FAKE_ENV)
        return StripeBillingProvider(secret, webhook, clock=lambda: clock().timestamp())
    if secret or webhook:
        log.warning(
            "only one of %s / %s is set; billing is disabled",
            STRIPE_SECRET_ENV,
            STRIPE_WEBHOOK_SECRET_ENV,
        )
        return None
    if dev:
        # Read the env var directly: public_base_url() falls back to a loopback
        # default, which would let an unconfigured production deploy through.
        explicit = os.environ.get("CZ_MTG_PUBLIC_BASE_URL", "").strip()
        host = urlsplit(explicit).hostname if explicit else None
        if host not in LOOPBACK_HOSTS:
            raise RuntimeError(
                f"{DEV_FAKE_ENV} is only allowed when CZ_MTG_PUBLIC_BASE_URL is explicitly "
                "set to a loopback host (localhost, 127.0.0.1, ::1)"
            )
        log.warning("DEV FAKE BILLING ENABLED: paid plans are free; never use in production")
        return DevBillingProvider(clock)
    return None


# --- sync ---------------------------------------------------------------


async def _row_for_user(db, user_id: str) -> Subscription | None:
    return (
        await db.execute(select(Subscription).where(Subscription.user_id == user_id))
    ).scalar_one_or_none()


async def _row_for_customer(db, customer_id: str) -> Subscription | None:
    return (
        await db.execute(
            select(Subscription).where(Subscription.stripe_customer_id == customer_id)
        )
    ).scalar_one_or_none()


async def sync_subscription(
    db,
    state: SubscriptionState,
    *,
    provider: BillingProvider,
    now: datetime,
    fallback_user_id: str | None = None,
    fallback_customer_id: str | None = None,
    _retry: bool = True,
) -> None:
    """Write ``state`` to the owner's row. Flushes; the caller commits."""
    user_id = state.user_id or fallback_user_id
    if user_id is None:
        customer_id = state.customer_id or fallback_customer_id
        by_customer = await _row_for_customer(db, customer_id) if customer_id else None
        user_id = by_customer.user_id if by_customer else None
    user = await db.get(User, user_id) if user_id else None
    if user is None:
        ours = state.user_id is not None and state.plan_id is not None
        if ours and state.status not in TERMINAL_STATUSES:
            # Provably ours (our metadata.user_id + one of our plans) whose user
            # is gone, e.g. checkout finished after the account was deleted.
            # Anything else may be a foreign subscription on a shared Stripe
            # account and must never be cancelled here.
            await provider.cancel_subscription(state.id)
        log.warning(
            "subscription event for unknown user ignored (status=%s, ours=%s)",
            state.status,
            ours,
        )
        return

    row = await _row_for_user(db, user.id)
    if row is None:
        row = Subscription(user_id=user.id, status="none")
        db.add(row)
    elif row.stripe_subscription_id and row.stripe_subscription_id != state.id:
        old = entitled_plan_for(row.status, row.plan, row.current_period_end, now)
        new = entitled_plan_for(state.status, state.plan_id, state.current_period_end, now)
        if old is not None and new is None:
            return  # late event of an old subscription must not clobber the live one
        if old is not None and new is not None:
            log.warning(
                "user holds two entitled subscriptions (%s, %s); refund manually",
                row.stripe_subscription_id,
                state.id,
            )

    row.stripe_subscription_id = state.id
    row.stripe_customer_id = state.customer_id or fallback_customer_id or row.stripe_customer_id
    row.plan = state.plan_id
    row.status = state.status
    row.current_period_end = state.current_period_end
    row.cancel_at_period_end = state.cancel_at_period_end
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        if not _retry:
            raise
        await sync_subscription(
            db,
            state,
            provider=provider,
            now=now,
            fallback_user_id=fallback_user_id,
            fallback_customer_id=fallback_customer_id,
            _retry=False,
        )


@dataclass(frozen=True)
class _Action:
    kind: Literal["sync", "customer_deleted", "subscription_gone"]
    state: SubscriptionState | None = None
    fallback_user_id: str | None = None
    customer_id: str | None = None
    subscription_id: str | None = None


def _id_of(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get("id"), str):
        return value["id"]
    return None


def _invoice_subscription_id(obj: dict[str, Any]) -> str | None:
    direct = _id_of(obj.get("subscription"))
    if direct:
        return direct
    parent = obj.get("parent")
    details = parent.get("subscription_details") if isinstance(parent, dict) else None
    return _id_of(details.get("subscription")) if isinstance(details, dict) else None


async def resolve_event(provider: BillingProvider, event: WebhookEvent) -> _Action | None:
    """Turn an event into a DB action. Talks to the provider, never to the DB."""
    obj = event.object
    kind = event.type
    sub_id: str | None = None
    fallback_user: str | None = None
    if kind == "checkout.session.completed":
        sub_id = _id_of(obj.get("subscription"))
        ref = obj.get("client_reference_id")
        fallback_user = ref if isinstance(ref, str) and ref else None
    elif kind in {
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
    }:
        sub_id = _id_of(obj)
    elif kind in {"invoice.paid", "invoice.payment_failed"}:
        sub_id = _invoice_subscription_id(obj)
    elif kind == "customer.deleted":
        customer_id = _id_of(obj)
        return _Action("customer_deleted", customer_id=customer_id) if customer_id else None
    if sub_id is None:
        return None
    try:
        state = await provider.fetch_subscription(sub_id)
    except BillingProviderError as exc:
        if exc.not_found and kind == "customer.subscription.deleted":
            return _Action("subscription_gone", subscription_id=sub_id)
        raise
    return _Action(
        "sync",
        state=state,
        fallback_user_id=fallback_user,
        customer_id=_id_of(obj.get("customer")) if kind == "checkout.session.completed" else None,
    )


async def apply_action(
    db, action: _Action, *, provider: BillingProvider, now: datetime
) -> None:
    if action.kind == "sync":
        assert action.state is not None
        await sync_subscription(
            db,
            action.state,
            provider=provider,
            now=now,
            fallback_user_id=action.fallback_user_id,
            fallback_customer_id=action.customer_id,
        )
    elif action.kind == "customer_deleted":
        row = await _row_for_customer(db, action.customer_id or "")
        if row is not None:
            row.stripe_customer_id = None
    else:
        row = (
            await db.execute(
                select(Subscription).where(
                    Subscription.stripe_subscription_id == action.subscription_id
                )
            )
        ).scalar_one_or_none()
        if row is not None:
            row.status = "canceled"
            row.cancel_at_period_end = False


async def cancel_before_account_deletion(
    db, user_id: str, provider: BillingProvider | None
) -> None:
    """Cancel the user's live subscription immediately (no refund) before the
    account goes. Raises BillingProviderError when that is not possible, in
    which case the account must not be deleted."""
    row = await _row_for_user(db, user_id)
    if row is None or not row.stripe_subscription_id or row.status in TERMINAL_STATUSES:
        return
    if provider is None:
        raise BillingProviderError("billing not configured")
    await provider.cancel_subscription(row.stripe_subscription_id)


# --- routes -------------------------------------------------------------


class CheckoutRequest(BaseModel):
    plan: Literal["premium"]


class ConfirmRequest(BaseModel):
    session_id: str


def _json(status: int, content: dict[str, Any], *, no_store: bool = False) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content=content,
        headers={"Cache-Control": "no-store"} if no_store else None,
    )


_UNAUTHENTICATED = {"detail": "authentication required"}
_PROVIDER_ERROR = {"detail": "billing provider error"}


def subscription_body(
    row: Subscription | None, *, enabled: bool, now: datetime
) -> dict[str, Any]:
    paid = entitled_plan(row, now)
    return {
        "plan": paid.id if paid else "free",
        "status": row.status if row else "none",
        "current_period_end": _iso(row.current_period_end) if row else None,
        "cancel_at_period_end": bool(row.cancel_at_period_end) if row else False,
        "manageable": bool(enabled and row is not None and row.stripe_customer_id),
    }


def register_billing_routes(
    app: FastAPI,
    *,
    provider: BillingProvider | None,
    quota_settings: QuotaSettings,
    clock: Callable[[], datetime],
) -> None:
    router = APIRouter(tags=["billing"])
    enabled = provider is not None

    def unconfigured() -> JSONResponse:
        return _json(503, {"detail": "billing not configured"})

    async def load_user(request: Request, db) -> User | None:
        session = getattr(request.state, "session", None)
        if session is None or session.user_id is None:
            return None
        return await db.get(User, session.user_id)

    async def store_customer(request: Request, user_id: str, customer_id: str) -> None:
        for attempt in (1, 2):
            async with request.app.state.session_factory() as db:
                row = await _row_for_user(db, user_id)
                if row is None:
                    row = Subscription(user_id=user_id, status="none")
                    db.add(row)
                if row.stripe_customer_id == customer_id:
                    return
                if row.stripe_customer_id is None:
                    row.stripe_customer_id = customer_id
                try:
                    await db.commit()
                    return
                except IntegrityError:
                    await db.rollback()
                    if attempt == 2:
                        raise

    async def current_body(request: Request, user_id: str) -> dict[str, Any]:
        async with request.app.state.session_factory() as db:
            row = await _row_for_user(db, user_id)
            return subscription_body(row, enabled=enabled, now=clock())

    @router.get("/v1/billing/plans")
    async def plans() -> JSONResponse:
        tiers = []
        for plan in PLANS:
            effective = quota_settings.effective(plan)
            paid = plan.lookup_key is not None
            tiers.append(
                {
                    "id": plan.id,
                    "name": plan.name,
                    "daily_searches": effective.daily_searches,
                    # Deprecated: bulk searches share ``daily_searches``; kept for old clients.
                    "daily_decklists": (
                        effective.daily_searches if effective.bulk_max_cards > 0 else 0
                    ),
                    "bulk_max_cards": effective.bulk_max_cards,
                    "shops": None if effective.shops is None else list(effective.shops),
                    "cart": effective.cart,
                    "ads": effective.ads,
                    "price_cents": plan.price_cents,
                    "currency": plan.currency,
                    "interval": "month" if paid else None,
                    "purchasable": paid and enabled,
                }
            )
        return JSONResponse(content={"billing_enabled": enabled, "tiers": tiers})

    @router.get("/v1/billing/subscription")
    async def get_subscription(request: Request) -> JSONResponse:
        async with request.app.state.session_factory() as db:
            user = await load_user(request, db)
            if user is None:
                return _json(401, _UNAUTHENTICATED, no_store=True)
            row = await _row_for_user(db, user.id)
            return _json(
                200, subscription_body(row, enabled=enabled, now=clock()), no_store=True
            )

    @router.post("/v1/billing/checkout")
    async def checkout(
        payload: CheckoutRequest, request: Request, lang: str | None = None
    ) -> JSONResponse:
        if provider is None:
            return unconfigured()
        plan = next(p for p in PAID_PLANS if p.id == payload.plan)
        async with request.app.state.session_factory() as db:
            user = await load_user(request, db)
            if user is None:
                return _json(401, _UNAUTHENTICATED)
            if not user.email_verified:
                return _json(403, {"detail": "email not verified", "code": "email_unverified"})
            row = await _row_for_user(db, user.id)
            if entitled_plan(row, clock()) is not None:
                return _json(
                    409, {"detail": "subscription already active", "code": "already_subscribed"}
                )
            user_id, email = user.id, user.email
            customer_id = row.stripe_customer_id if row else None
        base = public_base_url() + site_prefix(parse_lang(lang))
        try:
            link = await provider.create_checkout(
                user_id=user_id,
                email=email,
                customer_id=customer_id,
                plan=plan,
                success_url=f"{base}/account.html?billing=success&session_id={{CHECKOUT_SESSION_ID}}",
                cancel_url=f"{base}/pricing.html?billing=cancelled",
            )
        except BillingProviderError:
            return _json(502, _PROVIDER_ERROR)
        if link.customer_id != customer_id:
            await store_customer(request, user_id, link.customer_id)
        return _json(200, {"url": link.url})

    @router.post("/v1/billing/checkout/confirm")
    async def checkout_confirm(payload: ConfirmRequest, request: Request) -> JSONResponse:
        if provider is None:
            return unconfigured()
        async with request.app.state.session_factory() as db:
            user = await load_user(request, db)
            if user is None:
                return _json(401, _UNAUTHENTICATED, no_store=True)
            user_id = user.id
        invalid = _json(400, {"detail": "invalid checkout session"}, no_store=True)
        if not _SESSION_ID_RE.match(payload.session_id):
            return invalid
        try:
            checkout_state = await provider.fetch_checkout(payload.session_id)
            if checkout_state.user_id != user_id:
                return invalid
            state = None
            if checkout_state.paid and checkout_state.subscription_id:
                state = await provider.fetch_subscription(checkout_state.subscription_id)
        except BillingProviderError as exc:
            return invalid if exc.not_found else _json(502, _PROVIDER_ERROR, no_store=True)
        if state is not None:
            if state.user_id not in (None, user_id):
                return invalid
            async with request.app.state.session_factory() as db:
                await sync_subscription(
                    db,
                    state,
                    provider=provider,
                    now=clock(),
                    fallback_user_id=user_id,
                    fallback_customer_id=checkout_state.customer_id,
                )
                await db.commit()
        return _json(200, await current_body(request, user_id), no_store=True)

    @router.post("/v1/billing/portal")
    async def portal(request: Request, lang: str | None = None) -> JSONResponse:
        if provider is None:
            return unconfigured()
        async with request.app.state.session_factory() as db:
            user = await load_user(request, db)
            if user is None:
                return _json(401, _UNAUTHENTICATED)
            row = await _row_for_user(db, user.id)
            customer_id = row.stripe_customer_id if row else None
        if not customer_id:
            return _json(409, {"detail": "no billing account", "code": "no_customer"})
        try:
            url = await provider.create_portal(
                customer_id=customer_id,
                return_url=f"{public_base_url()}{site_prefix(parse_lang(lang))}/account.html",
            )
        except BillingProviderError:
            return _json(502, _PROVIDER_ERROR)
        return _json(200, {"url": url})

    @router.post("/v1/billing/webhook")
    async def webhook(request: Request) -> JSONResponse:
        if provider is None:
            return unconfigured()
        body = await request.body()  # raw bytes: the signature covers them exactly
        try:
            event = provider.parse_webhook(body, request.headers.get("stripe-signature", ""))
        except BillingSignatureError:
            return _json(400, {"detail": "invalid signature"})
        factory = request.app.state.session_factory
        try:
            async with factory() as db:
                if await db.get(BillingEvent, event.id) is not None:
                    return _json(200, {"received": True, "duplicate": True})
            action = await resolve_event(provider, event)
            if action is None:
                return _json(200, {"received": True, "ignored": True})
            async with factory() as db:
                await apply_action(db, action, provider=provider, now=clock())
                db.add(BillingEvent(id=event.id, type=event.type[:80]))
                try:
                    await db.commit()
                except IntegrityError:
                    await db.rollback()  # a parallel delivery of the same event won
                    return _json(200, {"received": True, "duplicate": True})
        except (BillingProviderError, SQLAlchemyError) as exc:
            log.warning("webhook %s failed (%s); Stripe will retry", event.type, type(exc).__name__)
            return _json(500, {"detail": "webhook processing failed"})
        return _json(200, {"received": True})

    if isinstance(provider, DevBillingProvider):

        @router.post("/v1/billing/dev/cancel")
        async def dev_cancel(request: Request) -> JSONResponse:
            async with request.app.state.session_factory() as db:
                user = await load_user(request, db)
                if user is None:
                    return _json(401, _UNAUTHENTICATED, no_store=True)
                row = await _row_for_user(db, user.id)
                sub_id = row.stripe_subscription_id if row else None
                user_id = user.id
            if sub_id:
                try:
                    await provider.cancel_subscription(sub_id)
                    state = await provider.fetch_subscription(sub_id)
                except BillingProviderError:
                    return _json(502, _PROVIDER_ERROR, no_store=True)
                async with request.app.state.session_factory() as db:
                    await sync_subscription(
                        db, state, provider=provider, now=clock(), fallback_user_id=user_id
                    )
                    await db.commit()
            return _json(200, await current_body(request, user_id), no_store=True)

    app.include_router(router)
