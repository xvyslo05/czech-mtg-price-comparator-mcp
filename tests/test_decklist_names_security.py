"""Parser hardening (long lines, ReDoS), Arena/Archidekt sections and tags."""
from __future__ import annotations

import contextlib
import time

import pytest

from cz_mtg_compare.decklist import DecklistError, DeckSection, parse_decklist


def _timed(text: str) -> float:
    start = time.perf_counter()
    with contextlib.suppress(DecklistError):
        parse_decklist(text)
    return time.perf_counter() - start


def test_whitespace_run_is_fast():
    assert _timed("a" + " " * 5000 + "x") < 0.5


def test_many_commas_is_fast():
    assert _timed("a, " * 4000 + "b") < 0.5


def test_huge_line_is_fast_and_reported():
    text = "a" + " " * 100_000 + "x" * 10
    assert _timed(text) < 0.5
    res = parse_decklist("x" * 100_000)
    assert res.entries == []
    assert res.errors == ["line 1: line too long"]


def test_many_lines_are_fast():
    assert _timed("\n".join(f"1 Card {i}" for i in range(20_000))) < 2.0


def test_line_limit_applies_after_collapsing():
    res = parse_decklist("1" + " " * 500 + "Sol Ring")
    assert [(e.quantity, e.name) for e in res.entries] == [(1, "Sol Ring")]


def test_cap_error_is_decklist_error():
    with pytest.raises(DecklistError):
        parse_decklist("2000 Island")


def test_arena_export_with_about_and_companion():
    text = (
        "About\nName Izzet Tempo\n\nCompanion\n1 Jegantha, the Wellspring\n\n"
        "Deck\n4 Lightning Bolt (2X2) 117\n\nSideboard\n2 Negate (M20) 69"
    )
    res = parse_decklist(text)
    assert res.errors == []
    assert [(e.name, e.quantity, e.section) for e in res.entries] == [
        ("Jegantha, the Wellspring", 1, DeckSection.SIDEBOARD),
        ("Lightning Bolt", 4, DeckSection.MAIN),
        ("Negate", 2, DeckSection.SIDEBOARD),
    ]


def test_about_header_variants_skip_lines():
    res = parse_decklist("ABOUT:\nName Foo\nDeck\n1 Sol Ring")
    assert [e.name for e in res.entries] == ["Sol Ring"] and res.errors == []


@pytest.mark.parametrize(
    ("line", "name", "qty"),
    [
        ("1x Counterspell [Interaction] ^Have,#37d67a^", "Counterspell", 1),
        ("2 Brainstorm #!Cantrip", "Brainstorm", 2),
        ("1x Swords to Plowshares [Removal]", "Swords to Plowshares", 1),
        ("1 Sol Ring (CMR) 472 *F* #ramp", "Sol Ring", 1),
        ("1 Sol Ring (C21) 263 [Ramp]", "Sol Ring", 1),
        ("2 Brainstorm (STA) 13 #!Cantrip", "Brainstorm", 2),
    ],
)
def test_trailing_tags_are_stripped(line, name, qty):
    res = parse_decklist(line)
    assert res.errors == []
    assert [(e.name, e.quantity) for e in res.entries] == [(name, qty)]
