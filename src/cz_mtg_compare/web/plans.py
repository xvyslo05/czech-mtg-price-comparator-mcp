"""Subscription tiers. Single source for the backend, the pricing page
(``GET /v1/billing/plans``) and ``scripts/stripe_setup.py``.

``anonymous`` / ``free`` daily search limits and shop sets are defaults here;
at runtime ``QuotaSettings`` may override them via env (see ``quota.py``)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Plan:
    id: str
    name: str
    daily_searches: int
    # Deprecated, unused: bulk searches draw on ``daily_searches``.
    daily_decklists: int
    price_cents: int
    currency: str
    lookup_key: str | None
    # Allowed shop ids; None = every shop.
    shops: tuple[str, ...] | None = None
    # Max distinct card names per bulk search (0 = no bulk searches).
    bulk_max_cards: int = 0
    # Shopping cart (planned; display only for now).
    cart: bool = False
    # Planned advertising after a search: "full" | "short" | "none".
    # Not shown anywhere yet; no behaviour depends on it.
    ads: str = "none"


ANONYMOUS_SHOPS: tuple[str, ...] = ("cernyrytir",)
FREE_SHOPS: tuple[str, ...] = ("cernyrytir", "rishada", "mtgspot")

ANONYMOUS = Plan("anonymous", "Bez účtu", 2, 0, 0, "USD", None, ANONYMOUS_SHOPS, 0, False, "full")
FREE = Plan("free", "S účtem", 10, 1, 0, "USD", None, FREE_SHOPS, 10, False, "short")
PREMIUM = Plan(
    "premium", "Premium", 100, 5, 300, "USD", "cardtutor_premium_monthly", None, 100, True, "none"
)

# Display order.
PLANS: tuple[Plan, ...] = (ANONYMOUS, FREE, PREMIUM)
PAID_PLANS: tuple[Plan, ...] = tuple(p for p in PLANS if p.lookup_key is not None)


def plan_by_id(plan_id: str | None) -> Plan | None:
    return next((p for p in PLANS if p.id == plan_id), None)


def plan_by_lookup_key(lookup_key: str | None) -> Plan | None:
    if lookup_key is None:
        return None
    return next((p for p in PAID_PLANS if p.lookup_key == lookup_key), None)
