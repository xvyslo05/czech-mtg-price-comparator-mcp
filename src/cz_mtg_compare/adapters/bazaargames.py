from __future__ import annotations

import json
import math
import re
import urllib.parse
from html import unescape
from typing import Any

from selectolax.parser import HTMLParser, Node

from .. import fx
from ..filters import filter_playable
from ..http_client import get_client, host_slot, is_same_site
from ..models import Condition, Offer, SearchQuery, ShopId
from .base import Deadline, ShopAdapter

DEFAULT_EUR_TO_CZK = fx.STATIC_DEFAULTS["EUR"]

_TITLE_PREFIX = "More information about "
_FOIL_RE = re.compile(r"\s*\(foil\)\s*$", re.IGNORECASE)
_COLLECTOR_RE = re.compile(r"\s*\(#\d+\)\s*$", re.IGNORECASE)


class BazaarGamesAdapter(ShopAdapter):
    supports_login = False
    supports_cart = False
    supports_watchlist = False

    def __init__(
        self,
        *,
        shop_id: ShopId,
        base_url: str,
        eur_to_czk: float | None = None,
        enrich_detail: bool = False,
    ) -> None:
        self.shop_id = shop_id
        self.base_url = base_url.rstrip("/")
        self._host = urllib.parse.urlsplit(self.base_url).hostname or ""
        self._eur_to_czk_override = eur_to_czk
        self._eur_to_czk = fx.rate_to_czk_nolive(
            "EUR",
            override=eur_to_czk,
        )
        self._enrich_detail = enrich_detail

    def _search_url(self, query: SearchQuery) -> str:
        return (
            f"{self.base_url}/en-WW/query?"
            f"{urllib.parse.urlencode({'name': query.name, 'tab': 'singles'})}"
        )

    async def search(self, query: SearchQuery) -> list[Offer]:
        deadline = Deadline()
        eur_to_czk = (
            self._eur_to_czk
            if self._eur_to_czk_override is not None
            else await fx.rate_to_czk("EUR")
        )
        client = await get_client()
        async with host_slot(self._host):
            response = await client.get(
                self._search_url(query),
            )
        response.raise_for_status()
        offers = self._parse(response.text, query, eur_to_czk)
        if self._enrich_detail:
            await self._enrich_offers(offers, eur_to_czk, deadline)
            if query.in_stock_only:
                offers = [offer for offer in offers if offer.stock_qty > 0]
        return offers

    async def parse(self, html: str, query: SearchQuery) -> list[Offer]:
        return self._parse(html, query, self._eur_to_czk)

    def _parse(
        self,
        html: str,
        query: SearchQuery,
        eur_to_czk: float,
    ) -> list[Offer]:
        tree = HTMLParser(html)
        wanted = query.name.casefold()
        edition_filter = (query.edition or "").strip().casefold() or None
        offers: list[Offer] = []

        for tile in tree.css("div.singles"):
            offer = self._parse_tile(tile, eur_to_czk)
            if offer is None:
                continue
            if wanted not in offer.card_name.casefold():
                continue
            if edition_filter and (
                not offer.edition
                or edition_filter not in offer.edition.casefold()
            ):
                continue
            if query.in_stock_only and offer.stock_qty <= 0:
                continue
            offers.append(offer)

        return offers if query.include_non_playable else filter_playable(offers)

    def _parse_tile(
        self,
        tile: Node,
        eur_to_czk: float,
    ) -> Offer | None:
        link = tile.css_first("div.thumb a[href]")
        if link is None:
            return None
        href = (link.attributes.get("href") or "").strip()
        if not href:
            return None
        url = urllib.parse.urljoin(self.base_url, href)
        if not is_same_site(url, self._host):
            # Off-site href: never fetched or shown; the offer keeps the shop's own URL.
            url = self.base_url

        header = tile.css_first("a.header")
        visible_name = (
            " ".join(unescape(header.text(strip=True)).split())
            if header is not None
            else ""
        )
        title = " ".join(
            unescape(link.attributes.get("title") or visible_name).split()
        )
        card_name, edition, foil = self._split_name_edition_foil(title)
        if not card_name:
            card_name = visible_name
        if not card_name:
            return None

        price_node = tile.css_first("div.price-display span.nowrap")
        price_eur = (
            self._parse_price_eur(price_node.text(strip=True))
            if price_node is not None
            else None
        )
        if price_eur is None:
            return None

        stock_qty = 1 if tile.css_first("a.button.cta.cart.buy") else 0
        # The buy button only says "in stock"; the quantity is invented.
        stock_exact = stock_qty == 0
        shop_ref = self._product_id(url, tile)
        return Offer(
            shop=self.shop_id,
            card_name=card_name,
            edition=edition,
            set_code=None,
            condition=Condition.NM,
            language=None,
            foil=foil,
            price_czk=round(price_eur * eur_to_czk, 2),
            price_native=price_eur,
            currency="EUR",
            stock_qty=stock_qty,
            stock_exact=stock_exact,
            url=url,
            shop_ref=shop_ref,
        )

    async def _enrich_offers(
        self,
        offers: list[Offer],
        eur_to_czk: float,
        deadline: Deadline | None = None,
    ) -> None:
        """Fill offers from their detail pages; none is started once the shared
        ``deadline`` has passed (offers already enriched are kept)."""
        if not offers:
            return
        deadline = deadline or Deadline()
        client = await get_client()

        async def enrich_one(offer: Offer) -> None:
            try:
                if not is_same_site(offer.url, self._host):
                    return
                async with host_slot(self._host):
                    if deadline.passed():
                        return
                    response = await client.get(
                        offer.url,
                        follow_redirects=False,  # a redirect must not lead off the shop
                    )
                response.raise_for_status()
                self._apply_detail(offer, response.text, eur_to_czk)
            except Exception:  # noqa: BLE001 - detail enrichment is best-effort
                return

        await deadline.gather([enrich_one(offer) for offer in offers])

    def _parse_detail(
        self,
        html: str,
        url: str | None = None,
        listing_stock_qty: int = 0,
        eur_to_czk: float | None = None,
    ) -> Offer | None:
        rate = self._eur_to_czk if eur_to_czk is None else eur_to_czk
        tree = HTMLParser(html)
        product: dict[str, Any] | None = None
        for node in tree.css('script[type="application/ld+json"]'):
            try:
                payload = json.loads(node.text())
            except (json.JSONDecodeError, TypeError):
                continue
            product = self._find_product(payload)
            if product is not None:
                break
        if product is None:
            return None

        offers_data = product.get("offers")
        if isinstance(offers_data, list):
            offers_data = next(
                (value for value in offers_data if isinstance(value, dict)),
                None,
            )
        if not isinstance(offers_data, dict):
            return None
        try:
            price_eur = float(offers_data.get("price"))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(price_eur) or price_eur < 0:
            return None

        raw_name = " ".join(str(product.get("name") or "").split())
        card_name, parsed_edition, foil = self._split_name_edition_foil(raw_name)
        edition = " ".join(str(product.get("category") or "").split()) or parsed_edition
        detail_url = str(offers_data.get("url") or url or "").strip()
        if not is_same_site(detail_url, self._host):
            detail_url = url if url and is_same_site(url, self._host) else self.base_url
        if not card_name or not detail_url:
            return None
        availability = str(offers_data.get("availability") or "").casefold()
        stock_exact = True
        if availability.endswith("outofstock"):
            stock_qty = 0
        elif availability.endswith("instock"):
            stock_qty = 1
            stock_exact = False
        else:
            stock_qty = listing_stock_qty
            stock_exact = listing_stock_qty == 0
        sku = product.get("sku")
        return Offer(
            shop=self.shop_id,
            card_name=card_name,
            edition=edition,
            set_code=None,
            condition=Condition.NM,
            language=None,
            foil=foil,
            price_czk=round(price_eur * rate, 2),
            price_native=price_eur,
            currency="EUR",
            stock_qty=stock_qty,
            stock_exact=stock_exact,
            url=detail_url,
            shop_ref=str(sku) if sku is not None else None,
        )

    def _apply_detail(
        self,
        offer: Offer,
        html: str,
        eur_to_czk: float,
    ) -> None:
        detail = self._parse_detail(
            html,
            offer.url,
            offer.stock_qty,
            eur_to_czk,
        )
        if detail is None:
            return
        offer.card_name = detail.card_name
        offer.edition = detail.edition
        offer.condition = detail.condition
        offer.foil = detail.foil
        offer.price_czk = detail.price_czk
        offer.price_native = detail.price_native
        offer.currency = detail.currency
        offer.stock_qty = detail.stock_qty
        offer.stock_exact = detail.stock_exact
        offer.shop_ref = detail.shop_ref

    @classmethod
    def _split_name_edition_foil(
        cls,
        raw: str,
    ) -> tuple[str, str | None, bool]:
        value = raw.strip()
        if value.casefold().startswith(_TITLE_PREFIX.casefold()):
            value = value[len(_TITLE_PREFIX):].strip()
        if " - " in value:
            name, edition = value.rsplit(" - ", 1)
            edition = edition.strip() or None
        else:
            name, edition = value, None
        foil = bool(_FOIL_RE.search(name))
        name = _FOIL_RE.sub("", name).strip()
        name = _COLLECTOR_RE.sub("", name).strip()
        return name, edition, foil

    @staticmethod
    def _parse_price_eur(text: str) -> float | None:
        raw = (
            unescape(text)
            .replace("\u00a0", "")
            .replace(" ", "")
            .replace("€", "")
            .strip()
        )
        if not raw:
            return None
        if "," in raw:
            raw = raw.replace(".", "").replace(",", ".")
        try:
            value = float(raw)
        except ValueError:
            return None
        return value if math.isfinite(value) and value >= 0 else None

    @staticmethod
    def _product_id(url: str, tile: Node) -> str | None:
        tail = urllib.parse.urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
        if tail.isdigit():
            return tail
        id_node = tile.css_first("div.name a.list.toggle[data-id]")
        if id_node is None:
            return None
        value = (id_node.attributes.get("data-id") or "").strip()
        return value if value.isdigit() else None

    @classmethod
    def _find_product(cls, payload: Any) -> dict[str, Any] | None:
        if isinstance(payload, dict):
            if payload.get("@type") == "Product":
                return payload
            graph = payload.get("@graph")
            if graph is not None:
                return cls._find_product(graph)
        if isinstance(payload, list):
            for item in payload:
                product = cls._find_product(item)
                if product is not None:
                    return product
        return None
