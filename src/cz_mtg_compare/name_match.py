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


# "Token" in the languages shops list tokens in (compared after normalize_name,
# so diacritics are gone: Žeton -> zeton).
_TOKEN_WORD_RE = re.compile(r"\b(?:token|spielstein|jeton|gettone|ficha|zeton)\b")
# Back faces of double-faced token listings ("Ragavan // Treasure"). Such a
# listing is dropped when its front face is the typed name of an unresolved card.
_TOKEN_BACK_FACES = frozenset(
    {"treasure", "schatz", "clue", "food", "blood", "map", "powerstone", "incubator", "walker"}
)
_FACE_SPLIT = " // "
_PUNCT_RE = re.compile(r"[^\w\s/]")


def _squash(name: str) -> str:
    """Name without punctuation ("jace, the mind sculptor" -> "jace the mind sculptor")."""
    return " ".join(_PUNCT_RE.sub("", name).split())


def _forms(name: str) -> set[str]:
    return {name, _squash(name)}


def unresolved_match_kind(offer_name: str, typed: str, *, allow_token_names: bool = False) -> str | None:
    """How an offer name matches a typed name Scryfall did not resolve to a game card.

    ``"exact"``: the name (or its front face, never a back face) equals the typed
    name, ignoring decorations and punctuation; for a typed "A // B" the listing
    "A" counts too. ``"shorthand"``: the name starts with the typed name followed
    by "," (``Ragavan`` for ``Ragavan, Nimble Pilferer``). ``None``: no match;
    token products never match (the word "token" in several languages, or a
    back face from ``_TOKEN_BACK_FACES`` behind the typed front face). With
    ``allow_token_names`` (a single-card search) the word "token" is accepted
    when the typed name itself contains it ("Goblin Token").
    """
    wanted = normalize_name(typed)
    if not wanted:
        return None
    raw = normalize_name(offer_name)
    if _TOKEN_WORD_RE.search(raw) and not (allow_token_names and _TOKEN_WORD_RE.search(wanted)):
        return None
    typed_names = {wanted, strip_decorations(wanted)} - {""}
    typed_full: set[str] = set()
    typed_front: set[str] = set()
    for t in typed_names:
        typed_full |= _forms(t)
        if _FACE_SPLIT in t:
            typed_front |= _forms(t.split(_FACE_SPLIT)[0])
    for name in (raw, strip_decorations(raw)):
        front, _, back = name.partition(_FACE_SPLIT)
        if back and _forms(front) & typed_full and back in _TOKEN_BACK_FACES:
            return None
    for name in (raw, strip_decorations(raw)):
        if _forms(name) & (typed_full | typed_front) or _forms(name.split(_FACE_SPLIT)[0]) & typed_full:
            return "exact"
    for name in (raw, strip_decorations(raw)):
        if any(name.startswith(t + ",") for t in typed_names):
            return "shorthand"
    return None


def unresolved_offer_matches(offer_name: str, typed: str, *, allow_token_names: bool = False) -> bool:
    return unresolved_match_kind(offer_name, typed, allow_token_names=allow_token_names) is not None
