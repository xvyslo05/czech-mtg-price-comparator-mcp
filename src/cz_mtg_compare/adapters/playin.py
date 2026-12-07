from __future__ import annotations

import asyncio
import json
import math
import re
from typing import Any

import httpx

from .. import fx
from ..filters import filter_playable
from ..http_client import get_client, host_slot
from ..models import Condition, Offer, SearchQuery
from ..normalize import normalize_condition
from .base import ShopAdapter

SHOP_BASE = "https://www.play-in.com"
HOST = "www.play-in.com"
LOCALE = "en"
SEARCH_PAGE = f"{SHOP_BASE}/{LOCALE}/recherche"
MAGIC_FAMILY_ID = "1"
MAX_CARDS = 4  # card detail pages fetched per search (each is ~600 KB)
DEFAULT_EUR_TO_CZK = fx.STATIC_DEFAULTS["EUR"]

# Next.js server action behind the search page ("fetchSearchResults"). The id
# is build-specific; on "action not found" it is re-discovered from the JS
# chunks referenced by the search page.
DEFAULT_ACTION_ID = "40e606700053d613cc7e46a4154d27c89761f0696d"
_ACTION_RE = re.compile(
    r'createServerReference\)\("([0-9a-f]{40,})",[^)]*?"fetchSearchResults"\)'
)
_CHUNK_RE = re.compile(r'/_next/static/chunks/[^"\'\\]+\.js')
_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', re.S)
_PRODUCT_ANCHOR = '{"__typename":"CardProduct"'

_CONDITIONS = {
    "mint/nmint": Condition.NM,
    "exc": Condition.EX,
    "excellent": Condition.EX,
    "good": Condition.GD,
    "played": Condition.PL,
    "poor": Condition.HP,
}
_LANGUAGES = {
    "english": "EN",
    "french": "FR",
    "german": "DE",
    "italian": "IT",
    "spanish": "ES",
    "portuguese": "PT",
    "japanese": "JP",
    "korean": "KO",
    "russian": "RU",
    "chinese simplified": "ZHS",
    "chinese traditional": "ZHT",
}


class PlayinAdapter(ShopAdapter):
    shop_id = "playin"
    base_url = SHOP_BASE
    supports_login = False
    supports_cart = False
    supports_watchlist = False

    def __init__(self, *, eur_to_czk: float | None = None) -> None:
        self._eur_to_czk_override = eur_to_czk
        self._eur_to_czk = fx.rate_to_czk_nolive("EUR", override=eur_to_czk)
        self._action_id = DEFAULT_ACTION_ID

    async def search(self, query: SearchQuery) -> list[Offer]:
        eur_to_czk = (
            self._eur_to_czk
            if self._eur_to_czk_override is not None
            else await fx.rate_to_czk("EUR")
        )
        client = await get_client()
        cards = self._pick_cards(await self._search_cards(client, query), query)
        if not cards:
            return []

        async def fetch(card: dict[str, Any]) -> list[Offer]:
            url = card_url(card)
            async with host_slot(HOST):
                resp = await client.get(url)
            resp.raise_for_status()
            return self._parse_card_page(resp.text, query, eur_to_czk, url)

        results = await asyncio.gather(
            *(fetch(c) for c in cards), return_exceptions=True
        )
        offers: list[Offer] = []
        errors = [r for r in results if isinstance(r, BaseException)]
        for r in results:
            if not isinstance(r, BaseException):
                offers.extend(r)
        if errors and not offers:
            raise errors[0]
        return offers if query.include_non_playable else filter_playable(offers)

    async def parse(self, html: str, query: SearchQuery) -> list[Offer]:
        """Parse a saved ``/en/carte/{id}/{slug}`` page (RSC flight in HTML)."""
        offers = self._parse_card_page(html, query, self._eur_to_czk, SHOP_BASE)
        return offers if query.include_non_playable else filter_playable(offers)

    # --- discovery: name -> card ids ---------------------------------------

    async def _search_cards(
        self, client: httpx.AsyncClient, query: SearchQuery
    ) -> list[dict[str, Any]]:
        for attempt in range(2):
            resp = await self._call_search_action(client, query)
            if resp.status_code == 400 and resp.headers.get(
                "x-nextjs-action-not-found"
            ):
                if attempt == 0 and await self._rediscover_action(client, query):
                    continue
            resp.raise_for_status()
            return self.parse_search(resp.text)
        return []

    async def _call_search_action(
        self, client: httpx.AsyncClient, query: SearchQuery
    ) -> httpx.Response:
        body = [
            {
                "searchTerms": query.name,
                "lang": LOCALE,
                "page": 1,
                "filters": {"family": [MAGIC_FAMILY_ID], "searchType": ["CARDS"]},
                "orderBy": [],
            }
        ]
        async with host_slot(HOST):
            return await client.post(
                SEARCH_PAGE,
                params={"q": query.name},
                content=json.dumps(body),
                headers={
                    "Next-Action": self._action_id,
                    "Content-Type": "text/plain;charset=UTF-8",
                    "Accept": "text/x-component",
                },
            )

    async def _rediscover_action(
        self, client: httpx.AsyncClient, query: SearchQuery
    ) -> bool:
        async with host_slot(HOST):
            page = await client.get(SEARCH_PAGE, params={"q": query.name})
        if page.status_code != 200:
            return False
        for path in dict.fromkeys(_CHUNK_RE.findall(page.text)):
            async with host_slot(HOST):
                chunk = await client.get(SHOP_BASE + path)
            if chunk.status_code != 200:
                continue
            m = _ACTION_RE.search(chunk.text)
            if m:
                self._action_id = m.group(1)
                return True
        return False

    @staticmethod
    def parse_search(text: str) -> list[dict[str, Any]]:
        """Return ``card`` dicts from a server-action flight response.

        The response is RSC lines (``0:`` page tree, ``1:`` action result);
        the result is the JSON line carrying ``items`` + ``totalCount``.
        """
        for line in text.splitlines():
            _, sep, payload = line.partition(":")
            if not sep or not payload.startswith("{"):
                continue
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                continue
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, list) or "totalCount" not in data:
                continue
            return [
                it["card"]
                for it in items
                if isinstance(it, dict) and isinstance(it.get("card"), dict)
            ]
        return []

    @staticmethod
    def _pick_cards(
        cards: list[dict[str, Any]], query: SearchQuery
    ) -> list[dict[str, Any]]:
        wanted = query.name.casefold()
        matches = [c for c in cards if wanted in _card_name(c).casefold()]
        matches.sort(key=lambda c: _card_name(c).casefold() != wanted)  # exact first
        return matches[:MAX_CARDS]

    # --- detail page: RSC flight -> offers ---------------------------------

    def _parse_card_page(
        self, html: str, query: SearchQuery, eur_to_czk: float, page_url: str
    ) -> list[Offer]:
        if not html:
            return []
        try:
            flight = "".join(json.loads(m.group(1)) for m in _PUSH_RE.finditer(html))
        except json.JSONDecodeError:
            return []
        wanted = query.name.casefold()
        edition_filter = (query.edition or "").strip().casefold() or None
        decoder = json.JSONDecoder()
        seen: set[Any] = set()
        offers: list[Offer] = []
        pos = flight.find(_PRODUCT_ANCHOR)
        while pos != -1:
            try:
                item, _ = decoder.raw_decode(flight, pos)
            except json.JSONDecodeError:
                item = None
            pos = flight.find(_PRODUCT_ANCHOR, pos + 1)
            if not isinstance(item, dict) or item.get("_id") in seen:
                continue
            seen.add(item.get("_id"))
            name = " ".join(str(item.get("transName") or "").split())
            if not name or wanted not in name.casefold():
                continue
            edition = item.get("linkedEdition") or {}
            edition_name = edition.get("transName") or None
            set_code = (edition.get("codeName") or "").upper() or None
            if edition_filter and (
                edition_filter not in (edition_name or "").casefold()
                and edition_filter != (set_code or "").casefold()
            ):
                continue
            offer = self._item_to_offer(item, name, edition_name, set_code, eur_to_czk, page_url)
            if offer is None or (query.in_stock_only and offer.stock_qty <= 0):
                continue
            offers.append(offer)
        return offers

    @staticmethod
    def _item_to_offer(
        item: dict[str, Any],
        name: str,
        edition: str | None,
        set_code: str | None,
        eur_to_czk: float,
        page_url: str,
    ) -> Offer | None:
        price = item.get("sellPrice")
        if price is None:
            price = item.get("discountedPrice")
        try:
            eur = float(price)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(eur) or eur < 0:
            return None
        try:
            stock = max(0, int(item.get("quantity") or 0))
        except (TypeError, ValueError):
            stock = 0

        decl = ((item.get("cardData") or {}).get("declination")) or {}
        grading = ((decl.get("grading") or {}).get("name") or "").strip()
        condition = _CONDITIONS.get(grading.casefold()) or normalize_condition(grading)
        lang_raw = " ".join(str((decl.get("lang") or {}).get("transName") or "").split())
        language = _LANGUAGES.get(lang_raw.casefold(), lang_raw or None)
        ref = item.get("_id")
        return Offer(
            shop="playin",
            card_name=name,
            edition=edition,
            set_code=set_code,
            condition=condition,
            language=language,
            foil=bool(decl.get("foil")),
            price_czk=round(eur * eur_to_czk, 2),
            price_native=eur,
            currency="EUR",
            stock_qty=stock,
            url=page_url,
            shop_ref=str(ref) if ref is not None else None,
        )


def _card_name(card: dict[str, Any]) -> str:
    return str(card.get("englishName") or card.get("transName") or "")


def card_url(card: dict[str, Any]) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", _card_name(card).casefold()).strip("-") or "card"
    return f"{SHOP_BASE}/{LOCALE}/carte/{card['_id']}/{slug}"
