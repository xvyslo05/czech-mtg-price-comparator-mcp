"""Billing provider contract and the local development fake.

The routes in ``billing.py`` only know this protocol, so tests inject fakes
and ``stripe_client.StripeBillingProvider`` is one implementation."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from .plans import Plan


class BillingProviderError(Exception):
    """Transport or provider failure. The message is generic on purpose:
    upstream detail never reaches responses or logs."""

    def __init__(
        self,
        message: str = "billing provider error",
        *,
        not_found: bool = False,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.not_found = not_found
        self.status_code = status_code


class BillingSignatureError(Exception):
    """Webhook payload failed signature or format verification."""


@dataclass(frozen=True)
class CheckoutLink:
    url: str
    customer_id: str


@dataclass(frozen=True)
class SubscriptionState:
    id: str
    customer_id: str | None
    status: str
    plan_id: str | None
    current_period_end: datetime | None
    cancel_at_period_end: bool
    user_id: str | None


@dataclass(frozen=True)
class CheckoutState:
    user_id: str | None
    customer_id: str | None
    subscription_id: str | None
    paid: bool


@dataclass(frozen=True)
class WebhookEvent:
    id: str
    type: str
    object: dict[str, Any]


class BillingProvider(Protocol):
    name: str

    async def create_checkout(
        self,
        *,
        user_id: str,
        email: str,
        customer_id: str | None,
        plan: Plan,
        success_url: str,
        cancel_url: str,
    ) -> CheckoutLink: ...

    async def create_portal(self, *, customer_id: str, return_url: str) -> str: ...

    async def fetch_subscription(self, subscription_id: str) -> SubscriptionState: ...

    async def fetch_checkout(self, session_id: str) -> CheckoutState: ...

    async def cancel_subscription(self, subscription_id: str) -> None: ...

    def parse_webhook(self, payload: bytes, signature_header: str) -> WebhookEvent: ...


class DevBillingProvider:
    """In-memory fake for local development. The refusal outside a loopback
    ``CZ_MTG_PUBLIC_BASE_URL`` lives in ``billing.provider_from_env``; a provider
    injected into ``create_app`` is not checked."""

    name = "dev"

    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._checkouts: dict[str, CheckoutState] = {}
        self._subscriptions: dict[str, SubscriptionState] = {}

    async def create_checkout(
        self,
        *,
        user_id: str,
        email: str,
        customer_id: str | None,
        plan: Plan,
        success_url: str,
        cancel_url: str,
    ) -> CheckoutLink:
        customer = customer_id or f"dev_cus_{uuid.uuid4().hex}"
        session_id = f"dev_cs_{uuid.uuid4().hex}"
        sub_id = f"dev_sub_{uuid.uuid4().hex}"
        self._checkouts[session_id] = CheckoutState(
            user_id=user_id, customer_id=customer, subscription_id=sub_id, paid=True
        )
        self._subscriptions[sub_id] = SubscriptionState(
            id=sub_id,
            customer_id=customer,
            status="active",
            plan_id=plan.id,
            current_period_end=self._clock() + timedelta(days=30),
            cancel_at_period_end=False,
            user_id=user_id,
        )
        return CheckoutLink(
            url=success_url.replace("{CHECKOUT_SESSION_ID}", session_id), customer_id=customer
        )

    async def create_portal(self, *, customer_id: str, return_url: str) -> str:
        sep = "&" if "?" in return_url else "?"
        return f"{return_url}{sep}billing=dev-portal"

    async def fetch_subscription(self, subscription_id: str) -> SubscriptionState:
        try:
            return self._subscriptions[subscription_id]
        except KeyError:
            raise BillingProviderError(not_found=True) from None

    async def fetch_checkout(self, session_id: str) -> CheckoutState:
        try:
            return self._checkouts[session_id]
        except KeyError:
            raise BillingProviderError(not_found=True) from None

    async def cancel_subscription(self, subscription_id: str) -> None:
        state = self._subscriptions.get(subscription_id)
        if state is not None:
            self._subscriptions[subscription_id] = replace(
                state, status="canceled", cancel_at_period_end=False
            )

    def parse_webhook(self, payload: bytes, signature_header: str) -> WebhookEvent:
        raise BillingSignatureError("webhooks are not available with the dev provider")
