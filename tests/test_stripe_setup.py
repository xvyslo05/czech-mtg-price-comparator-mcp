"""Pure request building of scripts/stripe_setup.py (the script never runs in tests)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from cz_mtg_compare.web.plans import PAID_PLANS, PREMIUM

_spec = importlib.util.spec_from_file_location(
    "stripe_setup", Path(__file__).resolve().parents[1] / "scripts" / "stripe_setup.py"
)
stripe_setup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(stripe_setup)


def test_price_form_follows_plans():
    assert stripe_setup.price_form(PREMIUM) == {
        "product": "cardtutor", "currency": "usd", "unit_amount": "300",
        "recurring[interval]": "month", "lookup_key": "cardtutor_premium_monthly",
    }
    assert stripe_setup.product_form() == {"id": "cardtutor", "name": "Card Tutor"}
    assert [p.lookup_key for p in PAID_PLANS] == ["cardtutor_premium_monthly"]


def test_price_matches_detects_drift():
    ok = {"unit_amount": 300, "currency": "usd", "recurring": {"interval": "month"}}
    assert stripe_setup.price_matches(ok, PREMIUM)
    assert not stripe_setup.price_matches({**ok, "unit_amount": 200}, PREMIUM)
    assert not stripe_setup.price_matches({**ok, "currency": "eur"}, PREMIUM)
    assert not stripe_setup.price_matches({**ok, "recurring": {"interval": "year"}}, PREMIUM)
