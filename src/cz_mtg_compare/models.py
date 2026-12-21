from __future__ import annotations

import math
import unicodedata
from datetime import UTC, datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, field_validator

ShopId = Literal[
    "cernyrytir",
    "najada",
    "blacklotus",
    "tolarie",
    "rishada",
    "untap",
    "cardmarket",
    "axionnow",
    "mtgspot",
    "magiccorporation",
    "jkentertainment",
    "bazaarofmagic",
    "spellenwinkel",
    "traderonline",
    "magicmadhouse",
    "magicstore",
    "arcanainn",
    "playin",
    "threeforone",
    "faraos",
    "manaleak",
]
ALL_SHOPS: tuple[ShopId, ...] = (
    "cernyrytir",
    "najada",
    "blacklotus",
    "tolarie",
    "rishada",
    "untap",
    "cardmarket",
    "axionnow",
    "mtgspot",
    "magiccorporation",
    "jkentertainment",
    "bazaarofmagic",
    "spellenwinkel",
    "traderonline",
    "magicmadhouse",
    "magicstore",
    "arcanainn",
    "playin",
    "threeforone",
    "faraos",
    "manaleak",
)


class Condition(str, Enum):  # noqa: UP042 - keep (str, Enum): StrEnum changes str() and format() output
    NM = "NM"
    EX = "EX"
    GD = "GD"
    LP = "LP"
    PL = "PL"
    HP = "HP"
    UNKNOWN = "?"


# Longest card name a search accepts; the decklist parser and the web routes use it too.
MAX_NAME_LENGTH = 120


def clean_name(value: str) -> str:
    """A card name as every layer uses it: whitespace runs (tabs, newlines,
    no-break spaces) collapsed to one space, ends trimmed. Control characters
    (Unicode category Cc) are refused. May return an empty string."""
    value = " ".join(value.split())
    if any(unicodedata.category(ch) == "Cc" for ch in value):
        raise ValueError("name must not contain control characters")
    return value


class SearchQuery(BaseModel):
    name: str = Field(min_length=1, max_length=MAX_NAME_LENGTH)
    edition: str | None = Field(default=None, max_length=120)
    in_stock_only: bool = True
    # Display-only products (Art Series, oversized, helper cards) are filtered
    # out by default because they aren't legal in constructed formats. Set
    # this to True for collectors who explicitly want them.
    include_non_playable: bool = False

    @field_validator("name")
    @classmethod
    def trim_name(cls, value: str) -> str:
        value = clean_name(value)
        if not value:
            raise ValueError("name must contain non-whitespace characters")
        return value

    @field_validator("edition")
    @classmethod
    def trim_edition(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None


class Offer(BaseModel):
    shop: ShopId
    card_name: str
    edition: str | None = None
    set_code: str | None = None
    condition: Condition = Condition.UNKNOWN
    language: str | None = None
    foil: bool = False
    price_czk: float
    price_native: float | None = None
    currency: str = "CZK"
    stock_qty: int = 0
    # False when the shop does not state a quantity and the adapter invented one (e.g. 1 for
    # "in stock"). stock_qty > 0 still means in stock.
    stock_exact: bool = True
    url: str
    # Opaque per-shop identifier used by account features (add_to_cart, watchlist).
    # Populated by adapters that capture it during search; remains None otherwise.
    shop_ref: str | None = None
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("price_czk")
    @classmethod
    def round_price(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("price_czk must be finite")
        return round(float(value), 2)

    @field_validator("language")
    @classmethod
    def normalize_language_field(cls, value: str | None) -> str | None:
        from .normalize import normalize_language

        return normalize_language(value)

    @field_validator("edition")
    @classmethod
    def normalize_edition_field(cls, value: str | None) -> str | None:
        from .normalize import normalize_edition

        return normalize_edition(value)


class ShopStatus(BaseModel):
    shop: ShopId
    ok: bool
    last_error: str | None = None
    last_offer_count: int | None = None


class SearchError(BaseModel):
    """Safe, stable error data intended for API consumers."""

    code: Literal["timeout", "adapter_error", "unavailable"]
    message: str


class ShopSearchResult(BaseModel):
    shop: ShopId
    status: Literal["success", "error"]
    offer_count: int
    duration_ms: int
    error: SearchError | None = None


class SearchResult(BaseModel):
    query: SearchQuery
    # The name as the caller typed it; ``query.name`` is the name sent to shops
    # (the Scryfall-confirmed one when the typed name was resolved).
    requested_name: str | None = None
    status: Literal["success", "partial", "no_results", "failed", "no_shops"]
    offers: list[Offer]
    shops: list[ShopSearchResult]
    duration_ms: int
