from __future__ import annotations

import json
import math
import re

from selectolax.parser import HTMLParser

from .. import fx
from ..filters import filter_playable
from ..http_client import get_client, host_slot
from ..models import Condition, Offer, SearchQuery
from .base import ShopAdapter

SHOP_BASE = "https://arcanainn.ro"
SUGGEST_ENDPOINT = f"{SHOP_BASE}/search/suggest.json"
# Shopify predictive search caps results at 10 per request.
MAX_RESULTS = 10
# CNB quoted 4.577 CZK/RON on 2026-11-26. Used only when CNB data lacks RON.
DEFAULT_RON_TO_CZK = 4.6

_TITLE_RE = re.compile(r"^(.*?)\s+\d+[A-Za-z]?(?:\s+Foil)?\s*$")


def _resolve_static_ron(rate: float) -> float:
    # fx.py returns 1.0 for currencies it does not know; never trust that for RON.
    return DEFAULT_RON_TO_CZK if rate == 1.0 else rate


class ArcanaInnAdapter(ShopAdapter):
    shop_id = "arcanainn"
    base_url = SHOP_BASE
    supports_login = False
    supports_cart = False
    supports_watchlist = False

    def __init__(self, *, ron_to_czk: float | None = None) -> None:
        self._ron_to_czk_override = ron_to_czk
        self._ron_to_czk = _resolve_static_ron(
            fx.rate_to_czk_nolive("RON", override=ron_to_czk)
        )

    async def search(self, query: SearchQuery) -> list[Offer]:
        ron_to_czk = (
            self._ron_to_czk
            if self._ron_to_czk_override is not None
            else _resolve_static_ron(await fx.rate_to_czk("RON"))
        )
        client = await get_client()
        async with host_slot("arcanainn.ro"):
            response = await client.get(
                SUGGEST_ENDPOINT,
                params={
                    "q": query.name,
                    "resources[type]": "product",
                    "resources[limit]": str(MAX_RESULTS),
                },
                headers={"Accept": "application/json"},
            )
        response.raise_for_status()
        return self._parse_suggest(response.text, query, ron_to_czk)

    async def parse(self, html: str, query: SearchQuery) -> list[Offer]:
        return self._parse_suggest(html, query, self._ron_to_czk)

    def _parse_suggest(
        self,
        payload_str: str,
        query: SearchQuery,
        ron_to_czk: float,
    ) -> list[Offer]:
        if not payload_str or not payload_str.strip():
            return []
        try:
            payload = json.loads(payload_str)
        except (json.JSONDecodeError, TypeError):
            return []
        resources = payload.get("resources") if isinstance(payload, dict) else None
        results = resources.get("results") if isinstance(resources, dict) else None
        products = results.get("products") if isinstance(results, dict) else None
        if not isinstance(products, list):
            return []

        wanted = query.name.casefold()
        edition_filter = (query.edition or "").strip().casefold() or None
        offers: list[Offer] = []
        for product in products:
            if not isinstance(product, dict):
                continue
            if str(product.get("type") or "").strip().casefold() != "singles":
                continue
            tags = product.get("tags")
            tag_list = [t for t in tags if isinstance(t, str)] if isinstance(tags, list) else []
            tag_keys = {t.casefold() for t in tag_list}
            if "mtg" not in tag_keys:
                continue

            title = " ".join(str(product.get("title") or "").split())
            handle = str(product.get("handle") or "").strip()
            if not title or not handle:
                continue
            match = _TITLE_RE.match(title)
            card_name = match.group(1).strip() if match else title
            foil = "foil" in tag_keys or title.casefold().endswith(" foil")

            if wanted not in card_name.casefold():
                continue

            edition = self._edition(product.get("body"))
            if edition_filter and not (edition and edition_filter in edition.casefold()):
                continue

            try:
                price_ron = float(product.get("price"))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(price_ron) or price_ron < 0:
                continue

            stock_qty = 1 if product.get("available") is True else 0
            if query.in_stock_only and stock_qty <= 0:
                continue

            offers.append(
                Offer(
                    shop="arcanainn",
                    card_name=card_name,
                    edition=edition,
                    set_code=None,
                    # Shop FAQ: singles are Near Mint unless stated otherwise.
                    condition=Condition.NM,
                    language=None,
                    foil=foil,
                    price_czk=round(price_ron * ron_to_czk, 2),
                    price_native=price_ron,
                    currency="RON",
                    stock_qty=stock_qty,
                    stock_exact=stock_qty == 0,
                    url=f"{SHOP_BASE}/products/{handle}",
                    shop_ref=None,
                )
            )
        return offers if query.include_non_playable else filter_playable(offers)

    @staticmethod
    def _edition(body: object) -> str | None:
        if not isinstance(body, str) or not body:
            return None
        for node in HTMLParser(body).css("li"):
            text = " ".join(node.text(strip=True).split())
            if text.casefold().startswith("set name:"):
                return text.split(":", 1)[1].strip() or None
        return None
