from __future__ import annotations

import pytest

from cz_mtg_compare.editions import edition_matches, edition_tokens
from cz_mtg_compare.filters import is_tournament_illegal
from cz_mtg_compare.http_client import is_same_site
from cz_mtg_compare.normalize import normalize_edition

from ._factories import make_offer


@pytest.mark.parametrize(
    ("offer_edition", "offer_code"),
    [("Revised", None), ("Revised Edition", None), ("Revised - 3th Edition", None),
     ("Whatever", "3ED"), ("Whatever", "3ed"), ("3rd Edition", None), ("Third Edition", None)],
)
def test_revised_edition_matches(offer_edition, offer_code):
    assert edition_matches(offer_edition, offer_code, "Revised Edition", frozenset({"3ED"}))


def test_revised_edition_rejects_other_sets():
    assert not edition_matches("Fourth Edition", "4ED", "Revised Edition", frozenset({"3ED"}))
    assert not edition_matches("Unlimited Edition", "2ED", "Revised Edition", frozenset({"3ED"}))


def test_known_code_decides_when_offer_has_one():
    # A shop's extras code still matches its base set; another set's code does not,
    # even when the edition text contains the wanted name.
    assert edition_matches("Double Masters 2022: Extras", "2X2E", "Double Masters 2022", frozenset({"2X2"}))
    assert not edition_matches(
        "Commander Legends: Battle for Baldur's Gate",
        "CLB",
        "Commander Legends",
        frozenset({"CMR"}),
        frozenset({"CMR", "CLB"}),
    )
    # Without a code on the offer, the name decides.
    assert edition_matches("Commander Legends", None, "Commander Legends", frozenset({"CMR"}))


def test_wanted_code_text_matches_set_code():
    assert edition_matches("Whatever", "3ED", "3ed")
    assert not edition_matches("Whatever", "4ED", "3ed")


@pytest.mark.parametrize(
    ("wanted", "offer"),
    [
        ("Strixhaven Mystical Archive", "Strixhaven: Mystical Archive"),
        ("Fourth Edition", "4th Edition"),
        ("Baldur's Gate", "Baldur´s Gate"),
        ("Tales & Legends", "Tales and Legends"),
        ("Dominaria Remastered: Extras", "Dominaria Remastered Extras"),
        ("Zendikar", "ZENDÍKAR"),
    ],
)
def test_token_variants_match(wanted, offer):
    assert edition_matches(offer, None, wanted)


def test_commander_legends_does_not_match_commander_2021():
    assert not edition_matches("Commander 2021", "C21", "Commander Legends")
    assert not edition_matches(None, None, "Commander Legends")


def test_tokens():
    assert edition_tokens("The Magic: Revised - 3th Edition") == ("3rd", "3rd")
    assert edition_tokens("Edition") == ()
    assert not edition_matches("Anything", None, "Edition")


@pytest.mark.parametrize(
    ("edition", "code", "name"),
    [
        ("World Championship Decks", "WCD", "Brainstorm"),
        ("World Championship Decks 1997", None, "Brainstorm"),
        ("Collectors' Edition", None, "Plains"),
        ("Collectors’ Edition", None, "Plains"),
        ("Collectors Edition", None, "Plains"),
        ("Collector's Edition", None, "Plains"),
        ("Collector’s Edition", None, "Plains"),
        ("International Collectors' Edition", None, "Plains"),
        ("30th Anniversary Edition", None, "Plains"),
        ("Pro Tour Collector Set", None, "Plains"),
        ("Whatever", "CED", "Plains"),
        ("Whatever", "wc97", "Plains"),
        ("Whatever", None, "Brainstorm (World Championship Deck)"),
    ],
)
def test_tournament_illegal(edition, code, name):
    assert is_tournament_illegal(make_offer(name=name, edition=edition, set_code=code))


@pytest.mark.parametrize(
    ("edition", "code"),
    [
        ("Commander: Star Trek: Collector's Edition", "TRC"),
        ("Commander: Marvel Super Heroes: Collector's Edition", "MSC"),
        ("Revised Edition", "3ED"),
        ("World Championship Promos", None),
        (None, None),
    ],
)
def test_tournament_legal(edition, code):
    assert not is_tournament_illegal(make_offer(edition=edition, set_code=code))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Baldur´s Gate", "Baldur's Gate"),
        ("Baldur’s  Gate", "Baldur's Gate"),
        ("Baldur‘s Gate", "Baldur's Gate"),
        ("Baldur`s Gate", "Baldur's Gate"),
        ("Double Masters 2022 Extras", "Double Masters 2022: Extras"),
        ("Dominaria Remastered Extras", "Dominaria Remastered: Extras"),
        ("Double Masters 2022: Extras", "Double Masters 2022: Extras"),
        ("Double Masters 2022 : Extras", "Double Masters 2022: Extras"),
        ("Extras", "Extras"),
    ],
)
def test_normalize_edition_variants(value, expected):
    assert normalize_edition(value) == expected


def test_offer_model_normalizes_edition():
    assert make_offer(edition="Baldur´s Gate Extras").edition == "Baldur's Gate: Extras"


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://www.blacklotus.cz/x", True),
        ("https://blacklotus.cz/x", True),
        ("https://cdn.blacklotus.cz/x", True),
        ("http://www.blacklotus.cz/x", False),
        ("https://evil.example/x", False),
        ("https://blacklotus.cz.evil.example/x", False),
        ("https://notblacklotus.cz/x", False),
        ("//www.blacklotus.cz/x", False),
        ("/relative", False),
        ("", False),
    ],
)
def test_is_same_site(url, ok):
    assert is_same_site(url, "www.blacklotus.cz") is ok


_E01_PRINTS = frozenset({"E01", "2XM", "CMR", "CLB"})


def test_unknown_shop_code_does_not_veto_name_match():
    # Cerny rytir codes "Archenemy: Nicol Bolas" ANB; Scryfall's printing is E01.
    assert edition_matches(
        "Archenemy: Nicol Bolas", "ANB", "Archenemy: Nicol Bolas", frozenset({"E01"}), _E01_PRINTS
    )
    assert edition_matches(
        "Double Masters 2022 Ext.", "2XX", "Double Masters 2022", frozenset({"2X2"}), frozenset({"2X2", "2XM"})
    )
    assert edition_matches(
        "PD: Fire and Lightning", "PDL", "PD: Fire and Lightning", frozenset({"PD2"}), frozenset({"PD2", "E01"})
    )


def test_other_printing_code_still_vetoes_name_match():
    assert not edition_matches(
        "Commander Legends: Battle for Baldur's Gate",
        "CLB",
        "Commander Legends",
        frozenset({"CMR"}),
        frozenset({"CMR", "CLB"}),
    )


def test_wanted_code_prefix_matches():
    assert edition_matches("x", "2X2E", "Double Masters 2022", frozenset({"2X2"}), frozenset({"2X2", "2XM"}))
