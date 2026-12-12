"""StripeBillingProvider against respx: request shape, parsing, signatures."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from urllib.parse import parse_qsl

import httpx
import pytest
import respx

from cz_mtg_compare.web.billing_provider import (
    BillingProviderError,
    BillingSignatureError,
)
from cz_mtg_compare.web.plans import PREMIUM
from cz_mtg_compare.web.stripe_client import (
    STRIPE_API_VERSION,
    StripeBillingProvider,
)

SECRET = "sk_test_SECRETKEY"
WHSEC = "whsec_testsecret"
NOW = 1_800_000_000
API = "https://api.stripe.com/v1"


def provider(now: float = NOW) -> StripeBillingProvider:
    return StripeBillingProvider(SECRET, WHSEC, clock=lambda: now)


def sign(body: bytes, *, secret: str = WHSEC, t: int = NOW) -> str:
    mac = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


EVENT = json.dumps(
    {"id": "evt_1", "type": "invoice.paid", "data": {"object": {"id": "in_1"}}}
).encode()


# --- webhook signature ---------------------------------------------------


def test_signature_accepts_valid_event():
    event = provider().parse_webhook(EVENT, sign(EVENT))
    assert (event.id, event.type, event.object) == ("evt_1", "invoice.paid", {"id": "in_1"})


def test_signature_rejects_wrong_secret_and_tampered_body():
    with pytest.raises(BillingSignatureError):
        provider().parse_webhook(EVENT, sign(EVENT, secret="whsec_other"))
    with pytest.raises(BillingSignatureError):
        provider().parse_webhook(EVENT + b" ", sign(EVENT))
    with pytest.raises(BillingSignatureError):
        provider().parse_webhook(EVENT, "")


@pytest.mark.parametrize("header", ["garbage", "t=abc,v1=00", "v1=00", f"t={NOW}", f"t={NOW},v0=00",
                                    f"t={NOW},v1=h\u00e9llo\u2603"])
def test_signature_rejects_malformed_headers(header):
    with pytest.raises(BillingSignatureError):
        provider().parse_webhook(EVENT, header)


def test_signature_replay_window():
    header = sign(EVENT)
    provider(NOW + 300).parse_webhook(EVENT, header)  # boundary still fine
    with pytest.raises(BillingSignatureError):
        provider(NOW + 301).parse_webhook(EVENT, header)
    with pytest.raises(BillingSignatureError):
        provider(NOW - 301).parse_webhook(EVENT, header)


def test_signature_any_v1_matches_and_v0_is_ignored():
    good = sign(EVENT).split("v1=")[1]
    provider().parse_webhook(EVENT, f"t={NOW},v1={'0' * 64},v1={good}")
    provider().parse_webhook(EVENT, f"t={NOW},v0={'0' * 64},v1={good}")
    with pytest.raises(BillingSignatureError):  # a valid v0 alone is not accepted
        provider().parse_webhook(EVENT, f"t={NOW},v0={good}")


def test_signed_but_malformed_body_is_rejected():
    for body in (b"not json", b"[]", b'{"id": 1, "type": "x", "data": {"object": {}}}', b'{"id":"e","type":"x"}'):
        with pytest.raises(BillingSignatureError):
            provider().parse_webhook(body, sign(body))


# --- API calls ---------------------------------------------------------------


def form(request: httpx.Request) -> list[tuple[str, str]]:
    return parse_qsl(request.content.decode(), keep_blank_values=True)


@respx.mock
async def test_create_checkout_creates_customer_then_session():
    customer = respx.post(f"{API}/customers").respond(json={"id": "cus_1"})
    price = respx.get(f"{API}/prices").respond(json={"data": [{"id": "price_premium"}]})
    session = respx.post(f"{API}/checkout/sessions").respond(json={"id": "cs_1", "url": "https://stripe/pay"})
    link = await provider().create_checkout(
        user_id="u-1", email="a@example.com", customer_id=None, plan=PREMIUM,
        success_url="https://app/ok?s={CHECKOUT_SESSION_ID}", cancel_url="https://app/no",
    )
    assert (link.url, link.customer_id) == ("https://stripe/pay", "cus_1")

    c = customer.calls.last.request
    assert c.headers["Idempotency-Key"] == "customer-u-1"
    assert form(c) == [("email", "a@example.com"), ("metadata[user_id]", "u-1")]
    p = price.calls.last.request
    assert p.url.params.get_list("lookup_keys[]") == ["cardtutor_premium_monthly"]
    s = session.calls.last.request
    assert s.headers["Authorization"] == f"Bearer {SECRET}"
    assert s.headers["Stripe-Version"] == STRIPE_API_VERSION
    assert s.headers["Idempotency-Key"] and s.headers["Idempotency-Key"] != "customer-u-1"
    assert dict(form(s)) == {
        "mode": "subscription", "customer": "cus_1", "client_reference_id": "u-1",
        "metadata[user_id]": "u-1", "subscription_data[metadata][user_id]": "u-1",
        "line_items[0][price]": "price_premium", "line_items[0][quantity]": "1",
        "success_url": "https://app/ok?s={CHECKOUT_SESSION_ID}", "cancel_url": "https://app/no",
    }


@respx.mock
async def test_price_lookup_cached_on_hit_only():
    prices = respx.get(f"{API}/prices").mock(side_effect=[
        httpx.Response(200, json={"data": []}),
        httpx.Response(200, json={"data": [{"id": "price_premium"}]}),
        httpx.Response(200, json={"data": [{"id": "price_other"}]}),
    ])
    respx.post(f"{API}/checkout/sessions").respond(json={"url": "https://stripe/pay"})
    p = provider()
    kwargs = {"user_id": "u", "email": "a@b.c", "customer_id": "cus_1", "plan": PREMIUM, "success_url": "s", "cancel_url": "c"}
    with pytest.raises(BillingProviderError):
        await p.create_checkout(**kwargs)  # missing price is an error, not cached
    await p.create_checkout(**kwargs)
    await p.create_checkout(**kwargs)
    assert prices.call_count == 2  # second success served from cache


@pytest.mark.parametrize("shape", ["top", "items"])
@respx.mock
async def test_fetch_subscription_period_end_shapes(shape):
    item = {"price": {"lookup_key": "cardtutor_premium_monthly"}}
    body = {"id": "sub_1", "status": "active", "customer": "cus_1",
            "metadata": {"user_id": "u-1"}, "cancel_at_period_end": False, "cancel_at": None,
            "items": {"data": [item]}}
    if shape == "top":
        body["current_period_end"] = 1_900_000_000
    else:
        item["current_period_end"] = 1_900_000_000
    respx.get(f"{API}/subscriptions/sub_1").respond(json=body)
    state = await provider().fetch_subscription("sub_1")
    assert state.plan_id == "premium" and state.user_id == "u-1" and state.customer_id == "cus_1"
    assert state.current_period_end.timestamp() == 1_900_000_000
    assert state.current_period_end.tzinfo is not None
    assert state.cancel_at_period_end is False


@respx.mock
async def test_fetch_subscription_cancellation_flags_and_unknown_price():
    body = {"id": "sub_1", "status": "past_due", "customer": {"id": "cus_9"}, "cancel_at": 1_900_000_000,
            "items": {"data": [{"price": {"lookup_key": "legacy"}}]}}
    respx.get(f"{API}/subscriptions/sub_1").respond(json=body)
    state = await provider().fetch_subscription("sub_1")
    assert state.cancel_at_period_end is True and state.plan_id is None
    assert state.customer_id == "cus_9" and state.user_id is None and state.current_period_end is None


@respx.mock
async def test_fetch_checkout_paid_states_and_404():
    respx.get(f"{API}/checkout/sessions/cs_paid").respond(json={
        "status": "complete", "payment_status": "paid", "client_reference_id": "u-1",
        "customer": "cus_1", "subscription": "sub_1"})
    respx.get(f"{API}/checkout/sessions/cs_open").respond(json={
        "status": "open", "payment_status": "unpaid", "metadata": {"user_id": "u-2"}})
    respx.get(f"{API}/checkout/sessions/cs_free").respond(json={
        "status": "complete", "payment_status": "no_payment_required", "client_reference_id": "u-3"})
    respx.get(f"{API}/checkout/sessions/cs_gone").respond(404, json={"error": {"code": "resource_missing"}})
    p = provider()
    paid = await p.fetch_checkout("cs_paid")
    assert (paid.paid, paid.user_id, paid.customer_id, paid.subscription_id) == (True, "u-1", "cus_1", "sub_1")
    open_ = await p.fetch_checkout("cs_open")
    assert open_.paid is False and open_.user_id == "u-2"
    assert (await p.fetch_checkout("cs_free")).paid is True
    with pytest.raises(BillingProviderError) as exc:
        await p.fetch_checkout("cs_gone")
    assert exc.value.not_found


@respx.mock
async def test_cancel_is_idempotent_for_missing_but_raises_otherwise():
    respx.delete(f"{API}/subscriptions/sub_ok").respond(json={"id": "sub_ok", "status": "canceled"})
    respx.delete(f"{API}/subscriptions/sub_gone").respond(404, json={"error": {"code": "resource_missing"}})
    respx.delete(f"{API}/subscriptions/sub_err").respond(500, json={"error": {"message": "secret detail"}})
    p = provider()
    await p.cancel_subscription("sub_ok")
    await p.cancel_subscription("sub_gone")
    with pytest.raises(BillingProviderError):
        await p.cancel_subscription("sub_err")


@respx.mock
async def test_cancel_other_4xx_checks_subscription_before_raising():
    err = {"error": {"code": "subscription_not_cancelable"}}
    for sub in ("sub_done", "sub_expired", "sub_live", "sub_vanished", "sub_fetch_5xx"):
        respx.delete(f"{API}/subscriptions/{sub}").respond(400, json=err)
    respx.get(f"{API}/subscriptions/sub_done").respond(json={"id": "sub_done", "status": "canceled"})
    respx.get(f"{API}/subscriptions/sub_expired").respond(
        json={"id": "sub_expired", "status": "incomplete_expired"})
    respx.get(f"{API}/subscriptions/sub_live").respond(json={"id": "sub_live", "status": "active"})
    respx.get(f"{API}/subscriptions/sub_vanished").respond(404, json={"error": {"code": "resource_missing"}})
    respx.get(f"{API}/subscriptions/sub_fetch_5xx").respond(500, json={})
    p = provider()
    await p.cancel_subscription("sub_done")
    await p.cancel_subscription("sub_expired")
    await p.cancel_subscription("sub_vanished")
    with pytest.raises(BillingProviderError):
        await p.cancel_subscription("sub_live")
    with pytest.raises(BillingProviderError):
        await p.cancel_subscription("sub_fetch_5xx")


@respx.mock
async def test_portal_and_error_hygiene(caplog):
    respx.post(f"{API}/billing_portal/sessions").respond(
        400, json={"error": {"message": f"leak {SECRET} cus_x", "code": "config"}})
    caplog.set_level(logging.DEBUG)
    with pytest.raises(BillingProviderError) as exc:
        await provider().create_portal(customer_id="cus_1", return_url="https://app/account")
    assert SECRET not in str(exc.value) and "leak" not in str(exc.value)
    assert SECRET not in caplog.text and "leak" not in caplog.text


@respx.mock
async def test_transport_failure_is_generic(caplog):
    respx.get(f"{API}/subscriptions/sub_1").mock(side_effect=httpx.ConnectTimeout("boom"))
    with pytest.raises(BillingProviderError):
        await provider().fetch_subscription("sub_1")


@respx.mock
async def test_ids_are_url_quoted():
    route = respx.get(f"{API}/checkout/sessions/a%2Fb").respond(json={"status": "open"})
    await provider().fetch_checkout("a/b")
    assert route.called
