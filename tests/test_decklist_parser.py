from __future__ import annotations

import pytest

from cz_mtg_compare.decklist import (
    MAX_TOTAL_CARDS,
    DeckSection,
    parse_decklist,
)


def test_parses_basic_arena_format():
    result = parse_decklist(
        """
        4 Lightning Bolt
        4 Counterspell
        2 Sol Ring
        """
    )
    assert result.total_cards == 10
    assert {e.name for e in result.entries} == {"Lightning Bolt", "Counterspell", "Sol Ring"}
    assert all(e.section == DeckSection.MAIN for e in result.entries)


def test_strips_arena_set_collector_and_foil_annotations():
    result = parse_decklist(
        """
        1 Sol Ring (CMR) 263
        1 Lightning Bolt (M11) 149 *F*
        """
    )
    names = [e.name for e in result.entries]
    assert names == ["Sol Ring", "Lightning Bolt"]


def test_handles_x_suffix():
    result = parse_decklist("4x Lightning Bolt\n2x Sol Ring\n")
    assert result.total_cards == 6
    assert [e.quantity for e in result.entries] == [4, 2]


def test_section_headers_change_section():
    result = parse_decklist(
        """
        Deck
        4 Lightning Bolt

        Sideboard:
        1 Negate

        Commander
        1 Atraxa
        """
    )
    by_section = {(e.name): e.section for e in result.entries}
    assert by_section["Lightning Bolt"] == DeckSection.MAIN
    assert by_section["Negate"] == DeckSection.SIDEBOARD
    assert by_section["Atraxa"] == DeckSection.COMMANDER


def test_skips_comments_and_blank_lines():
    result = parse_decklist(
        """
        // burn package
        4 Lightning Bolt

        # mana
        2 Mountain
        """
    )
    assert result.total_cards == 6


def test_collects_errors_for_garbage_lines():
    result = parse_decklist(
        """
        4 Lightning Bolt
        (CMR) 263
        2 Counterspell
        """
    )
    assert result.total_cards == 6
    assert len(result.errors) == 1
    assert "(CMR) 263" in result.errors[0]


def test_unique_names_dedupes_case_insensitive():
    result = parse_decklist("4 Lightning Bolt\n2 lightning bolt\n")
    assert result.unique_names == ["lightning bolt"]
    assert result.total_cards == 6


def test_rejects_oversized_decklist():
    big = "\n".join(f"1 Card{i}" for i in range(MAX_TOTAL_CARDS + 1))
    with pytest.raises(ValueError, match="exceeds"):
        parse_decklist(big)


def test_at_limit_is_allowed():
    body = "\n".join(f"1 Card{i}" for i in range(MAX_TOTAL_CARDS))
    result = parse_decklist(body)
    assert result.total_cards == MAX_TOTAL_CARDS


def test_handles_crlf_line_endings():
    result = parse_decklist("4 Lightning Bolt\r\n2 Sol Ring\r\n")
    assert result.total_cards == 6
    assert {e.name for e in result.entries} == {"Lightning Bolt", "Sol Ring"}


def test_empty_input_yields_empty_result():
    result = parse_decklist("")
    assert result.total_cards == 0
    assert result.entries == []
    assert result.errors == []


def test_only_blank_and_comment_lines_yields_empty_result():
    result = parse_decklist("\n\n// header\n# also a comment\n   \n")
    assert result.total_cards == 0
    assert result.entries == []


def test_quantity_zero_is_recorded_as_error_not_silently_dropped():
    result = parse_decklist("0 Lightning Bolt\n4 Counterspell\n")
    assert result.total_cards == 4  # only Counterspell counts
    assert result.errors  # qty=0 should be flagged
    assert any("Lightning Bolt" in e for e in result.errors)


def test_handles_real_commander_deck_fixture(fixtures_dir):
    text = (fixtures_dir / "krenko_commander_100.txt").read_text()
    result = parse_decklist(text)
    assert result.total_cards == 100
    assert result.errors == []
    # Names with apostrophes, commas, hyphens, '//' must all parse cleanly.
    names = {e.name for e in result.entries}
    for tricky in [
        "Krenko, Mob Boss",
        "Inventors' Fair",
        "Siege-Gang Commander",
        "Sting, the Glinting Dagger",
        "Muxus, Goblin Grandee",
    ]:
        assert tricky in names, f"failed to parse {tricky!r}"


def test_section_headers_with_and_without_colons():
    result = parse_decklist(
        "Deck\n4 Lightning Bolt\n"
        "Sideboard:\n1 Negate\n"
    )
    by_name = {e.name: e for e in result.entries}
    from cz_mtg_compare.decklist import DeckSection
    assert by_name["Lightning Bolt"].section == DeckSection.MAIN
    assert by_name["Negate"].section == DeckSection.SIDEBOARD


def _pairs(text):
    return [(e.quantity, e.name) for e in parse_decklist(text).entries]


def test_multiple_items_per_line_example():
    result = parse_decklist("5 Sol Ring, 2krát Sylvan Library, 25x Lightning Bolt")
    assert _pairs("5 Sol Ring, 2krát Sylvan Library, 25x Lightning Bolt") == [
        (5, "Sol Ring"), (2, "Sylvan Library"), (25, "Lightning Bolt")]
    assert result.total_cards == 32 and result.errors == []


def test_semicolon_separator_and_mixed_lines():
    assert _pairs("2 Sol Ring; 3 Counterspell\n1 Island") == [
        (2, "Sol Ring"), (3, "Counterspell"), (1, "Island")]
    assert _pairs("Sol Ring;; Island;") == [(1, "Sol Ring"), (1, "Island")]


@pytest.mark.parametrize("prefix", ["5", "5x", "5 x", "5×", "5 ×", "5ks", "5 ks", "5krát", "5 krát",
                                    "5X", "5 KS", "5KRÁT", "5 Krát"])
def test_quantity_forms(prefix):
    assert _pairs(f"{prefix} Sol Ring") == [(5, "Sol Ring")]


def test_item_without_quantity_counts_one():
    assert _pairs("Sol Ring") == [(1, "Sol Ring")]
    assert _pairs("Sol Ring; 2 Island") == [(1, "Sol Ring"), (2, "Island")]


def test_comma_inside_card_names_is_kept():
    assert _pairs("Jace, the Mind Sculptor") == [(1, "Jace, the Mind Sculptor")]
    assert _pairs("2 Jace, the Mind Sculptor, 1 Sol Ring") == [
        (2, "Jace, the Mind Sculptor"), (1, "Sol Ring")]
    assert _pairs("Borrowing 100,000 Arrows") == [(1, "Borrowing 100,000 Arrows")]
    assert _pairs("1 Borrowing 100,000 Arrows, 2 Island") == [
        (1, "Borrowing 100,000 Arrows"), (2, "Island")]


def test_name_starting_with_x_is_not_a_multiplier():
    assert _pairs("5 Xenagos, God of Revels") == [(5, "Xenagos, God of Revels")]


def test_annotations_and_sections_still_work_with_multiple_items():
    result = parse_decklist("Sideboard\n1 Sol Ring (CMR) 263 *F*; 2 Island (M11) 1")
    assert [(e.quantity, e.name, e.section.value) for e in result.entries] == [
        (1, "Sol Ring", "sideboard"), (2, "Island", "sideboard")]


def test_total_limit_still_applies_across_items():
    with pytest.raises(ValueError):
        parse_decklist("600 Island, 401 Swamp")


@pytest.mark.parametrize("item", ["Lightning Bolt x4", "Lightning Bolt X4", "Lightning Bolt ×4",
                                  "Lightning Bolt x 4", "Lightning Bolt 4x", "Lightning Bolt 4 ×"])
def test_trailing_quantity_forms(item):
    assert _pairs(item) == [(4, "Lightning Bolt")]


def test_trailing_quantity_only_without_leading_quantity():
    assert _pairs("2 Lightning Bolt x4") == [(2, "Lightning Bolt x4")]


def test_bare_trailing_number_is_not_a_quantity():
    assert _pairs("Lightning Bolt 4") == [(1, "Lightning Bolt 4")]
    assert _pairs("Borrowing 100,000 Arrows") == [(1, "Borrowing 100,000 Arrows")]


def test_trailing_quantity_in_multi_item_line():
    assert _pairs("Sol Ring x2; Island 3x") == [(2, "Sol Ring"), (3, "Island")]


def test_sb_prefix_marks_sideboard_item():
    result = parse_decklist("4 Lightning Bolt\nSB: 2 Negate\nsb:1 Duress\nSB : Island x3")
    assert [(e.quantity, e.name, e.section.value) for e in result.entries] == [
        (4, "Lightning Bolt", "main"), (2, "Negate", "sideboard"),
        (1, "Duress", "sideboard"), (3, "Island", "sideboard")]


def test_sb_prefix_does_not_switch_section_for_later_lines():
    result = parse_decklist("SB: 1 Negate\n1 Island")
    assert [e.section.value for e in result.entries] == ["sideboard", "main"]


def test_bare_sb_header_still_a_section():
    result = parse_decklist("SB:\n1 Negate")
    assert [e.section.value for e in result.entries] == ["sideboard"]


def test_comma_after_trailing_quantity_splits_items():
    assert _pairs("Sol Ring x2, Lightning Bolt x3") == [(2, "Sol Ring"), (3, "Lightning Bolt")]
    assert _pairs("Sol Ring 2x, Island x1, Swamp x4") == [(2, "Sol Ring"), (1, "Island"), (4, "Swamp")]
    assert _pairs("Jace, the Mind Sculptor x2") == [(2, "Jace, the Mind Sculptor")]


def test_trailing_quantity_after_set_annotation_is_not_read():
    assert _pairs("Lightning Bolt (M10) x4") == [(1, "Lightning Bolt")]
