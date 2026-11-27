"""Request schemas for the HTTP layer. Response shapes reuse the core
pydantic models (Offer, ShopStatus, DecklistOptimization) directly.
"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from ..models import ShopId
from ..optimizer import Strategy


class OptimizeDecklistRequest(BaseModel):
    decklist: str = Field(min_length=1)
    in_stock_only: bool = True
    include_non_playable: bool = False
    shops: list[ShopId] | None = None
    exclude_shops: list[ShopId] | None = None
    strategy: Strategy = "cheapest"


class AutocompleteResponse(BaseModel):
    suggestions: list[str] = Field(default_factory=list, max_length=10)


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
