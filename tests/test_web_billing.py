"""Billing routes, webhook processing, entitlement and account deletion,
against a fake provider (plus real HMAC + respx for the Stripe wiring)."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import timedelta

import pytest
import respx

from cz_mtg_compare.db.models import BillingEvent, SearchUsage, Subscription, User
from cz_mtg_compare.web.app import create_app
from cz_mtg_compare.web.billing import entitled_plan_for, provider_from_env
from cz_mtg_compare.web.billing_provider import (
    BillingProviderError,
    BillingSignatureError,
    CheckoutLink,
    CheckoutState,
    DevBillingProvider,
    SubscriptionState,
    WebhookEvent,
)
from cz_mtg_compare.web.rate_limit import RateLimitMiddleware, RateLimitSettings
from cz_mtg_compare.web.stripe_client import StripeBillingProvider

from ._web_env import PASSWORD, Env, utc

SUBS = Subscription.__table__
EVENTS = BillingEvent.__table__
USAGE = SearchUsage.__table__
USERS = User.__table__


class FakeProvider:
    name = "stripe"

    def __init__(self, env: Env | None = None) -> None:
        self.env = env
        self.subs: dict[str, SubscriptionState] = {}
        self.checkouts: dict[str, CheckoutState] = {}
        self.fail: set[str] = set()
        self.cancelled: list[str] = []
        self.checkout_calls: list[dict] = []
        self.portal_calls: list[dict] = []
        self.fetches = 0

    def _maybe_fail(self, method: str) -> None:
        if method in self.fail:
            raise BillingProviderError()

    async def create_checkout(self, **kw) -> CheckoutLink:
        self._maybe_fail("create_checkout")
        self.checkout_calls.append(kw)
        return CheckoutLink(f"https://stripe.test/pay/{kw['plan'].id}", kw["customer_id"] or "cus_new")

    async def create_portal(self, *, customer_id, return_url) -> str:
        self._maybe_fail("create_portal")
        self.portal_calls.append({"customer_id": customer_id, "return_url": return_url})
        return "https://stripe.test/portal"

    async def fetch_subscription(self, subscription_id) -> SubscriptionState:
        self.fetches += 1
        self._maybe_fail("fetch_subscription")
        try:
            return self.subs[subscription_id]
        except KeyError:
            raise BillingProviderError(not_found=True) from None

    async def fetch_checkout(self, session_id) -> CheckoutState:
        self._maybe_fail("fetch_checkout")
        try:
            return self.checkouts[session_id]
        except KeyError:
            raise BillingProviderError(not_found=True) from None

    async def cancel_subscription(self, subscription_id) -> None:
        self._maybe_fail("cancel_subscription")
        self.cancelled.append(subscription_id)

    def parse_webhook(self, payload, signature_header) -> WebhookEvent:
        if signature_header != "valid":
            raise BillingSignatureError()
        data = json.loads(payload)
        return WebhookEvent(data["id"], data["type"], data["object"])


def sub_state(env: Env, user_id: str | None, *, id="sub_1", status="active", plan="premium",
              days=20, customer="cus_1", cancel=False) -> SubscriptionState:
    return SubscriptionState(id=id, customer_id=customer, status=status, plan_id=plan,
                             current_period_end=env.clock.now + timedelta(days=days),
                             cancel_at_period_end=cancel, user_id=user_id)


async def hook(client, event_id, type_, obj, *, sig="valid"):
    body = json.dumps({"id": event_id, "type": type_, "object": obj})
    return await client.post("/v1/billing/webhook", content=body, headers={"Stripe-Signature": sig})


def row_of(env, user_id):
    rows = env.rows(SUBS, user_id=user_id)
    return rows[0] if rows else None


# --- plans / subscription ------------------------------------------------------


async def test_plans_public_and_never_calls_provider(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        data = (await env.client().get("/v1/billing/plans")).json()
        assert data["billing_enabled"] is True
        assert [t["id"] for t in data["tiers"]] == ["anonymous", "free", "premium"]
        premium = data["tiers"][2]
        assert premium == {"id": "premium", "name": "Premium", "daily_searches": 100, "daily_decklists": 100,
                           "bulk_max_cards": 100, "shops": None, "cart": True, "ads": "none",
                           "price_cents": 300, "currency": "USD", "interval": "month", "purchasable": True}
        assert data["tiers"][0]["shops"] == ["cernyrytir"] and data["tiers"][0]["bulk_max_cards"] == 0
        assert data["tiers"][1]["shops"] == ["cernyrytir", "rishada", "mtgspot"]
        assert (data["tiers"][1]["daily_searches"], data["tiers"][1]["daily_decklists"],
                data["tiers"][1]["bulk_max_cards"], data["tiers"][1]["cart"]) == (10, 10, 10, False)
        assert data["tiers"][0]["daily_decklists"] == 0  # deprecated, mirrors unified budget when bulk allowed
        assert data["tiers"][0]["daily_searches"] == 2 and data["tiers"][0]["interval"] is None
        assert data["tiers"][1]["purchasable"] is False and data["tiers"][1]["price_cents"] == 0
        assert (prov.fetches, prov.checkout_calls) == (0, [])
    async with Env(tmp_path / "x", billing_provider=None) as env:
        data = (await env.client().get("/v1/billing/plans")).json()
        assert data["billing_enabled"] is False and not any(t["purchasable"] for t in data["tiers"])


async def test_disabled_billing_answers_503_except_plans_and_subscription(tmp_path):
    async with Env(tmp_path) as env:
        c, _ = await env.user()
        assert (await c.get("/v1/billing/plans")).status_code == 200
        sub = await c.get("/v1/billing/subscription")
        assert sub.status_code == 200 and sub.json()["manageable"] is False
        for path, body in (("checkout", {"plan": "premium"}), ("checkout/confirm", {"session_id": "cs_1"}),
                           ("portal", None)):
            r = await c.post(f"/v1/billing/{path}", json=body)
            assert (r.status_code, r.json()) == (503, {"detail": "billing not configured"})
        assert (await c.post("/v1/billing/webhook", content=b"{}")).status_code == 503
        assert (await c.get("/v1/config")).json()["billing"] == {"enabled": False, "provider": None}


async def test_subscription_requires_login_and_defaults_free(tmp_path):
    async with Env(tmp_path, billing_provider=FakeProvider()) as env:
        assert (await env.client().get("/v1/billing/subscription")).status_code == 401
        c, _uid = await env.user()
        r = await c.get("/v1/billing/subscription")
        assert r.headers["cache-control"] == "no-store"
        assert r.json() == {"plan": "free", "status": "none", "current_period_end": None,
                            "cancel_at_period_end": False, "manageable": False}
        assert (await c.get("/v1/config")).json()["billing"] == {"enabled": True, "provider": "stripe"}


# --- checkout / portal ---------------------------------------------------------------


async def test_checkout_happy_path_stores_customer(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        c, uid = await env.user()
        r = await c.post("/v1/billing/checkout", json={"plan": "premium"})
        assert (r.status_code, r.json()) == (200, {"url": "https://stripe.test/pay/premium"})
        call = prov.checkout_calls[0]
        assert call["user_id"] == uid and call["email"] == "user@example.com" and call["customer_id"] is None
        assert call["plan"].id == "premium"
        assert call["success_url"] == "http://localhost:8080/account.html?billing=success&session_id={CHECKOUT_SESSION_ID}"
        assert call["cancel_url"] == "http://localhost:8080/pricing.html?billing=cancelled"
        row = row_of(env, uid)
        assert (row.stripe_customer_id, row.status) == ("cus_new", "none")
        await c.post("/v1/billing/checkout", json={"plan": "premium"})
        assert prov.checkout_calls[1]["customer_id"] == "cus_new"  # reused
        assert (await c.get("/v1/billing/subscription")).json()["manageable"] is True


async def test_checkout_error_cases(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        assert (await env.client().post("/v1/billing/checkout", json={"plan": "premium"})).status_code == 401
        unverified, _ = await env.user("u@example.com", verified=False, ip="198.51.100.2")
        r = await unverified.post("/v1/billing/checkout", json={"plan": "premium"})
        assert (r.status_code, r.json()) == (403, {"detail": "email not verified", "code": "email_unverified"})
        c, uid = await env.user("v@example.com", ip="198.51.100.3")
        for bad in ({"plan": "free"}, {"plan": "gold"}, {}):
            assert (await c.post("/v1/billing/checkout", json=bad)).status_code == 422
        prov.fail.add("create_checkout")
        r = await c.post("/v1/billing/checkout", json={"plan": "premium"})
        assert (r.status_code, r.json()) == (502, {"detail": "billing provider error"})
        prov.fail.clear()
        env.set_subscription(uid, plan="premium", status="active", sub_id="sub_1", customer_id="cus_1")
        r = await c.post("/v1/billing/checkout", json={"plan": "premium"})
        assert (r.status_code, r.json()) == (409, {"detail": "subscription already active", "code": "already_subscribed"})
        # A lapsed subscription may check out again.
        env.set_subscription(uid, plan="premium", status="canceled", sub_id="sub_1", customer_id="cus_1")
        assert (await c.post("/v1/billing/checkout", json={"plan": "premium"})).status_code == 200


async def test_checkout_requires_csrf_when_session_cookie_present(tmp_path):
    async with Env(tmp_path, billing_provider=FakeProvider()) as env:
        c, _ = await env.user()
        del c.headers["X-CSRF-Token"]
        assert (await c.post("/v1/billing/checkout", json={"plan": "premium"})).status_code == 403


async def test_portal(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        assert (await env.client().post("/v1/billing/portal")).status_code == 401
        c, uid = await env.user()
        r = await c.post("/v1/billing/portal")
        assert (r.status_code, r.json()) == (409, {"detail": "no billing account", "code": "no_customer"})
        env.set_subscription(uid, customer_id="cus_1", sub_id="sub_1")
        r = await c.post("/v1/billing/portal")
        assert (r.status_code, r.json()) == (200, {"url": "https://stripe.test/portal"})
        assert prov.portal_calls == [{"customer_id": "cus_1", "return_url": "http://localhost:8080/account.html"}]
        prov.fail.add("create_portal")
        assert (await c.post("/v1/billing/portal")).status_code == 502


# --- confirm -----------------------------------------------------------------------------


async def test_confirm_syncs_immediately_and_changes_quota(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        c, uid = await env.user()
        prov.checkouts["cs_1"] = CheckoutState(uid, "cus_1", "sub_1", True)
        prov.subs["sub_1"] = sub_state(env, uid)
        assert (await c.get("/v1/quota")).json()["limit"] == 10
        r = await c.post("/v1/billing/checkout/confirm", json={"session_id": "cs_1"})
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert r.json() == {"plan": "premium", "status": "active", "current_period_end": "2026-12-21T10:00:00Z",
                            "cancel_at_period_end": False, "manageable": True}
        q = (await c.get("/v1/quota")).json()
        assert (q["plan"], q["limit"], q["decklists"]["limit"]) == ("premium", 100, 100)
        again = await c.post("/v1/billing/checkout/confirm", json={"session_id": "cs_1"})
        assert again.json()["plan"] == "premium"  # idempotent


async def test_confirm_rejections_and_unpaid(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        c, uid = await env.user()
        _other, other_id = await env.user("o@example.com", ip="198.51.100.4")
        prov.checkouts["cs_other"] = CheckoutState(other_id, "cus_o", "sub_o", True)
        prov.subs["sub_o"] = sub_state(env, other_id, id="sub_o", customer="cus_o")
        invalid = {"detail": "invalid checkout session"}
        r = await c.post("/v1/billing/checkout/confirm", json={"session_id": "cs_other"})
        assert (r.status_code, r.json()) == (400, invalid)
        assert row_of(env, uid) is None and row_of(env, other_id) is None
        assert (await c.post("/v1/billing/checkout/confirm", json={"session_id": "cs_unknown"})).json() == invalid
        assert (await c.post("/v1/billing/checkout/confirm", json={"session_id": "../x"})).json() == invalid
        assert (await env.client().post("/v1/billing/checkout/confirm", json={"session_id": "cs"})).status_code == 401
        prov.checkouts["cs_open"] = CheckoutState(uid, "cus_1", None, False)
        r = await c.post("/v1/billing/checkout/confirm", json={"session_id": "cs_open"})
        assert r.status_code == 200 and r.json()["plan"] == "free" and r.json()["status"] == "none"
        prov.fail.add("fetch_checkout")
        assert (await c.post("/v1/billing/checkout/confirm", json={"session_id": "cs_open"})).status_code == 502


# --- webhook -------------------------------------------------------------------------------


async def test_webhook_rejects_bad_signature_without_side_effects(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        c, uid = await env.user()
        prov.subs["sub_1"] = sub_state(env, uid)
        r = await hook(env.client(), "evt_1", "customer.subscription.updated", {"id": "sub_1"}, sig="forged")
        assert (r.status_code, r.json()) == (400, {"detail": "invalid signature"})
        assert row_of(env, uid) is None and env.rows(EVENTS) == [] and prov.fetches == 0
        assert (await c.get("/v1/quota")).json()["plan"] == "free"


async def test_webhook_is_csrf_exempt_and_not_rate_limited(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        c, uid = await env.user()
        del c.headers["X-CSRF-Token"]  # session cookie present, no CSRF header
        prov.subs["sub_1"] = sub_state(env, uid)
        r = await hook(c, "evt_1", "customer.subscription.created", {"id": "sub_1"})
        assert r.status_code == 200
    limiter = RateLimitMiddleware(None, settings=RateLimitSettings(auth_per_minute=1))
    assert limiter._classify("POST", "/v1/billing/webhook") is None
    for path in ("/v1/billing/checkout", "/v1/billing/checkout/confirm", "/v1/billing/portal"):
        assert limiter._classify("POST", path) == ("auth", 1)


async def test_webhook_cancels_only_our_orphan_subscriptions(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        hc = env.client("198.51.100.8")
        # Foreign subscription (no metadata.user_id, no plan of ours): untouched.
        prov.subs["sub_foreign"] = sub_state(env, None, id="sub_foreign", plan=None, customer="cus_x")
        r = await hook(hc, "evt_f", "customer.subscription.created", {"id": "sub_foreign"})
        assert r.status_code == 200
        # Our metadata but a price that is not one of our plans: untouched.
        prov.subs["sub_other"] = sub_state(env, "gone-user", id="sub_other", plan=None, customer="cus_y")
        assert (await hook(hc, "evt_o", "customer.subscription.created", {"id": "sub_other"})).status_code == 200
        # Plan of ours but no metadata.user_id: untouched.
        prov.subs["sub_nometa"] = sub_state(env, None, id="sub_nometa", customer="cus_z")
        assert (await hook(hc, "evt_n", "customer.subscription.created", {"id": "sub_nometa"})).status_code == 200
        assert prov.cancelled == []
        # Ours (metadata.user_id + our plan) whose user row is gone: cancelled.
        prov.subs["sub_orphan"] = sub_state(env, "deleted-user-id", id="sub_orphan", customer="cus_w")
        assert (await hook(hc, "evt_d", "customer.subscription.created", {"id": "sub_orphan"})).status_code == 200
        assert prov.cancelled == ["sub_orphan"]


async def test_webhook_duplicate_event_is_idempotent_and_older_replay_cannot_regress(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        _c, uid = await env.user()
        prov.subs["sub_1"] = sub_state(env, uid)
        hc = env.client("198.51.100.8")
        evt = {"id": "sub_1"}
        assert (await hook(hc, "evt_1", "customer.subscription.updated", evt)).json() == {"received": True}
        assert row_of(env, uid).status == "active"
        prov.subs["sub_1"] = sub_state(env, uid, status="canceled")
        await hook(hc, "evt_2", "customer.subscription.deleted", evt)
        assert row_of(env, uid).status == "canceled"
        fetches = prov.fetches
        # Stripe redelivers the OLD event: ignored, state is not rolled back.
        r = await hook(hc, "evt_1", "customer.subscription.updated", evt)
        assert r.json() == {"received": True, "duplicate": True} and prov.fetches == fetches
        # Even a fresh event id for old news reads current state from the API.
        await hook(hc, "evt_3", "customer.subscription.updated", evt)
        assert row_of(env, uid).status == "canceled"
        assert len(env.rows(EVENTS)) == 3


async def test_paying_user_is_not_denied_by_out_of_order_events(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        c, uid = await env.user()
        prov.subs["sub_1"] = sub_state(env, uid, status="active")
        hc = env.client("198.51.100.8")
        # The "incomplete" event arrives after the "active" state is already current.
        await hook(hc, "evt_b", "invoice.paid", {"subscription": "sub_1"})
        await hook(hc, "evt_a", "customer.subscription.created", {"id": "sub_1"})
        assert (await c.get("/v1/quota")).json()["plan"] == "premium"


async def test_failed_processing_returns_500_and_is_retried(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        _c, uid = await env.user()
        prov.subs["sub_1"] = sub_state(env, uid)
        hc = env.client("198.51.100.8")
        prov.fail.add("fetch_subscription")
        r = await hook(hc, "evt_1", "customer.subscription.updated", {"id": "sub_1"})
        assert r.status_code == 500 and r.json() == {"detail": "webhook processing failed"}
        assert env.rows(EVENTS) == [] and row_of(env, uid) is None  # nothing marked processed
        prov.fail.clear()
        r = await hook(hc, "evt_1", "customer.subscription.updated", {"id": "sub_1"})
        assert r.status_code == 200 and "duplicate" not in r.json()
        assert [e.id for e in env.rows(EVENTS)] == ["evt_1"]
        assert row_of(env, uid).plan == "premium"


async def test_webhook_event_types(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        _c, uid = await env.user()
        prov.subs["sub_1"] = sub_state(env, uid)
        hc = env.client("198.51.100.8")
        # unrelated types and invoices without a subscription are ignored (200, not recorded)
        r = await hook(hc, "evt_x", "charge.refunded", {"id": "ch_1"})
        assert r.json() == {"received": True, "ignored": True}
        r = await hook(hc, "evt_y", "invoice.paid", {"id": "in_1"})
        assert r.json() == {"received": True, "ignored": True}
        assert env.rows(EVENTS) == [] and prov.fetches == 0
        # classic and basil invoice shapes both resolve the subscription
        await hook(hc, "evt_i1", "invoice.payment_failed", {"subscription": "sub_1"})
        assert row_of(env, uid).plan == "premium"
        env.set_subscription(uid, plan="premium", status="canceled", sub_id=None)
        await hook(hc, "evt_i2", "invoice.paid",
                   {"parent": {"subscription_details": {"subscription": "sub_1"}}})
        assert row_of(env, uid).status == "active"
        # checkout.session.completed
        env.set_subscription(uid, plan="premium", status="canceled", sub_id=None)
        await hook(hc, "evt_c", "checkout.session.completed",
                   {"subscription": "sub_1", "client_reference_id": uid, "customer": "cus_1"})
        assert row_of(env, uid).status == "active"
        # customer.deleted clears the customer id only
        await hook(hc, "evt_d", "customer.deleted", {"id": "cus_1"})
        r = row_of(env, uid)
        assert r.stripe_customer_id is None and r.status == "active"
        # subscription.deleted for a subscription Stripe no longer returns
        prov.subs.clear()
        await hook(hc, "evt_g", "customer.subscription.deleted", {"id": "sub_1"})
        assert row_of(env, uid).status == "canceled"


async def test_user_found_by_checkout_reference_then_customer(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        _, uid = await env.user()
        hc = env.client("198.51.100.8")
        # no metadata on the subscription: falls back to client_reference_id
        prov.subs["sub_1"] = sub_state(env, None)
        await hook(hc, "evt_1", "checkout.session.completed",
                   {"subscription": "sub_1", "client_reference_id": uid, "customer": "cus_1"})
        assert row_of(env, uid).stripe_subscription_id == "sub_1"
        # later events without metadata resolve via the stored customer id
        prov.subs["sub_1"] = sub_state(env, None, status="canceled")
        await hook(hc, "evt_2", "customer.subscription.updated", {"id": "sub_1"})
        assert row_of(env, uid).status == "canceled"


async def test_unknown_user_live_subscription_is_cancelled(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        hc = env.client("198.51.100.8")
        prov.subs["sub_ghost"] = sub_state(env, "no-such-user", id="sub_ghost")
        r = await hook(hc, "evt_1", "customer.subscription.created", {"id": "sub_ghost"})
        assert r.status_code == 200
        assert prov.cancelled == ["sub_ghost"] and env.rows(SUBS) == []
        prov.subs["sub_done"] = sub_state(env, "no-such-user", id="sub_done", status="canceled")
        await hook(hc, "evt_2", "customer.subscription.deleted", {"id": "sub_done"})
        assert prov.cancelled == ["sub_ghost"]  # terminal ones are left alone


async def test_late_event_of_old_subscription_does_not_clobber_new_one(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        _, uid = await env.user()
        hc = env.client("198.51.100.8")
        env.set_subscription(uid, plan="premium", sub_id="sub_new", customer_id="cus_1")
        prov.subs["sub_old"] = sub_state(env, uid, id="sub_old", status="canceled", plan="premium")
        await hook(hc, "evt_1", "customer.subscription.deleted", {"id": "sub_old"})
        r = row_of(env, uid)
        assert (r.stripe_subscription_id, r.plan, r.status) == ("sub_new", "premium", "active")


async def test_second_entitled_subscription_overwrites_and_warns(tmp_path, caplog):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        _, uid = await env.user()
        hc = env.client("198.51.100.8")
        env.set_subscription(uid, plan="premium", sub_id="sub_a", customer_id="cus_1")
        prov.subs["sub_b"] = sub_state(env, uid, id="sub_b", plan="premium")
        caplog.set_level(logging.WARNING)
        await hook(hc, "evt_1", "customer.subscription.created", {"id": "sub_b"})
        assert row_of(env, uid).stripe_subscription_id == "sub_b"
        assert any("sub_a" in m and "sub_b" in m for m in caplog.messages)
        # a lapsed old subscription is replaced silently
        env.set_subscription(uid, plan="premium", status="canceled", sub_id="sub_a", customer_id="cus_1")
        await hook(hc, "evt_2", "customer.subscription.updated", {"id": "sub_b"})
        assert row_of(env, uid).stripe_subscription_id == "sub_b"


# --- entitlement over time ---------------------------------------------------------------------


async def test_cancellation_and_expiry_return_user_to_free(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        c, uid = await env.user()
        hc = env.client("198.51.100.8")
        prov.subs["sub_1"] = sub_state(env, uid)
        await hook(hc, "evt_1", "customer.subscription.created", {"id": "sub_1"})
        assert (await c.get("/v1/quota")).json()["limit"] == 100
        # cancel_at_period_end keeps access until the period ends
        prov.subs["sub_1"] = sub_state(env, uid, cancel=True)
        await hook(hc, "evt_2", "customer.subscription.updated", {"id": "sub_1"})
        sub = (await c.get("/v1/billing/subscription")).json()
        assert sub["cancel_at_period_end"] is True and sub["plan"] == "premium"
        # Stripe cancels at the end: back to free immediately
        prov.subs["sub_1"] = sub_state(env, uid, status="canceled")
        await hook(hc, "evt_3", "customer.subscription.deleted", {"id": "sub_1"})
        q = (await c.get("/v1/quota")).json()
        assert (q["plan"], q["limit"]) == ("free", 10)
        assert (await c.get("/v1/billing/subscription")).json()["plan"] == "free"


@pytest.mark.parametrize("status", ["canceled", "unpaid", "incomplete", "incomplete_expired", "paused", "none"])
async def test_non_entitled_statuses_are_free(tmp_path, status):
    async with Env(tmp_path, billing_provider=FakeProvider()) as env:
        c, uid = await env.user()
        env.set_subscription(uid, plan="premium", status=status)
        assert (await c.get("/v1/quota")).json()["plan"] == "free"


@pytest.mark.parametrize("status", ["active", "trialing", "past_due"])
async def test_entitled_statuses_keep_plan(tmp_path, status):
    async with Env(tmp_path, billing_provider=FakeProvider()) as env:
        c, uid = await env.user()
        env.set_subscription(uid, plan="premium", status=status)
        assert (await c.get("/v1/quota")).json()["limit"] == 100


async def test_missed_webhook_failsafe_after_period_end_grace(tmp_path):
    async with Env(tmp_path, billing_provider=FakeProvider()) as env:
        c, uid = await env.user()
        end = env.clock.now + timedelta(days=10)
        env.set_subscription(uid, plan="premium", status="active", period_end=end)
        env.clock.now = end + timedelta(days=3) - timedelta(seconds=1)
        assert (await c.get("/v1/quota")).json()["plan"] == "premium"
        env.clock.now = end + timedelta(days=3)
        assert (await c.get("/v1/quota")).json()["plan"] == "free"
        assert (await c.get("/v1/billing/subscription")).json()["plan"] == "free"
        # Unknown plan ids never grant anything.
        env.set_subscription(uid, plan="enterprise", status="active", period_end=env.clock.now + timedelta(days=9))
        assert (await c.get("/v1/quota")).json()["plan"] == "free"


def test_entitled_plan_for_edges():
    now = utc(2026, 12, 1)
    assert entitled_plan_for("active", "premium", None, now).id == "premium"
    assert entitled_plan_for("active", "free", None, now) is None
    assert entitled_plan_for("active", None, None, now) is None
    naive_end = utc(2026, 12, 1).replace(tzinfo=None)  # SQLite round-trip
    assert entitled_plan_for("active", "premium", naive_end, now).id == "premium"


async def test_legacy_plan_rows_in_db_are_free_without_errors(tmp_path):
    async with Env(tmp_path) as env:
        c, uid = await env.user()
        for legacy in ("plus", "pro", "max", "bogus"):
            env.set_subscription(uid, plan=legacy, status="active")
            q = (await c.get("/v1/quota")).json()
            assert (q["plan"], q["limit"]) == ("free", 10)
            assert (await c.get("/v1/billing/subscription")).status_code == 200


async def test_unknown_plan_id_degrades_to_free(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        c, uid = await env.user()
        hc = env.client("198.51.100.8")
        prov.subs["sub_1"] = sub_state(env, uid, plan="premium")
        await hook(hc, "evt_1", "customer.subscription.created", {"id": "sub_1"})
        assert (await c.get("/v1/quota")).json()["limit"] == 100
        # A stored plan id that no longer exists (old plus/pro/max rows) is the free tier.
        prov.subs["sub_1"] = sub_state(env, uid, plan="plus")
        await hook(hc, "evt_2", "customer.subscription.updated", {"id": "sub_1"})
        q = (await c.get("/v1/quota")).json()
        assert (q["plan"], q["limit"]) == ("free", 10)


# --- account deletion ---------------------------------------------------------------------------------


async def delete_account(c):
    return await c.post("/v1/auth/account/delete", json={"password": PASSWORD})


async def test_account_deletion_cancels_subscription_and_removes_rows(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        c, uid = await env.user()
        await c.get("/v1/cards/compare", params={"name": "Card A"})
        env.set_subscription(uid, plan="premium", status="active", sub_id="sub_1", customer_id="cus_1")
        assert env.rows(USAGE, user_id=uid)
        assert (await delete_account(c)).status_code == 204
        assert prov.cancelled == ["sub_1"]
        assert env.rows(SUBS, user_id=uid) == [] and env.rows(USAGE, user_id=uid) == []
        assert env.rows(USERS, id=uid) == []


async def test_account_deletion_aborts_when_cancel_fails(tmp_path):
    prov = FakeProvider()
    async with Env(tmp_path, billing_provider=prov) as env:
        c, uid = await env.user()
        env.set_subscription(uid, plan="premium", status="active", sub_id="sub_1", customer_id="cus_1")
        prov.fail.add("cancel_subscription")
        r = await delete_account(c)
        assert (r.status_code, r.json()) == (502, {"detail": "could not cancel subscription"})
        assert env.rows(USERS, id=uid) and row_of(env, uid) is not None


async def test_account_deletion_with_billing_disabled_and_live_subscription(tmp_path):
    async with Env(tmp_path) as env:
        c, uid = await env.user()
        env.set_subscription(uid, plan="premium", status="active", sub_id="sub_1", customer_id="cus_1")
        r = await delete_account(c)
        assert (r.status_code, r.json()) == (502, {"detail": "could not cancel subscription"})
        assert env.rows(USERS, id=uid)
        # terminal subscriptions and subscription-less users delete fine
        env.set_subscription(uid, plan="premium", status="canceled", sub_id="sub_1", customer_id="cus_1")
        assert (await delete_account(c)).status_code == 204
        assert env.rows(SUBS, user_id=uid) == []


# --- Stripe wiring: real HMAC + respx ---------------------------------------------------------


@respx.mock
async def test_stripe_provider_end_to_end_webhook(tmp_path):
    secret = "whsec_e2e"
    holder: dict = {}

    def provider_clock():
        return holder["env"].clock.now.timestamp()

    prov = StripeBillingProvider("sk_test_x", secret, clock=provider_clock)
    async with Env(tmp_path, billing_provider=prov) as env:
        holder["env"] = env
        c, uid = await env.user()
        hc = env.client("198.51.100.8")

        def post(event_id, type_, obj, *, key=secret):
            body = json.dumps({"id": event_id, "type": type_, "data": {"object": obj}}).encode()
            t = int(env.clock.now.timestamp())
            mac = hmac.new(key.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
            return hc.post("/v1/billing/webhook", content=body, headers={"Stripe-Signature": f"t={t},v1={mac}"})

        sub = respx.get("https://api.stripe.com/v1/subscriptions/sub_1").respond(json={
            "id": "sub_1", "status": "active", "customer": "cus_1", "metadata": {"user_id": uid},
            "items": {"data": [{"price": {"lookup_key": "cardtutor_premium_monthly"},
                                "current_period_end": int(env.clock.now.timestamp()) + 86400 * 5}]}})
        assert (await post("evt_bad", "invoice.paid", {"subscription": "sub_1"}, key="whsec_wrong")).status_code == 400
        assert not sub.called
        r = await post("evt_1", "invoice.paid", {"parent": {"subscription_details": {"subscription": "sub_1"}}})
        assert r.status_code == 200
        assert (await c.get("/v1/quota")).json()["plan"] == "premium"
        assert sub.call_count == 1
        assert (await post("evt_1", "invoice.paid", {"subscription": "sub_1"})).json()["duplicate"] is True
        assert sub.call_count == 1
        # replay outside the 5 minute window is refused
        stale_t = int(env.clock.now.timestamp()) - 400
        body = b'{"id":"evt_old","type":"invoice.paid","data":{"object":{"subscription":"sub_1"}}}'
        mac = hmac.new(secret.encode(), f"{stale_t}.".encode() + body, hashlib.sha256).hexdigest()
        r = await hc.post("/v1/billing/webhook", content=body, headers={"Stripe-Signature": f"t={stale_t},v1={mac}"})
        assert r.status_code == 400


# --- dev provider ---------------------------------------------------------------------------------------


def test_dev_provider_refused_outside_loopback(monkeypatch):
    monkeypatch.setenv("CZ_MTG_BILLING_DEV_FAKE", "true")
    for url in ("https://card-tutor.example", "http://192.168.1.5:8080", "http://localhost.evil.com"):
        monkeypatch.setenv("CZ_MTG_PUBLIC_BASE_URL", url)
        with pytest.raises(RuntimeError, match="loopback"):
            create_app()
    # Unset (the default would be loopback) is refused too: must be explicit.
    monkeypatch.delenv("CZ_MTG_PUBLIC_BASE_URL")
    with pytest.raises(RuntimeError, match="explicitly set"):
        create_app()
    monkeypatch.setenv("CZ_MTG_PUBLIC_BASE_URL", "  ")
    with pytest.raises(RuntimeError, match="explicitly set"):
        provider_from_env(lambda: utc(2026, 1, 1))
    for url in ("http://127.0.0.1:5173", "http://[::1]:5173"):
        monkeypatch.setenv("CZ_MTG_PUBLIC_BASE_URL", url)
        assert isinstance(provider_from_env(lambda: utc(2026, 1, 1)), DevBillingProvider)


def test_provider_selection(monkeypatch, caplog):
    clock = lambda: utc(2026, 1, 1)  # noqa: E731
    caplog.set_level(logging.WARNING)
    assert provider_from_env(clock) is None
    monkeypatch.setenv("CZ_MTG_STRIPE_SECRET_KEY", "sk_test_x")
    assert provider_from_env(clock) is None and "only one of" in caplog.text
    monkeypatch.setenv("CZ_MTG_STRIPE_WEBHOOK_SECRET", "whsec_x")
    assert isinstance(provider_from_env(clock), StripeBillingProvider)
    monkeypatch.setenv("CZ_MTG_BILLING_DEV_FAKE", "true")
    monkeypatch.setenv("CZ_MTG_PUBLIC_BASE_URL", "https://prod.example")  # dev flag is ignored, no error
    assert isinstance(provider_from_env(clock), StripeBillingProvider)
    assert "ignored" in caplog.text
    assert "sk_test_x" not in caplog.text and "whsec_x" not in caplog.text


async def test_dev_provider_lifecycle_and_route_gating(tmp_path):
    async with Env(tmp_path) as env:
        env.app  # providerless app has no dev route
        c, _ = await env.user()
        assert (await c.post("/v1/billing/dev/cancel")).status_code in (404, 405)
    dev = DevBillingProvider()
    async with Env(tmp_path / "d", billing_provider=dev) as env:
        c, _uid = await env.user()
        assert (await c.get("/v1/config")).json()["billing"] == {"enabled": True, "provider": "dev"}
        url = (await c.post("/v1/billing/checkout", json={"plan": "premium"})).json()["url"]
        assert url.startswith("http://localhost:8080/account.html?billing=success&session_id=dev_cs_")
        session_id = url.split("session_id=")[1]
        r = await c.post("/v1/billing/checkout/confirm", json={"session_id": session_id})
        assert r.json()["plan"] == "premium" and r.json()["status"] == "active"
        assert (await c.get("/v1/quota")).json()["limit"] == 100
        portal = (await c.post("/v1/billing/portal")).json()["url"]
        assert portal == "http://localhost:8080/account.html?billing=dev-portal"
        r = await c.post("/v1/billing/dev/cancel")
        assert r.status_code == 200 and r.json()["plan"] == "free" and r.json()["status"] == "canceled"
        assert (await c.get("/v1/quota")).json()["limit"] == 10
        assert (await env.client().post("/v1/billing/dev/cancel")).status_code == 401
        # webhooks never validate under the dev provider
        r = await hook(env.client("198.51.100.8"), "evt_1", "invoice.paid", {"subscription": "x"})
        assert r.status_code == 400


# --- leak hygiene ---------------------------------------------------------------------------------------------


async def test_provider_failure_does_not_leak_detail(tmp_path, caplog):
    class Leaky(FakeProvider):
        async def create_checkout(self, **kw):
            raise BillingProviderError("sk_test_SECRET raw payload cus_999")

    async with Env(tmp_path, billing_provider=Leaky()) as env:
        c, _ = await env.user()
        caplog.set_level(logging.DEBUG)
        r = await c.post("/v1/billing/checkout", json={"plan": "premium"})
        assert r.status_code == 502
        assert "sk_test" not in r.text and "cus_999" not in r.text
        assert "sk_test" not in caplog.text
