"""Strict card-name matching for offers (pure functions, no I/O).

Shop searches are substring/fuzzy, so adapters return other cards whose name
merely contains the query. ``offer_matches`` keeps an offer only when its name,
after stripping shop decorations, equals a known name of the searched card.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

_QUOTES = str.maketrans({"‘": "'", "’": "'", "ʼ": "'", "`": "'"})
_DASHES = str.maketrans({"‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-"})
_LIGATURES = str.maketrans({"æ": "ae", "œ": "oe"})
_FACE_SEP_RE = re.compile(r"\s*/{1,2}\s*")
_GROUP_RE = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
_TAIL_RE = re.compile(r"\s(?:-|\|)\s.*$")


def normalize_name(name: str) -> str:
    """Casefold, fold Æ/Œ ligatures, strip diacritics, unify quotes/dashes, collapse whitespace."""
    text = unicodedata.normalize("NFKD", name.casefold().translate(_LIGATURES))
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.translate(_QUOTES).translate(_DASHES)
    text = _FACE_SEP_RE.sub(" // ", text)
    return " ".join(text.split())


def strip_decorations(normalized: str) -> str:
    """Drop (...) / [...] groups anywhere and a trailing " - ..." / " | ..." tail."""
    text = normalized
    while (stripped := _GROUP_RE.sub(" ", text)) != text:
        text = stripped
    text = _TAIL_RE.sub("", " ".join(text.split()))
    return " ".join(text.split())


def offer_matches(offer_name: str, targets: Iterable[str]) -> bool:
    """True when ``offer_name`` equals a target, raw first, then undecorated."""
    wanted = {normalize_name(t) for t in targets}
    wanted.discard("")
    raw = normalize_name(offer_name)
    return raw in wanted or strip_decorations(raw) in wanted
