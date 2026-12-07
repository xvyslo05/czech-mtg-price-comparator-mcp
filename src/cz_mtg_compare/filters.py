from __future__ import annotations

import re

from .models import Offer

# Patterns that mark an offer as a *display-only* product — Art Series cards,
# oversized cards, helper/tip/checklist cards. None of these are legal in
# constructed Magic formats, so by default we exclude them from search results
# and the decklist optimizer. Pass `include_non_playable=True` on SearchQuery
# to keep them.
_NON_PLAYABLE_PATTERNS = [
    re.compile(r"\bart\s+series\b", re.IGNORECASE),
    re.compile(r"\bart\s+card\b", re.IGNORECASE),
    re.compile(r"\boversized\b", re.IGNORECASE),
    re.compile(r"\bhelper\s+card\b", re.IGNORECASE),
    re.compile(r"\btip\s+card\b", re.IGNORECASE),
    re.compile(r"\bchecklist\s+card\b", re.IGNORECASE),
    re.compile(r"\bspindown\b", re.IGNORECASE),
]


def is_non_playable(offer: Offer) -> bool:
    """True if the offer is a display-only product (Art Series, oversized, ...)."""
    haystacks = [offer.card_name or "", offer.edition or ""]
    return any(p.search(h) for h in haystacks for p in _NON_PLAYABLE_PATTERNS)


def filter_playable(offers: list[Offer]) -> list[Offer]:
    return [o for o in offers if not is_non_playable(o)]


# Printings that are not legal in tournaments (gold border, collector sets).
# The optimizer never buys them; single-card compare/search still lists them.
# "Commander: ...: Collector's Edition" (TRC, MSC) is a normal legal card, hence
# the whole-string anchor on the plain "Collectors' Edition" pattern.
_ILLEGAL_EDITION_FULL = [
    re.compile(r"^(international\s+)?collector(?:s['’]?|['’]s)?\s+edition$", re.IGNORECASE),
    re.compile(r"^30th\s+anniversary\s+edition$", re.IGNORECASE),
]
# "world championship deck" also covers "... decks"; the legal black-bordered
# "World Championship Promos" must stay eligible.
_ILLEGAL_EDITION_PARTS = ("world championship deck", "pro tour collector set")
_ILLEGAL_SET_CODES = frozenset(
    {"CED", "CEI", "30A", "PTC", "WC97", "WC98", "WC99", "WC00", "WC01", "WC02", "WC03", "WC04", "WCD"}
)


def is_tournament_illegal(offer: Offer) -> bool:
    """True for World Championship Decks, Collectors' Edition, International
    Collectors' Edition, 30th Anniversary Edition and Pro Tour Collector Set."""
    edition = (offer.edition or "").strip()
    folded = edition.casefold()
    return (
        any(p.match(edition) for p in _ILLEGAL_EDITION_FULL)
        or any(part in folded for part in _ILLEGAL_EDITION_PARTS)
        or (offer.set_code or "").strip().upper() in _ILLEGAL_SET_CODES
        or "(world championship deck)" in (offer.card_name or "").casefold()
    )
