"""Create the Card Tutor product and monthly prices in Stripe (idempotent).

Usage (test mode first; keys are per mode):

    CZ_MTG_STRIPE_SECRET_KEY=sk_test_... PYTHONPATH=src python scripts/stripe_setup.py

Prices come from ``cz_mtg_compare.web.plans`` and are found again by lookup
key, so re-running creates nothing twice. Stripe prices are immutable: when an
existing price differs from plans.py this script only warns; to reprice,
create a new price with ``transfer_lookup_key=true`` by hand.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cz_mtg_compare.web.plans import PAID_PLANS, Plan  # noqa: E402
from cz_mtg_compare.web.stripe_client import STRIPE_API_BASE, STRIPE_API_VERSION  # noqa: E402

PRODUCT_ID = "cardtutor"
PRODUCT_NAME = "Card Tutor"


def product_form() -> dict[str, str]:
    return {"id": PRODUCT_ID, "name": PRODUCT_NAME}


def price_form(plan: Plan) -> dict[str, str]:
    assert plan.lookup_key is not None
    return {
        "product": PRODUCT_ID,
        "currency": plan.currency.lower(),
        "unit_amount": str(plan.price_cents),
        "recurring[interval]": "month",
        "lookup_key": plan.lookup_key,
    }


def price_matches(price: dict, plan: Plan) -> bool:
    return (
        price.get("unit_amount") == plan.price_cents
        and str(price.get("currency", "")).upper() == plan.currency
        and (price.get("recurring") or {}).get("interval") == "month"
    )


def main() -> None:
    secret = os.environ.get("CZ_MTG_STRIPE_SECRET_KEY", "").strip()
    if not secret:
        raise SystemExit("Set CZ_MTG_STRIPE_SECRET_KEY (sk_test_... for test mode).")
    headers = {"Authorization": f"Bearer {secret}", "Stripe-Version": STRIPE_API_VERSION}
    mode = "live" if secret.startswith(("sk_live_", "rk_live_")) else "test"
    print(f"Stripe {mode} mode")
    with httpx.Client(base_url=STRIPE_API_BASE, headers=headers, timeout=20.0) as client:
        found = client.get(f"/products/{PRODUCT_ID}")
        if found.status_code == 404:
            client.post("/products", data=product_form()).raise_for_status()
            print(f"created product {PRODUCT_ID}")
        else:
            found.raise_for_status()
            print(f"found product {PRODUCT_ID}")
        for plan in PAID_PLANS:
            listed = client.get(
                "/prices", params=[("lookup_keys[]", plan.lookup_key), ("active", "true")]
            )
            listed.raise_for_status()
            existing = listed.json().get("data") or []
            if existing:
                price = existing[0]
                if price_matches(price, plan):
                    print(f"found {plan.lookup_key} ({price['id']})")
                else:
                    print(
                        f"WARNING {plan.lookup_key} ({price['id']}) differs from plans.py "
                        f"({plan.price_cents} {plan.currency}/month); left unchanged"
                    )
                continue
            created = client.post("/prices", data=price_form(plan))
            created.raise_for_status()
            print(f"created {plan.lookup_key} ({created.json()['id']})")


if __name__ == "__main__":
    main()
