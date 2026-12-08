from __future__ import annotations

import asyncio
import json
import math
import re
from typing import Any

from .. import fx
from ..filters import filter_playable
from ..http_client import get_client, host_slot
from ..models import Offer, SearchQuery
from ..normalize import normalize_condition
from .base import Deadline, DeadlineExceeded, ShopAdapter

SHOP_BASE = "https://shop.threeforonetrading.com"
SUGGEST_ENDPOINT = f"{SHOP_BASE}/search/suggest.json"
HOST = "shop.threeforonetrading.com"
SUGGEST_LIMIT = 10
MAX_DETAIL_FETCHES = 6
SINGLES_TYPE = "mtg singles"

_CONDITION_TOKENS = {"NM", "EX", "GD", "LP", "PL", "HP", "MP"}
_LANGUAGES = {
    "English",
    "German",
    "French",
    "Italian",
    "Spanish",
    "Portuguese",
    "Japanese",
    "Korean",
    "Russian",
    "Chinese",
    "Simplified Chinese",
    "Traditional Chinese",
}
_GRADED_RE = re.compile(r"\b(?:CGC|PSA|BGS|CSG|TAG|SGC)\s*\d", re.IGNORECASE)
_TRAILING_PAREN_RE = re.compile(r"\s*\([^()]*\)\s*$")


class ThreeForOneAdapter(ShopAdapter):
    shop_id = "threeforone"
    base_url = SHOP_BASE
    supports_login = False
    supports_cart = False
    supports_watchlist = False

    def __init__(self, *, eur_to_czk: float | None = None) -> None:
        self._eur_to_czk_override = eur_to_czk
        self._eur_to_czk = fx.rate_to_czk_nolive("EUR", override=eur_to_czk)

    async def search(self, query: SearchQuery) -> list[Offer]:
        deadline = Deadline()
        eur_to_czk = (
            self._eur_to_czk
            if self._eur_to_czk_override is not None
            else await fx.rate_to_czk("EUR")
        )
        client = await get_client()
        async with host_slot(HOST):
            response = await client.get(
                SUGGEST_ENDPOINT,
                params={
                    "q": query.name,
                    "resources[type]": "product",
                    "resources[limit]": str(SUGGEST_LIMIT),
                },
                headers={"Accept": "application/json"},
            )
        response.raise_for_status()
        handles = self._parse_suggest(response.text, query)[:MAX_DETAIL_FETCHES]

        async def fetch_product(handle: str) -> list[Offer]:
            async with host_slot(HOST):
                product_response = await client.get(
                    f"{SHOP_BASE}/products/{handle}.js",
                    headers={"Accept": "application/json"},
                )
            product_response.raise_for_status()
            return self._parse_product(product_response.text, query, eur_to_czk)

        # Fetches share the soft deadline; unfinished ones are dropped.
        results = await deadline.gather(fetch_product(handle) for handle in handles)
        offers = [
            offer
            for group in results
            if isinstance(group, list)
            for offer in group
        ]
        # The shop rate-limits product fetches (HTTP 429). Partial results are
        # kept, but a search where every fetch failed must surface as an error
        # instead of looking like "no offers".
        errors = [
            r for r in results if isinstance(r, BaseException) and not isinstance(r, DeadlineExceeded)
        ]
        if not offers and errors:
            raise errors[0]
        if not offers and any(isinstance(r, DeadlineExceeded) for r in results):
            # Nothing fetched in time: a timeout, not "no offers" (and not a shop fault).
            raise TimeoutError("no product detail within the soft deadline")
        return offers

    async def parse(self, html: str, query: SearchQuery) -> list[Offer]:
        return self._parse_product(html, query, self._eur_to_czk)

    def _parse_suggest(self, payload_str: str, query: SearchQuery) -> list[str]:
        """Return handles of MTG singles (not graded) matching the query."""
        try:
            payload = json.loads(payload_str)
        except (json.JSONDecodeError, TypeError):
            return []
        resources = payload.get("resources") if isinstance(payload, dict) else None
        results = resources.get("results") if isinstance(resources, dict) else None
        products = results.get("products") if isinstance(results, dict) else None
        if not isinstance(products, list):
            return []

        handles: list[str] = []
        for product in products:
            if not isinstance(product, dict):
                continue
            if str(product.get("type") or "").strip().casefold() != SINGLES_TYPE:
                continue
            if query.in_stock_only and product.get("available") is not True:
                continue
            handle = str(product.get("handle") or "").strip()
            title = " ".join(str(product.get("title") or "").split())
            if not handle or not title:
                continue
            parsed = _parse_title(title)
            if parsed is None:
                continue
            if not _matches(parsed, query, product.get("tags")):
                continue
            if handle not in handles:
                handles.append(handle)
        return handles

    def _parse_product(
        self,
        js_payload_str: str,
        query: SearchQuery,
        eur_to_czk: float,
    ) -> list[Offer]:
        try:
            product = json.loads(js_payload_str)
        except (json.JSONDecodeError, TypeError):
            return []
        if not isinstance(product, dict):
            return []
        if str(product.get("type") or "").strip().casefold() != SINGLES_TYPE:
            return []

        title = " ".join(str(product.get("title") or "").split())
        handle = str(product.get("handle") or "").strip()
        parsed = _parse_title(title)
        if parsed is None or not handle:
            return []
        tags = product.get("tags")
        if not _matches(parsed, query, tags):
            return []

        language = parsed["language"] or _language_from_tags(tags)
        variants = product.get("variants")
        if not isinstance(variants, list):
            return []

        offers: list[Offer] = []
        for variant in variants:
            if not isinstance(variant, dict):
                continue
            try:
                price_cents = float(variant.get("price"))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(price_cents) or price_cents < 0:
                continue

            stock_qty = 1 if variant.get("available") is True else 0
            if query.in_stock_only and stock_qty <= 0:
                continue

            option1 = str(variant.get("option1") or "").strip()
            option2 = str(variant.get("option2") or "").strip()
            if option2:
                # "Regular / NM": option1 finish, option2 condition.
                condition_raw = option2
                foil = "foil" in option1.casefold() or parsed["foil"]
            else:
                # "EX - 37971" (condition - sku) or "Default Title" (single copy,
                # condition lives in the product title suffix).
                first = option1.split(" - ")[0].strip()
                condition_raw = (
                    first if first.upper() in _CONDITION_TOKENS else parsed["condition"]
                )
                foil = parsed["foil"]
            variant_id = variant.get("id")
            price_eur = price_cents / 100
            offers.append(
                Offer(
                    shop="threeforone",
                    card_name=parsed["name"],
                    edition=parsed["edition"],
                    condition=normalize_condition(condition_raw),
                    language=language,
                    foil=foil,
                    price_czk=round(price_eur * eur_to_czk, 2),
                    price_native=price_eur,
                    currency="EUR",
                    stock_qty=stock_qty,
                    stock_exact=stock_qty == 0,
                    url=f"{SHOP_BASE}/products/{handle}",
                    shop_ref=str(variant_id) if variant_id is not None else None,
                )
            )
        return offers if query.include_non_playable else filter_playable(offers)


def _parse_title(title: str) -> dict[str, Any] | None:
    """Split a listing title; None for graded slabs / unusable titles.

    Seen shapes: "Name - Set", "[FOIL] Name - Set - English - NM",
    "Name - Variant (0410) - Set - English - NM", "Name - Set - German",
    "Name (Modern Frame) - Set".
    """
    if _GRADED_RE.search(title):
        return None
    foil = False
    if title.upper().startswith("[FOIL]"):
        foil = True
        title = title[6:].strip()
    parts = [part.strip() for part in title.split(" - ") if part.strip()]
    condition: str | None = None
    language: str | None = None
    if len(parts) > 1 and parts[-1].upper() in _CONDITION_TOKENS:
        condition = parts.pop().upper()
    if len(parts) > 1 and parts[-1] in _LANGUAGES:
        language = parts.pop()
    if not parts:
        return None
    name = _TRAILING_PAREN_RE.sub("", parts[0]).strip() or parts[0]
    edition = parts[-1] if len(parts) > 1 else None
    return {
        "name": name,
        "edition": edition,
        "condition": condition,
        "language": language,
        "foil": foil,
    }


def _language_from_tags(tags: Any) -> str | None:
    if not isinstance(tags, list):
        return None
    for tag in tags:
        if isinstance(tag, str) and tag in _LANGUAGES:
            return tag
    return None


def _matches(parsed: dict[str, Any], query: SearchQuery, tags: Any) -> bool:
    if isinstance(tags, list) and any(
        isinstance(tag, str) and tag.casefold() == "graded" for tag in tags
    ):
        return False
    if query.name.casefold() not in parsed["name"].casefold():
        return False
    edition_filter = (query.edition or "").casefold()
    if edition_filter and edition_filter not in (parsed["edition"] or "").casefold():
        return False
    return True
