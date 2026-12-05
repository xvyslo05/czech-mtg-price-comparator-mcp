"""Stripe REST client over plain httpx (no SDK).

Only the endpoints Card Tutor needs. Errors collapse to
``BillingProviderError`` without upstream detail; secrets and payloads are
never logged."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from .billing_provider import (
    BillingProviderError,
    BillingSignatureError,
    CheckoutLink,
    CheckoutState,
    SubscriptionState,
    WebhookEvent,
)
from .plans import Plan, plan_by_lookup_key

log = logging.getLogger(__name__)

STRIPE_API_BASE = "https://api.stripe.com/v1"
STRIPE_API_VERSION = "2025-03-31.basil"
REQUEST_TIMEOUT_S = 20.0
WEBHOOK_TOLERANCE_S = 300
_TERMINAL_SUBSCRIPTION_STATUSES = frozenset({"canceled", "incomplete_expired"})

Form = list[tuple[str, str]]


def _ts(value: Any) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return datetime.fromtimestamp(value, tz=timezone.utc)


def _id_of(value: Any) -> str | None:
    """Stripe fields are either an id string or an expanded object."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get("id"), str):
        return value["id"]
    return None


def _flag(value: bool) -> str:
    return "true" if value else "false"


class StripeBillingProvider:
    name = "stripe"

    def __init__(
        self,
        secret_key: str,
        webhook_secret: str,
        *,
        clock: Callable[[], float] = time.time,
        base_url: str = STRIPE_API_BASE,
    ) -> None:
        self._secret_key = secret_key
        self._webhook_secret = webhook_secret
        self._clock = clock
        self._base_url = base_url
        self._price_ids: dict[str, str] = {}

    # --- transport ---------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        data: Form | None = None,
        params: Form | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self._secret_key}",
            "Stripe-Version": STRIPE_API_VERSION,
        }
        content: str | None = None
        if data is not None:
            # httpx ``data=`` takes a mapping; repeated/bracket keys need a pair list.
            content = urlencode(data)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if method == "POST":
            headers["Idempotency-Key"] = idempotency_key or str(uuid.uuid4())
        try:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S) as client:
                response = await client.request(
                    method, f"{self._base_url}{path}", headers=headers, content=content, params=params
                )
        except httpx.HTTPError as exc:
            log.warning("stripe request failed: %s", type(exc).__name__)
            raise BillingProviderError() from None
        body: Any = None
        try:
            body = response.json()
        except ValueError:
            pass
        if response.status_code >= 400:
            error = body.get("error") if isinstance(body, dict) else None
            code = error.get("code") if isinstance(error, dict) else None
            log.warning("stripe returned %s (%s)", response.status_code, code)
            raise BillingProviderError(
                not_found=response.status_code == 404 or code == "resource_missing",
                status_code=response.status_code,
            )
        if not isinstance(body, dict):
            raise BillingProviderError()
        return body

    async def _price_id(self, plan: Plan) -> str:
        if plan.lookup_key is None:
            raise BillingProviderError()
        cached = self._price_ids.get(plan.lookup_key)
        if cached:
            return cached
        body = await self._request(
            "GET", "/prices", params=[("lookup_keys[]", plan.lookup_key), ("active", "true")]
        )
        rows = body.get("data")
        price_id = _id_of(rows[0]) if isinstance(rows, list) and rows else None
        if price_id is None:
            log.warning("stripe price missing for a plan lookup key")
            raise BillingProviderError()
        self._price_ids[plan.lookup_key] = price_id  # hits only
        return price_id

    # --- BillingProvider ---------------------------------------------------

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
        if customer_id is None:
            customer = await self._request(
                "POST",
                "/customers",
                data=[("email", email), ("metadata[user_id]", user_id)],
                idempotency_key=f"customer-{user_id}",
            )
            customer_id = _id_of(customer)
            if customer_id is None:
                raise BillingProviderError()
        price_id = await self._price_id(plan)
        session = await self._request(
            "POST",
            "/checkout/sessions",
            data=[
                ("mode", "subscription"),
                ("customer", customer_id),
                ("client_reference_id", user_id),
                ("metadata[user_id]", user_id),
                ("subscription_data[metadata][user_id]", user_id),
                ("line_items[0][price]", price_id),
                ("line_items[0][quantity]", "1"),
                ("success_url", success_url),
                ("cancel_url", cancel_url),
            ],
        )
        url = session.get("url")
        if not isinstance(url, str) or not url:
            raise BillingProviderError()
        return CheckoutLink(url=url, customer_id=customer_id)

    async def create_portal(self, *, customer_id: str, return_url: str) -> str:
        session = await self._request(
            "POST",
            "/billing_portal/sessions",
            data=[("customer", customer_id), ("return_url", return_url)],
        )
        url = session.get("url")
        if not isinstance(url, str) or not url:
            raise BillingProviderError()
        return url

    async def fetch_subscription(self, subscription_id: str) -> SubscriptionState:
        body = await self._request("GET", f"/subscriptions/{quote(subscription_id, safe='')}")
        sub_id = _id_of(body)
        status = body.get("status")
        if sub_id is None or not isinstance(status, str):
            raise BillingProviderError()
        items = body.get("items")
        rows = items.get("data") if isinstance(items, dict) else None
        item = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
        price = item.get("price") if isinstance(item.get("price"), dict) else {}
        plan = plan_by_lookup_key(price.get("lookup_key"))
        # basil moved current_period_end from the subscription to its items.
        period_end = _ts(body.get("current_period_end")) or _ts(item.get("current_period_end"))
        metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
        user_id = metadata.get("user_id")
        return SubscriptionState(
            id=sub_id,
            customer_id=_id_of(body.get("customer")),
            status=status,
            plan_id=plan.id if plan else None,
            current_period_end=period_end,
            cancel_at_period_end=bool(body.get("cancel_at_period_end"))
            or body.get("cancel_at") is not None,
            user_id=user_id if isinstance(user_id, str) and user_id else None,
        )

    async def fetch_checkout(self, session_id: str) -> CheckoutState:
        body = await self._request("GET", f"/checkout/sessions/{quote(session_id, safe='')}")
        metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
        user_id = body.get("client_reference_id") or metadata.get("user_id")
        return CheckoutState(
            user_id=user_id if isinstance(user_id, str) and user_id else None,
            customer_id=_id_of(body.get("customer")),
            subscription_id=_id_of(body.get("subscription")),
            paid=body.get("status") == "complete"
            and body.get("payment_status") in {"paid", "no_payment_required"},
        )

    async def cancel_subscription(self, subscription_id: str) -> None:
        try:
            await self._request("DELETE", f"/subscriptions/{quote(subscription_id, safe='')}")
        except BillingProviderError as exc:
            if exc.not_found:  # missing/already canceled counts as done
                return
            if exc.status_code is None or not 400 <= exc.status_code < 500:
                raise
            # Other 4xx: our stored status may be stale. Done when Stripe says
            # the subscription is already over (or gone); otherwise re-raise.
            try:
                state = await self.fetch_subscription(subscription_id)
            except BillingProviderError as fetch_exc:
                if fetch_exc.not_found:
                    return
                raise exc from None
            if state.status not in _TERMINAL_SUBSCRIPTION_STATUSES:
                raise exc from None

    def parse_webhook(self, payload: bytes, signature_header: str) -> WebhookEvent:
        timestamp: int | None = None
        signatures: list[str] = []
        for part in (signature_header or "").split(","):
            key, sep, value = part.strip().partition("=")
            if not sep:
                raise BillingSignatureError("malformed signature header")
            if key == "t":
                try:
                    timestamp = int(value)
                except ValueError:
                    raise BillingSignatureError("malformed signature header") from None
            elif key == "v1":
                signatures.append(value)
        if timestamp is None or not signatures:
            raise BillingSignatureError("malformed signature header")
        expected = hmac.new(
            self._webhook_secret.encode(),
            f"{timestamp}.".encode() + payload,
            hashlib.sha256,
        ).hexdigest()
        # Compare as bytes: compare_digest raises TypeError on non-ASCII str.
        if not any(
            hmac.compare_digest(expected.encode(), candidate.encode()) for candidate in signatures
        ):
            raise BillingSignatureError("signature mismatch")
        if abs(self._clock() - timestamp) > WEBHOOK_TOLERANCE_S:
            raise BillingSignatureError("timestamp outside tolerance")
        try:
            event = json.loads(payload)
        except ValueError:
            raise BillingSignatureError("body is not JSON") from None
        if not isinstance(event, dict):
            raise BillingSignatureError("unexpected event shape")
        data = event.get("data")
        obj = data.get("object") if isinstance(data, dict) else None
        if (
            not isinstance(event.get("id"), str)
            or not isinstance(event.get("type"), str)
            or not isinstance(obj, dict)
        ):
            raise BillingSignatureError("unexpected event shape")
        return WebhookEvent(id=event["id"], type=event["type"], object=obj)
