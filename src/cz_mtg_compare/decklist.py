from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from pydantic import BaseModel

from .models import MAX_NAME_LENGTH

MAX_TOTAL_CARDS = 1000  # Generous sanity cap; the per-plan distinct-card cap bounds the cost.
MAX_LINE_LENGTH = 300  # After whitespace collapsing; longer lines are reported, not matched.


class DecklistError(ValueError):
    """User-facing decklist problem; its message is safe to show to the caller."""

# Each item is `[<qty>[x| x|×|ks|krát]] <name>`; no quantity means 1. Set/collector
# hints in parens are stripped because they vary by source — we only
# canonicalize on name.
#
#   "4 Lightning Bolt"
#   "4x Lightning Bolt"
#   "2krát Sylvan Library"
#   "Sol Ring"
#   "1 Sol Ring (CMR) 263"
#   "1 Lightning Bolt (M11) 149 *F*"
_LINE_RE = re.compile(
    r"""
    ^\s*
    (?:
        (?P<qty>\d+)
        (?:\s*(?i:x|ks|krát)\s+|\s*×\s*|\s+)   # separator, optional multiplier word
    )?
    (?P<name>[^(*\n]+?)         # name, stops at '(' or '*' or end of line
    \s*
    (?:\([^)]*\)[^*]*)?         # optional set/collector chunk
    (?:\*[^*]*\*)?              # optional *F* foil marker (Arena export)
    \s*$
    """,
    re.VERBOSE,
)

# One line may hold several items: split on `;` or on a comma followed by
# whitespace and a digit (so `Jace, the Mind Sculptor` and
# `Borrowing 100,000 Arrows` stay one name).
_ITEM_SPLIT_RE = re.compile(r";|,\s+(?=\d)")

# `SB: 2 Negate` marks one item as a sideboard entry.
_SB_PREFIX_RE = re.compile(r"^\s*sb\s*:\s*", re.IGNORECASE)

# Quantity after the name, only when the item has none in front:
# `Lightning Bolt x4`, `Lightning Bolt ×4`, `Lightning Bolt 4x`. A bare
# trailing number is part of the name.
_TRAILING_QTY_RE = re.compile(r"\s+(?:[xX×]\s*(\d{1,4})|(\d{1,4})\s*[xX×])$")

_COMMA_RE = re.compile(r",\s+")

# Trailing tags added by Archidekt / Moxfield exports: `[Category]`, `^Tag,#hex^`
# and whitespace-preceded `#word` / `#!word`. Stripped repeatedly from the end.
_TAG_RE = re.compile(r"\s+(?:\[[^\]]*\]|\^[^^]*\^|#\S*)$")


def _strip_tags(item: str) -> str:
    item = item.rstrip()
    while (m := _TAG_RE.search(item)) is not None:
        item = item[: m.start()].rstrip()
    return item


def _split_items(line: str) -> list[str]:
    """Split a line into items: on `;` and `, <digit>`, and also on every
    `, ` that directly follows a trailing quantity (`Sol Ring x2, Bolt x3`)."""
    items: list[str] = []
    for piece in _ITEM_SPLIT_RE.split(line):
        start = 0
        for m in _COMMA_RE.finditer(piece):
            if _TRAILING_QTY_RE.search(piece[start : m.start()]):
                items.append(piece[start : m.start()])
                start = m.end()
        items.append(piece[start:])
    return [item for item in items if item.strip()]


class DeckSection(str, Enum):
    MAIN = "main"
    SIDEBOARD = "sideboard"
    MAYBEBOARD = "maybeboard"
    COMMANDER = "commander"


_SECTION_KEYWORDS: dict[str, DeckSection] = {
    "deck": DeckSection.MAIN,
    "main": DeckSection.MAIN,
    "mainboard": DeckSection.MAIN,
    "main deck": DeckSection.MAIN,
    "sideboard": DeckSection.SIDEBOARD,
    "side": DeckSection.SIDEBOARD,
    "sb": DeckSection.SIDEBOARD,
    "maybeboard": DeckSection.MAYBEBOARD,
    "maybe": DeckSection.MAYBEBOARD,
    "commander": DeckSection.COMMANDER,
    "commanders": DeckSection.COMMANDER,
    "companion": DeckSection.SIDEBOARD,
}

# Arena export header: `About` / `Name <deck name>`. Its lines are not cards.
_ABOUT_HEADER = "about"


class DecklistEntry(BaseModel):
    quantity: int
    name: str
    section: DeckSection = DeckSection.MAIN
    raw_line: str


@dataclass
class ParseError:
    line_no: int
    line: str
    reason: str


class DecklistParseResult(BaseModel):
    entries: list[DecklistEntry]
    errors: list[str] = []
    total_cards: int

    @property
    def unique_names(self) -> list[str]:
        seen: dict[str, None] = {}
        for e in self.entries:
            seen.setdefault(e.name.lower(), None)
        return list(seen.keys())


def parse_decklist(text: str) -> DecklistParseResult:
    """Parse Arena/MTGO-style decklist text. Tolerant of comments, blank lines,
    section headers (Deck / Sideboard / Maybeboard / Commander), and Arena-style
    set + collector + foil annotations. Also accepts several items per line
    (`;` or `, <digit>` separated), `5x` / `5 x` / `5×` / `5ks` / `5krát`
    quantities (case-insensitive), a trailing `x4` / `×4` / `4x` quantity, an
    `SB:` prefix for sideboard items, and items without a quantity (count 1).

    Raises DecklistError if the parsed total exceeds MAX_TOTAL_CARDS.
    """
    entries: list[DecklistEntry] = []
    errors: list[str] = []
    section = DeckSection.MAIN
    in_about = False
    total = 0

    for i, raw in enumerate(text.splitlines(), start=1):
        line = " ".join(raw.split())
        if not line:
            continue
        if line.startswith("//") or line.startswith("#"):
            continue
        if len(line) > MAX_LINE_LENGTH:
            errors.append(f"line {i}: line too long")
            continue

        # Section header? Match if the whole line (sans trailing colon) is a known keyword.
        header = line.rstrip(":").strip().lower()
        if header == _ABOUT_HEADER:
            in_about = True
            continue
        if header in _SECTION_KEYWORDS:
            section = _SECTION_KEYWORDS[header]
            in_about = False
            continue
        if in_about:
            continue

        items = _split_items(line)
        for item in items:
            shown = line if len(items) == 1 else item.strip()
            item_section = section
            if sb := _SB_PREFIX_RE.match(item):
                item = item[sb.end():]
                item_section = DeckSection.SIDEBOARD
            m = _LINE_RE.match(_strip_tags(item))
            if not m:
                errors.append(f"line {i}: could not parse {shown!r}")
                continue

            qty = int(m.group("qty")) if m.group("qty") is not None else 1
            name = " ".join(m.group("name").split())  # collapse whitespace
            if m.group("qty") is None and (t := _TRAILING_QTY_RE.search(name)):
                qty = int(t.group(1) or t.group(2))
                name = name[: t.start()]
            if qty <= 0 or not name or name.isdigit():
                errors.append(f"line {i}: invalid entry {shown!r}")
                continue
            if len(name) > MAX_NAME_LENGTH:
                errors.append(f"line {i}: name too long")
                continue

            total += qty
            entries.append(DecklistEntry(quantity=qty, name=name, section=item_section, raw_line=shown))

    if total > MAX_TOTAL_CARDS:
        raise DecklistError(
            f"decklist has {total} cards, exceeds the {MAX_TOTAL_CARDS}-card limit"
        )

    return DecklistParseResult(entries=entries, errors=errors, total_cards=total)
