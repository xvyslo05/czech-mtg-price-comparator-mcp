from __future__ import annotations

import math
import re
import urllib.parse
from html import unescape

from selectolax.parser import HTMLParser, Node

from .. import fx
from ..filters import filter_playable
from ..http_client import HostPaused, get_client, host_slot
from ..models import Condition, Offer, SearchQuery
from .base import Deadline, ShopAdapter

BASE = "https://www.manaleak.com"
HOST = "www.manaleak.com"
# "Magic the Gathering Singles" (sub-categories included): drops sealed
# product, accessories and other games from the search.
SINGLES_CATEGORY_ID = 416
LIMIT = 100
MAX_PAGES = 2
# Listing rows only say "some condition is in stock"; the product page lists
# per-condition stock. Bounded so a broad query stays polite.
MAX_DETAIL_FETCHES = 6

_PRICE_RE = re.compile(r"£\s*(\d[\d,]*(?:\.\d+)?)")
_PAGES_RE = re.compile(r"\((\d+)\s+Pages?\)")
_PRODUCT_ID_RE = re.compile(r"[?&]product_id=(\d+)")
_OPTION_RE = re.compile(
    r"^(?P<label>.+?)\s*\(£\s*(?P<price>\d[\d,]*(?:\.\d+)?)\)\s*-\s*(?P<stock>.+)$"
)
_QTY_RE = re.compile(r"Qty:\s*(\d+)", re.IGNORECASE)
_FOIL_SUFFIX_RE = re.compile(r"\s+-\s+Foil\s*$", re.IGNORECASE)

_OPTION_CONDITIONS: dict[str, Condition] = {
    "mint/near mint": Condition.NM,
    "light play": Condition.LP,
    "played": Condition.PL,
    "heavy play": Condition.HP,
}


class ManaleakAdapter(ShopAdapter):
    shop_id = "manaleak"
    base_url = BASE
    supports_login = False
    supports_cart = False
    supports_watchlist = False

    def __init__(self, *, gbp_to_czk: float | None = None) -> None:
        self._gbp_to_czk_override = gbp_to_czk
        self._gbp_to_czk = fx.rate_to_czk_nolive("GBP", override=gbp_to_czk)

    def _search_url(self, query: SearchQuery, page: int = 1) -> str:
        params: dict[str, str | int] = {
            "route": "product/search",
            "search": query.name,
            "category_id": SINGLES_CATEGORY_ID,
            "sub_category": "true",
            "limit": LIMIT,
        }
        if page > 1:
            params["page"] = page
        return f"{BASE}/index.php?{urllib.parse.urlencode(params)}"

    async def search(self, query: SearchQuery) -> list[Offer]:
        gbp_to_czk = (
            self._gbp_to_czk
            if self._gbp_to_czk_override is not None
            else await fx.rate_to_czk("GBP")
        )
        deadline = Deadline()
        client = await get_client()
        offers: list[Offer] = []
        for page in range(1, MAX_PAGES + 1):
            if page > 1 and deadline.passed():
                break  # slow shop: answer with the listing pages read so far
            async with host_slot(HOST):
                response = await client.get(self._search_url(query, page))
            response.raise_for_status()
            page_offers, total_pages = self._parse_page(
                response.text, query, gbp_to_czk
            )
            offers.extend(page_offers)
            if page >= total_pages:
                break

        offers = await self._enrich(client, offers, gbp_to_czk, deadline)
        return offers if query.include_non_playable else filter_playable(offers)

    async def parse(self, html: str, query: SearchQuery) -> list[Offer]:
        offers, _ = self._parse_page(html, query, self._gbp_to_czk)
        return offers if query.include_non_playable else filter_playable(offers)

    def _parse_page(
        self,
        html: str,
        query: SearchQuery,
        gbp_to_czk: float,
    ) -> tuple[list[Offer], int]:
        tree = HTMLParser(html)
        rows = tree.css("div.product-list-item")
        if not rows and tree.css_first("p.text-empty") is None:
            raise RuntimeError(
                "manaleak search layout changed: no product rows and no "
                "'no results' marker"
            )
        match = _PAGES_RE.search(tree.text())
        total_pages = int(match.group(1)) if match else 1

        wanted = query.name.casefold()
        edition_filter = (query.edition or "").strip().casefold() or None
        offers: list[Offer] = []
        for row in rows:
            offer = self._parse_row(row, gbp_to_czk)
            if offer is None:
                continue
            # The site search also matches descriptions; keep name hits only.
            if wanted not in offer.card_name.casefold():
                continue
            if edition_filter and not (
                offer.edition and edition_filter in offer.edition.casefold()
            ):
                continue
            if query.in_stock_only and offer.stock_qty <= 0:
                continue
            offers.append(offer)
        return offers, total_pages

    def _parse_row(self, row: Node, gbp_to_czk: float) -> Offer | None:
        link = row.css_first("div.name a[href]")
        if link is None:
            return None
        title = " ".join(unescape(link.text(strip=True)).split())
        href = (link.attributes.get("href") or "").strip()
        id_match = _PRODUCT_ID_RE.search(href)
        if not title or id_match is None:
            return None
        product_id = id_match.group(1)

        foil = bool(_FOIL_SUFFIX_RE.search(title))
        card_name = _FOIL_SUFFIX_RE.sub("", title).strip()
        if not card_name:
            return None

        price_gbp = self._parse_price_gbp(row.css_first("div.price"))
        if price_gbp is None:
            return None

        edition_link = row.css_first("div.description a")
        edition = (
            " ".join(unescape(edition_link.text(strip=True)).split()) or None
            if edition_link is not None
            else None
        )
        in_stock = "outofstock" not in (row.attributes.get("class") or "").split()

        return Offer(
            shop="manaleak",
            card_name=card_name,
            edition=edition,
            # Listing price is the Mint/Near Mint price; per-condition stock
            # is not in the listing, so condition stays unknown until the
            # product page is read.
            condition=Condition.UNKNOWN,
            foil=foil,
            price_czk=round(price_gbp * gbp_to_czk, 2),
            price_native=price_gbp,
            currency="GBP",
            stock_qty=1 if in_stock else 0,
            stock_exact=not in_stock,
            url=f"{BASE}/index.php?route=product/product&product_id={product_id}",
            shop_ref=product_id,
        )

    @staticmethod
    def _parse_price_gbp(node: Node | None) -> float | None:
        if node is None:
            return None
        match = _PRICE_RE.search(unescape(node.text()))
        if match is None:
            return None
        value = float(match.group(1).replace(",", ""))
        return value if math.isfinite(value) and value >= 0 else None

    async def _enrich(
        self,
        client,
        offers: list[Offer],
        gbp_to_czk: float,
        deadline: Deadline | None = None,
    ) -> list[Offer]:
        targets = [o for o in offers if o.stock_qty > 0][:MAX_DETAIL_FETCHES]
        if not targets:
            return offers
        # Detail fetches share what is left of the soft deadline; those not
        # finished in time are cancelled and keep their listing data.
        deadline = deadline or Deadline()
        results = await deadline.gather(
            self._fetch_conditions(client, o, gbp_to_czk) for o in targets
        )
        replacements = {
            id(offer): variants
            for offer, variants in zip(targets, results, strict=True)
            if isinstance(variants, list) and variants
        }
        enriched: list[Offer] = []
        for offer in offers:
            enriched.extend(replacements.get(id(offer), [offer]))
        return enriched

    async def _fetch_conditions(
        self,
        client,
        offer: Offer,
        gbp_to_czk: float,
    ) -> list[Offer]:
        try:
            async with host_slot(HOST):
                response = await client.get(offer.url)
            response.raise_for_status()
        except HostPaused:
            raise  # not sent: deadline.gather marks the result partial
        except Exception:  # noqa: BLE001 - listing offer remains a valid fallback
            return []
        return self.parse_product(response.text, offer, gbp_to_czk)

    @staticmethod
    def parse_product(
        html: str,
        listing: Offer,
        gbp_to_czk: float,
    ) -> list[Offer]:
        """One offer per in-stock "Card Condition" option on a product page."""
        tree = HTMLParser(html)
        variants: list[Offer] = []
        for option in tree.css("div.option-select select option"):
            text = " ".join(unescape(option.text(strip=True)).split())
            match = _OPTION_RE.match(text)
            if match is None:
                continue
            qty_match = _QTY_RE.search(match.group("stock"))
            if qty_match is None or int(qty_match.group(1)) <= 0:
                continue
            price = float(match.group("price").replace(",", ""))
            condition = _OPTION_CONDITIONS.get(
                match.group("label").casefold(), Condition.UNKNOWN
            )
            variants.append(
                listing.model_copy(
                    update={
                        "condition": condition,
                        "price_native": price,
                        "price_czk": round(price * gbp_to_czk, 2),
                        "stock_qty": int(qty_match.group(1)),
                        "stock_exact": True,
                    }
                )
            )
        return variants
