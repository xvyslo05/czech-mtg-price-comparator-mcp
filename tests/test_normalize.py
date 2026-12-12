import pytest

from cz_mtg_compare.models import Condition
from cz_mtg_compare.normalize import (
    normalize_edition,
    normalize_language,
    parse_price_czk,
    parse_stock_qty,
    strip_card_suffixes,
)


def test_parse_price_handles_thinspace_and_currency():
    assert parse_price_czk("1 449 Kč") == 1449
    assert parse_price_czk("1 449 Kč") == 1449
    assert parse_price_czk("1 449 Kč") == 1449
    assert parse_price_czk("270 Kč") == 270
    assert parse_price_czk("CZK 35") == 35


def test_parse_price_returns_none_for_garbage():
    assert parse_price_czk("") is None
    assert parse_price_czk("no price here") is None


def test_parse_stock_qty():
    assert parse_stock_qty("skladem 2 ks") == 2
    assert parse_stock_qty("Skladem (>4 ks)") == 4
    assert parse_stock_qty("Skladem 0 ks") == 0
    assert parse_stock_qty("Předobjednávka") == 0
    assert parse_stock_qty("") == 0


def test_strip_card_suffixes_foil():
    name, foil, cond = strip_card_suffixes("Lightning Bolt (foil)")
    assert name == "Lightning Bolt"
    assert foil is True
    assert cond == Condition.UNKNOWN


def test_strip_card_suffixes_condition():
    name, foil, cond = strip_card_suffixes("Lightning Bolt (LP)")
    assert name == "Lightning Bolt"
    assert foil is False
    assert cond == Condition.LP


def test_strip_card_suffixes_stacked():
    name, foil, cond = strip_card_suffixes("Lightning Bolt (foil) (PL)")
    assert name == "Lightning Bolt"
    assert foil is True
    assert cond == Condition.PL


def test_strip_card_suffixes_unknown_token_preserved():
    # Unknown suffix should not be stripped.
    name, foil, cond = strip_card_suffixes("Card Name (Promo)")
    assert name == "Card Name (Promo)"
    assert foil is False
    assert cond == Condition.UNKNOWN


def test_parse_price_with_nbsp():
    # Shoptet emits prices with a non-breaking space between digits and Kč.
    assert parse_price_czk("1 449 Kč") == 1449
    assert parse_price_czk("35 Kč") == 35


def test_parse_price_with_thinspace():
    # Some shops use U+2009 thin space.
    assert parse_price_czk("1 449 Kč") == 1449


def test_parse_stock_qty_with_nbsp():
    # blacklotus emits "(1&nbsp;ks)" in HTML which decodes to nbsp.
    assert parse_stock_qty("Skladem (1 ks)") == 1
    assert parse_stock_qty("Skladem (>4 ks)") == 4


def test_normalize_condition_returns_unknown_for_garbage():
    from cz_mtg_compare.normalize import normalize_condition
    assert normalize_condition(None) == Condition.UNKNOWN
    assert normalize_condition("") == Condition.UNKNOWN
    assert normalize_condition("???") == Condition.UNKNOWN


def test_strip_card_suffixes_with_split_card_name():
    # '//' is part of the card name and must not be confused with a suffix.
    name, foil, cond = strip_card_suffixes("Emeritus of Conflict // Lightning Bolt")
    assert name == "Emeritus of Conflict // Lightning Bolt"
    assert foil is False
    assert cond == Condition.UNKNOWN

    # Same name but with foil suffix.
    name, foil, cond = strip_card_suffixes("Emeritus of Conflict // Lightning Bolt (foil)")
    assert name == "Emeritus of Conflict // Lightning Bolt"
    assert foil is True


def test_strip_card_suffixes_does_not_loop_on_pathological_input():
    """Defensive: an input that's just nested parens shouldn't hang or crash."""
    name, foil, _cond = strip_card_suffixes("X (Promo) (Promo) (Promo)")
    # Whatever the result, the function must terminate.
    assert isinstance(name, str)
    assert isinstance(foil, bool)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1 449 Kč", 1449.0),
        ("1 449 Kč", 1449.0),
        ("1 449 Kč", 1449.0),
        ("270 Kč", 270.0),
        ("12,50 Kč", 12.5),
        ("0,49 Kč", 0.49),
        ("1 449,50 Kč", 1449.5),
        ("1.449 Kč", 1449.0),
        ("1.449,50 Kč", 1449.5),
        ("270,- Kč", 270.0),
        ("", None),
        (None, None),
    ],
)
def test_parse_price_czk_decimals(text, expected):
    assert parse_price_czk(text) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Anglicky", "EN"),
        ("Angličtina", "EN"),
        ("English", "EN"),
        ("en", "EN"),
        ("Česky", "CS"),
        ("Deutsch", "DE"),
        ("German", "DE"),
        ("Français", "FR"),
        ("Italsky", "IT"),
        ("Španělsky", "ES"),
        ("Japanese", "JA"),
        ("JP", "JA"),
        ("Chinese Simplified", "ZHS"),
        ("Traditional Chinese", "ZHT"),
        ("Chinese", "ZH"),
        ("CZ", "CS"),
        ("fr", "FR"),
        ("Klingon", "Klingon"),
        ("  Anglicky ", "EN"),
        ("", None),
        ("   ", None),
        (None, None),
    ],
)
def test_normalize_language(value, expected):
    assert normalize_language(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Innistrad : Double Feature", "Innistrad: Double Feature"),
        ("  Commander   Masters ", "Commander Masters"),
        ("Innistrad: Double Feature", "Innistrad: Double Feature"),
        ("", None),
        (None, None),
    ],
)
def test_normalize_edition(value, expected):
    assert normalize_edition(value) == expected


def test_offer_validators_round_price_and_normalize_fields():
    from cz_mtg_compare.models import Offer

    offer = Offer(
        shop="tolarie",
        card_name="X",
        edition="Innistrad : Double Feature",
        language="Anglicky",
        price_czk=12.3456,
        url="https://example.com/x",
    )
    assert offer.price_czk == 12.35
    assert offer.language == "EN"
    assert offer.edition == "Innistrad: Double Feature"
    assert offer.stock_exact is True
    assert Offer(shop="tolarie", card_name="X", price_czk=270, url="u").price_czk == 270.0


def test_offer_rejects_non_finite_price():
    from pydantic import ValidationError

    from cz_mtg_compare.models import Offer

    for bad in (float("nan"), float("inf")):
        with pytest.raises(ValidationError):
            Offer(shop="tolarie", card_name="X", price_czk=bad, url="u")


def test_is_stock_lower_bound():
    from cz_mtg_compare.normalize import is_stock_lower_bound

    assert is_stock_lower_bound("(>4 ks)")
    assert is_stock_lower_bound("Skladem více než 5 ks")
    assert is_stock_lower_bound("5+ ks")
    assert not is_stock_lower_bound("(1 ks)")
    assert not is_stock_lower_bound("")
