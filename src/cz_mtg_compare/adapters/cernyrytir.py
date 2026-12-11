from __future__ import annotations

import math
import json
import re
from typing import Any

from ..http_client import get_client, host_slot
from ..models import Condition, Offer, SearchQuery
from ..normalize import normalize_condition
from .base import Deadline, ShopAdapter

# --- New storefront (Vue/Quasar SPA + JSON API), verified 2026-11-26 ---------
# Search is anonymous: ``POST /api/public/card/list?eshop_mode=STANDARD`` with
# the SPA's filter object and *no* Authorization header (the SPA only sends a
# Bearer token when a Keycloak session exists). ``eshop_mode=BUYOUT`` is the
# shop's buy-list, never used here.
SHOP_BASE = "https://cernyrytir.cz"
API_BASE = "https://eshop-api.cernyrytir.eu"
CARD_LIST_URL = f"{API_BASE}/api/public/card/list"
ESHOP_MODE = "STANDARD"
API_PAGE_SIZE = 100  # server accepts arbitrary rowsPerPage (SPA offers 12/24/36/48/0=all)
API_MAX_PAGES = 5  # politeness cap: 500 card rows per search
_API_HOST = "eshop-api.cernyrytir.eu"

# API ``calculatedName`` is "<SET>-<rarity letter> <name>", e.g. "KHC-U Sol Ring".
_SET_CODE_RE = re.compile(r"^([A-Z0-9]{2,8})-[A-Z]{1,2}\s")
# Printing variants carry the collector number in the name: "Lightning Bolt (1638★)".
_VARIANT_SUFFIX_RE = re.compile(r"\s+\([^()]*\d[^()]*\)$")


class CernyRytirAdapter(ShopAdapter):
    shop_id = "cernyrytir"
    base_url = SHOP_BASE
    # The new site uses Keycloak (browser PKCE flow); login/cart is not ported,
    # so the base class's AccountFeatureNotSupported defaults apply.
    supports_login = False
    supports_cart = False
    supports_watchlist = False

    async def search(self, query: SearchQuery) -> list[Offer]:
        """Search the JSON API (anonymous). Results are sorted by name and the
        API's fuzzy matcher returns exact-substring matches first, so we page
        until a page contains a non-matching row (or the result set ends)."""
        deadline = Deadline()
        client = await get_client()
        payloads: list[dict[str, Any]] = []
        for page in range(1, API_MAX_PAGES + 1):
            if page > 1 and deadline.passed():
                break  # slow shop: answer with the pages read so far
            async with host_slot(_API_HOST):
                resp = await client.post(
                    f"{CARD_LIST_URL}?eshop_mode={ESHOP_MODE}",
                    json=self._request_body(query, page),
                    headers={
                        "Accept": "application/json",
                        "Origin": SHOP_BASE,
                        "Referer": f"{SHOP_BASE}/",
                    },
                )
            resp.raise_for_status()
            if not resp.content:
                break
            try:
                payload = resp.json()
            except ValueError as exc:  # JSONDecodeError / UnicodeDecodeError
                raise ValueError("cernyrytir: response is not JSON") from exc
            if not isinstance(payload, dict):
                raise ValueError("cernyrytir: response is not a JSON object")
            payloads.append(payload)
            cards = payload.get("list") or []
            pagination = payload.get("pagination") or {}
            total = pagination.get("rowsNumber") or 0
            if not cards or page * API_PAGE_SIZE >= total:
                break
            if any(not self._name_matches(c, query) for c in cards):
                break  # fuzzy tail reached; later pages hold no exact matches
        return self._parse_payloads(payloads, query)

    @staticmethod
    def _request_body(query: SearchQuery, page: int) -> dict[str, Any]:
        """Filter object copied from the SPA bundle (``xD`` default filter +
        ``pagination``). ``price`` 0/0 means "no price limit"; sortBy ``NAME``
        is the SPA's alphabetical sort."""
        return {
            "extendedFilter": {
                "cardName": query.name,
                "inStockOnly": query.in_stock_only,
                "foil": {"regular": False, "foil": False, "etched": False},
                "rarity": {
                    k: False
                    for k in ("common", "uncommon", "rare", "special", "mythic", "bonus", "token", "land")
                },
                "condition": {"nm": False, "lp": False, "pl": False},
                "color": {
                    k: False
                    for k in (
                        "white", "blue", "black", "red", "green", "colorless",
                        "multicolor", "colorCombination", "onlySelectedColors",
                    )
                },
                "price": {"min": 0, "max": 0},
                "typeLine": {
                    k: False
                    for k in ("artifact", "battle", "creature", "enchantment", "instant", "land", "sorcery", "planeswalker")
                },
            },
            "pagination": {
                "page": page,
                "rowsPerPage": API_PAGE_SIZE,
                "rowsNumber": 0,
                "sortBy": "NAME",
                "descending": False,
            },
        }

    @staticmethod
    def _name_matches(card: dict[str, Any], query: SearchQuery) -> bool:
        return query.name.lower() in (card.get("name") or "").lower()

    async def parse(self, html: str, query: SearchQuery) -> list[Offer]:
        """Parse a saved ``card/list`` JSON response (ABC slot reused for JSON)."""
        if not html or not html.strip():
            return []
        try:
            payload = json.loads(html)
        except json.JSONDecodeError:
            return []
        return self._parse_payloads([payload], query)

    def _parse_payloads(self, payloads: list[dict[str, Any]], query: SearchQuery) -> list[Offer]:
        offers: list[Offer] = []
        edition_filter = (query.edition or "").lower().strip() or None
        for payload in payloads:
            cards = payload.get("list", []) if isinstance(payload, dict) else []
            for card in cards:
                if not self._name_matches(card, query):
                    continue
                edition = (card.get("cardEditionName") or "").strip() or None
                m = _SET_CODE_RE.match(card.get("calculatedName") or "")
                set_code = m.group(1) if m else None
                if edition_filter and (
                    (not edition or edition_filter not in edition.lower())
                    and (not set_code or edition_filter not in set_code.lower())
                ):
                    continue
                for item in card.get("internalCards") or []:
                    offer = self._item_to_offer(card, edition, set_code, item)
                    if offer is None:
                        continue
                    if query.in_stock_only and offer.stock_qty <= 0:
                        continue
                    offers.append(offer)
        return offers

    @staticmethod
    def _item_to_offer(
        card: dict[str, Any], edition: str | None, set_code: str | None, item: dict[str, Any]
    ) -> Offer | None:
        price = item.get("priceSellDiscounted")
        if price is None:
            price = item.get("priceSell")
        try:
            price_czk = round(float(price), 2)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(price_czk) or price_czk <= 0:
            return None
        try:
            stock_qty = max(int(item.get("availEshopQty") or 0), 0)
        except (TypeError, ValueError):
            stock_qty = 0

        cond_raw = (item.get("condition") or "").strip()
        condition = normalize_condition(cond_raw) if cond_raw else Condition.UNKNOWN
        if condition is Condition.UNKNOWN and cond_raw:
            try:
                condition = Condition[cond_raw.upper()]
            except KeyError:
                condition = Condition.UNKNOWN

        # Etched is a foil finish; the Offer model has no separate flag.
        foil = (item.get("foil") or "").upper() in ("FOIL", "ETCHED")
        language = (item.get("language") or card.get("language") or "").strip() or None
        name = _VARIANT_SUFFIX_RE.sub("", (card.get("name") or "").strip())

        product_uid = item.get("productUid")
        eshop_id = card.get("eshopCardId") or {}
        card_id = eshop_id.get("mtgCardId")
        foil_key = eshop_id.get("internalCardsFoil") or item.get("foil")
        if card_id is not None and foil_key:
            # SPA route MTG_DETAIL_PAGE: /mtg/detail/:id/:foil?c_uid=<productUid>
            url = f"{SHOP_BASE}/mtg/detail/{card_id}/{foil_key}"
            if product_uid:
                url += f"?c_uid={product_uid}"
        else:
            url = f"{SHOP_BASE}/"

        return Offer(
            shop="cernyrytir",
            card_name=name,
            edition=edition,
            set_code=set_code,
            condition=condition,
            language=language,
            foil=foil,
            price_czk=price_czk,
            stock_qty=stock_qty,
            url=url,
            shop_ref=str(product_uid) if product_uid else None,  # new basket API keys on productUid
        )

