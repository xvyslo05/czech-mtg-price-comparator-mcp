"""Edition matching across shops.

Every shop words the same set differently ("Revised", "Revised Edition",
"Revised - 3th Edition", "Strixhaven: Mystical Archive"), while the web edition
picker sends Scryfall's set name. The service therefore searches shops without
an edition and keeps the matching offers with :func:`edition_matches`.
"""

from __future__ import annotations

import re
import unicodedata

_ORDINALS = {
    "first": "1st",
    "second": "2nd",
    "third": "3rd",
    "fourth": "4th",
    "fifth": "5th",
    "sixth": "6th",
    "seventh": "7th",
    "eighth": "8th",
    "ninth": "9th",
    "tenth": "10th",
    "3th": "3rd",  # Play-in: "Revised - 3th Edition"
    "revised": "3rd",  # Third Edition is "Revised" to most shops
}
_DROPPED = frozenset({"edition", "the", "magic", "mtg"})
_TOKEN_RE = re.compile(r"[^\W_]+")


def edition_tokens(text: str | None) -> tuple[str, ...]:
    """Comparable tokens of an edition text: accents folded, punctuation and
    apostrophes read as spaces, ``&`` as "and", ordinal words as numbers,
    filler words ("edition", "the", ...) dropped."""
    if not text:
        return ()
    folded = unicodedata.normalize("NFKD", text.casefold())
    folded = "".join(c for c in folded if not unicodedata.combining(c)).replace("&", " and ")
    tokens = (_ORDINALS.get(t, t) for t in _TOKEN_RE.findall(folded))
    return tuple(t for t in tokens if t not in _DROPPED)


def _contains_run(haystack: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    n = len(needle)
    return any(haystack[i : i + n] == needle for i in range(len(haystack) - n + 1))


def edition_matches(
    offer_edition: str | None,
    offer_set_code: str | None,
    wanted: str,
    wanted_codes: frozenset[str] = frozenset(),
) -> bool:
    """Whether an offer belongs to the wanted edition.

    True when the offer's set code equals ``wanted`` or one of ``wanted_codes``
    (case-insensitive), or the normalized wanted tokens appear as a contiguous
    run in the offer's normalized edition tokens. When the wanted printing's
    codes are known and the offer has a set code, the code decides: a shop's
    extras code (``2X2E``) still matches its base set (``2X2``), but an offer
    coded for another set does not ("Commander Legends" is not CLB).
    """
    codes = {c.casefold() for c in wanted_codes}
    if offer_set_code:
        code = offer_set_code.strip().casefold()
        if code and (code == wanted.strip().casefold() or code in codes):
            return True
        if code and codes:
            return any(len(c) >= 3 and code.startswith(c) for c in codes)
    needle = edition_tokens(wanted)
    return bool(needle) and _contains_run(edition_tokens(offer_edition), needle)
