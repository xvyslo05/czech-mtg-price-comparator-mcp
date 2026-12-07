from __future__ import annotations

import pytest

from cz_mtg_compare.name_match import normalize_name, offer_matches


@pytest.mark.parametrize(
    "offer_name",
    [
        "Tundra",
        "tundra",
        "Tundra (GD)",
        "Tundra - Promo Pack",
        "Tundra – Promo Pack",
        "Tundra | Promo Pack",
        "Tundra [Foil]",
        "(Foil) Tundra",
    ],
)
def test_tundra_listings_match(offer_name: str) -> None:
    assert offer_matches(offer_name, ["Tundra"])


@pytest.mark.parametrize(
    "offer_name",
    [
        "Tundra Wolves",
        "Tundra Fumarole",
        "Tundra Fumarole (Extended Art)",
        "Tundra Fumarole (foil) (extended art)",
        "Tundra Fumarole - Promo Pack",
        "Tundra Wall (V.1)",
        "Tundra-Fumarole",
        "Tundra-Panzer",
        "Tundrawölfe",
        "Tundrakavu",
        "Zootopia - Tundratown",
        "Zootopia | Tundra",
    ],
)
def test_other_cards_do_not_match_tundra(offer_name: str) -> None:
    assert not offer_matches(offer_name, ["Tundra"])


@pytest.mark.parametrize(
    "offer_name",
    [
        "Sol Ring",
        "Sol Ring (V.3)",
        "Sol Ring (#249) (borderless)",
        "Sol Ring (V.1 - Avengers)",
        "Sol Ring (Sonnenring)",
    ],
)
def test_sol_ring_decorations(offer_name: str) -> None:
    assert offer_matches(offer_name, ["Sol Ring"])


def test_lightning_bolt_is_not_the_mdfc_that_contains_it() -> None:
    assert offer_matches("Lightning Bolt (foil) (showcase)", ["Lightning Bolt"])
    assert not offer_matches("Emeritus of Conflict // Lightning Bolt", ["Lightning Bolt"])
    assert not offer_matches("Emeritus of Conflict /Lightning Bolt", ["Lightning Bolt"])


@pytest.mark.parametrize(
    "offer_name",
    [
        "Delver of Secrets // Insectile Aberration",
        "Delver of Secrets / Insectile Aberration",
        "Delver Of Secrets",
        "Delver of Secrets (Retro Frame)",
        "Delver of Secrets (#2367) (foil) (showcase)",
    ],
)
def test_double_faced_names(offer_name: str) -> None:
    targets = ["Delver of Secrets // Insectile Aberration", "Delver of Secrets"]
    assert offer_matches(offer_name, targets)


def test_foreign_printed_name_is_a_target() -> None:
    assert offer_matches("Blitzschlag", ["Lightning Bolt", "Blitzschlag"])
    assert not offer_matches("Blitzschlag", ["Lightning Bolt"])


def test_real_name_containing_separator_matches_raw_first() -> None:
    assert offer_matches("Hazezon - Tamar", ["Hazezon - Tamar"])
    assert offer_matches("Hazezon - Tamar", ["Hazezon"])  # undecorated fallback


def test_diacritics_apostrophes_and_whitespace() -> None:
    assert offer_matches("  Jötun   Grunt ", ["Jotun Grunt"])
    assert offer_matches("Urza’s Tower", ["Urza's Tower"])
    assert normalize_name("A—B") == "a-b"


def test_empty_names_never_match() -> None:
    assert not offer_matches("", ["Tundra"])
    assert not offer_matches("(GD)", [""])
