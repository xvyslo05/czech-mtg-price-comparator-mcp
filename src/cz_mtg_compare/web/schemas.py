"""Request schemas for the HTTP layer. Response shapes reuse the core
pydantic models (Offer, ShopStatus, DecklistOptimization) directly.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from ..models import SearchResult, ShopId
from ..optimizer import Strategy
from ..scryfall import CardPrint


MAX_DECKLIST_LENGTH = 100_000


class OptimizeDecklistRequest(BaseModel):
    decklist: str = Field(min_length=1, max_length=MAX_DECKLIST_LENGTH)
    in_stock_only: bool = True
    include_non_playable: bool = False
    shops: list[ShopId] | None = None
    exclude_shops: list[ShopId] | None = None
    strategy: Strategy = "cheapest"
    # Worst acceptable condition (NM best, HP worst); offers below it and
    # offers of unknown condition are ignored. None = any condition.
    min_condition: Literal["NM", "EX", "GD", "LP", "PL", "HP"] | None = None


class DecklistCheckRequest(BaseModel):
    decklist: str = Field(min_length=1, max_length=MAX_DECKLIST_LENGTH)


class DecklistCheckEntry(BaseModel):
    name: str  # as typed (first spelling of a merged card)
    count: int
    status: Literal["ok", "suggestion", "unknown"]
    card: str | None = None  # canonical Scryfall name; None when unknown
    # Suggestions only: True for a typo fix or legend shorthand (safe to pre-select).
    confident: bool | None = None


class DecklistCheckResponse(BaseModel):
    entries: list[DecklistCheckEntry]
    unparsed: list[str] = Field(default_factory=list)


class AutocompleteResponse(BaseModel):
    suggestions: list[str] = Field(default_factory=list, max_length=10)


class PrintsResponse(BaseModel):
    prints: list[CardPrint] = Field(default_factory=list)


class CompareCardRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    edition: str | None = Field(default=None, max_length=120)
    in_stock_only: bool = True
    include_non_playable: bool = False
    # None means all configured shops; [] deliberately means no shops.
    shops: list[ShopId] | None = None
    exclude_shops: list[ShopId] | None = None

    @field_validator("name")
    @classmethod
    def trim_name(cls, value: str) -> str:
        value = value.strip()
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


class QuotaStatus(BaseModel):
    """Daily card-search allowance of the caller (kind ``card``)."""

    plan: str
    authenticated: bool
    email_verified: bool | None
    limit: int | None
    used: int
    remaining: int | None
    resets_at: datetime
    # Allowed shop ids of the caller's plan; None = all shops.
    shops: list[str] | None = None


class CompareQuota(QuotaStatus):
    charged: bool


class CompareResponse(SearchResult):
    """Web-layer compare result: the core ``SearchResult`` plus the quota
    state after this request (``null`` when quota is disabled)."""

    quota: CompareQuota | None = None
