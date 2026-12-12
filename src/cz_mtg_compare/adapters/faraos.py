from __future__ import annotations

import asyncio
import json
import math
from typing import Any

from .. import fx
from ..filters import filter_playable
from ..http_client import get_client, host_slot
from ..models import Condition, Offer, SearchQuery
from ..normalize import normalize_condition
from .base import ShopAdapter, _mark_partial

SHOP_BASE = "https://www.faraos.dk"
API_BASE = "https://shopws.faraos.dk/api/1"
ENDPOINT = f"{API_BASE}/items/filtered"
MTG_MENU_PREFIX = "/games/kortspil/magicenkeltkort/"
SUBPAGE_SIZE = 8  # the SPA's search returns 8 items per subPage
# Politeness cap: at most 24 items / 3 requests per search. The API takes
# several seconds per subPage on broad queries ("Sol Ring"), so more pages
# both load the shop and run into the aggregator's per-shop timeout.
MAX_SUBPAGES = 3
MIN_SEARCH_LEN = 3  # the SPA does not search shorter strings


def _request_body(name: str, sub_page: int) -> dict[str, Any]:
    # Body copied from the Angular bundle's search-dialog call (main.*.js).
    return {
        "inSearchDialog": True,
        "searchString": name,
        "tag": None,
        "sortOrder": 5,
        "subPage": sub_page,
        "page": 1,
        "currentMenuId": None,
        "filter": None,
        "filterContextLevel": None,
        "filterId": None,
        "filterParameter": None,
        "filterValue": None,
        "fromNewsMenu": False,
        "fromOnSaleMenu": False,
        "htmlDocumentId": None,
        "menuIdLevel1": None,
        "menuIdLevel2": None,
        "menuIdLevel3": None,
        "menuIdLevel4": None,
        "menuLevel": 0,
        "onlyFreeFreight": False,
        "publicWishlistId": None,
        "searchListGroupId": None,
        "showFavorites": False,
        "showWishList": False,
        "supplierName": None,
    }


class FaraosAdapter(ShopAdapter):
    shop_id = "faraos"
    base_url = SHOP_BASE
    supports_login = False
    supports_cart = False
    supports_watchlist = False

    def __init__(self, *, dkk_to_czk: float | None = None) -> None:
        self._dkk_to_czk_override = dkk_to_czk
        self._dkk_to_czk = fx.rate_to_czk_nolive("DKK", override=dkk_to_czk)

    async def search(self, query: SearchQuery) -> list[Offer]:
        if len(query.name) < MIN_SEARCH_LEN:
            return []
        dkk_to_czk = (
            self._dkk_to_czk
            if self._dkk_to_czk_override is not None
            else await fx.rate_to_czk("DKK")
        )
        client = await get_client()

        async def fetch(sub_page: int) -> tuple[int, list[Offer]]:
            """Return (item count, offers) for one subPage."""
            async with host_slot("shopws.faraos.dk"):
                response = await client.post(
                    ENDPOINT,
                    json=_request_body(query.name, sub_page),
                    headers={
                        "Accept": "application/json",
                        "Origin": SHOP_BASE,
                        "Referer": f"{SHOP_BASE}/",
                    },
                )
            response.raise_for_status()
            payload = self._load(response.text)
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list) or not items:
                return 0, []
            return len(items), self._parse_payload(payload, query, dkk_to_czk)

        # The API reports no total, and broad queries take several seconds per
        # subPage. A full first page therefore fetches the remaining subPages
        # concurrently (bounded by host_slot) instead of one after another,
        # which exceeded the aggregator's per-shop timeout.
        count, offers = await fetch(0)
        if count == SUBPAGE_SIZE:
            rest = await asyncio.gather(
                *(fetch(n) for n in range(1, MAX_SUBPAGES)), return_exceptions=True
            )
            # One failing sub-page keeps the offers of the pages that worked;
            # the error surfaces only when nothing at all was found.
            errors = [r for r in rest if isinstance(r, BaseException)]
            for r in rest:
                if not isinstance(r, BaseException):
                    offers.extend(r[1])
            if errors and not offers:
                raise errors[0]
            if errors:
                _mark_partial()  # incomplete: cached briefly, like a soft-deadline result
        return offers if query.include_non_playable else filter_playable(offers)

    async def parse(self, html: str, query: SearchQuery) -> list[Offer]:
        payload = self._load(html)
        offers = self._parse_payload(payload, query, self._dkk_to_czk)
        return offers if query.include_non_playable else filter_playable(offers)

    @staticmethod
    def _load(text: str) -> Any:
        if not text or not text.strip():
            return None
        try:
            return json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return None

    def _parse_payload(
        self, payload: Any, query: SearchQuery, dkk_to_czk: float
    ) -> list[Offer]:
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return []
        wanted = query.name.casefold()
        edition_filter = (query.edition or "").strip().casefold() or None
        offers: list[Offer] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            menu_path = str(item.get("menuPath") or "")
            if not menu_path.startswith(MTG_MENU_PREFIX):
                continue
            card_name = " ".join(str(item.get("displayName") or "").split())
            if not card_name or wanted not in card_name.casefold():
                continue
            set_name = " ".join(str(item.get("displayName2") or "").split()) or None
            if edition_filter and (
                not set_name or edition_filter not in set_name.casefold()
            ):
                continue
            item_path = str(item.get("itemPath") or "").strip()
            url = f"{SHOP_BASE}{menu_path}/{item_path}" if item_path else SHOP_BASE
            for row in item.get("usedConditions") or []:
                if not isinstance(row, dict):
                    continue
                offer = self._row_to_offer(card_name, set_name, url, row, dkk_to_czk)
                if offer is None:
                    continue
                if query.in_stock_only and offer.stock_qty <= 0:
                    continue
                offers.append(offer)
        return offers

    @staticmethod
    def _row_to_offer(
        card_name: str,
        set_name: str | None,
        url: str,
        row: dict[str, Any],
        dkk_to_czk: float,
    ) -> Offer | None:
        price_obj = row.get("price")
        try:
            price_dkk = float(price_obj.get("price"))  # type: ignore[union-attr]
        except (AttributeError, TypeError, ValueError):
            return None
        if not math.isfinite(price_dkk) or price_dkk < 0:
            return None
        try:
            # `available` goes negative for oversold rows (seen: -1, -2).
            stock_qty = max(0, int(row.get("available") or 0))
        except (TypeError, ValueError):
            stock_qty = 0
        condition = normalize_condition(str(row.get("name") or ""))
        # Variant label ("Showcase", "Alt Art", "Surge Foil", ...) changes the
        # card, so keep it visible next to the set.
        note = " ".join(str(row.get("note") or "").split())
        edition = set_name
        if note:
            edition = f"{set_name} ({note})" if set_name else note
        barcode = row.get("barcode")
        return Offer(
            shop="faraos",
            card_name=card_name,
            edition=edition,
            set_code=None,
            condition=condition if condition in Condition else Condition.UNKNOWN,
            language=None,
            foil=row.get("foil") is True,
            price_czk=round(price_dkk * dkk_to_czk, 2),
            price_native=price_dkk,
            currency="DKK",
            stock_qty=stock_qty,
            url=url,
            shop_ref=str(barcode) if barcode else None,
        )
