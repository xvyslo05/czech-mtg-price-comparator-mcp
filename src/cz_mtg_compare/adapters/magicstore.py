"""Magic Store (magicstore.it): WordPress + WooCommerce (Woostify theme).

Two endpoints, both allowed by robots.txt:

1. The site search ``/?s=<name>&post_type=product`` (HTML). It is the only
   search that matches the *English* card name: singles carry an Italian title
   and the English name in a ``meta-custom-englishName`` span (the Store API
   ``search`` looks at titles only and finds nothing for "Sol Ring"). A
   result row is one *printing* (a variable product); it shows set, English
   name and a coarse in-stock class, but no price.
2. The WooCommerce Store API ``/wp-json/wc/store/v1/products?type=variation&
   parent=<ids>``: one request lists the variations (condition x language x
   foil, one row per stock lot) of all matched printings with price and stock.

A search costs 1 HTML page + 1 variations request (a full 50-row page is
followed by at most 2 further pages, the variations by at most 2 further pages).
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import unicodedata
import urllib.parse
from dataclasses import dataclass
from html import unescape
from typing import Any

import httpx
from selectolax.parser import HTMLParser, Node

from .. import fx
from ..filters import filter_playable
from ..http_client import get_client, host_slot, is_same_site
from ..models import Offer, SearchQuery
from ..normalize import normalize_condition
from ..scryfall import ScryfallClient
from .base import Deadline, ShopAdapter

BASE = "https://www.magicstore.it"
HOST = "www.magicstore.it"
VARIATIONS_URL = f"{BASE}/wp-json/wc/store/v1/products"
DEFAULT_EUR_TO_CZK = fx.STATIC_DEFAULTS["EUR"]

MAX_SEARCH_PAGES = 3
MAX_VARIATION_PAGES = 3
MAX_PARENTS = 50  # printings whose variations are fetched in one request
# Upper bound for the Scryfall name lookup (resolve + printed names); on timeout
# the search falls back to the literal query name.
SCRYFALL_TIMEOUT_S = 6.0
VARIATIONS_PER_PAGE = 100

# Both categories mark a Magic single: "Carte Singole" (all games) and
# "Magic the Gathering" (slug magic-single). Sealed product, Yu-Gi-Oh!,
# Pokemon... lack one of them.
_SINGLE_CLASSES = frozenset({"product_cat-carte-singole", "product_cat-magic-single"})
_PRODUCT_ID_RE = re.compile(r"(?:^|\s)post-(\d+)(?:\s|$)")
# Collector number the shop appends to the set: "Bloomburrow <n.44>".
_SET_NUMBER_RE = re.compile(r"\s*<n\.[^>]*>\s*$")
# Printing decoration of the English name: "Sol Ring (V.2)".
_VARIANT_SUFFIX_RE = re.compile(r"\s*\([^)]*\)\s*$")
_STOCK_QTY_RE = re.compile(r"(\d+)")
_TOKEN_RE = re.compile(r"[a-z0-9]+")

log = logging.getLogger(__name__)

# The HTML search answers with ~1 MB; the shared client default (10 s read) is
# too tight. The aggregator enforces its own 20 s per-shop ceiling.
_SHOP_TIMEOUT = httpx.Timeout(18.0, connect=5.0)


def _norm_name(name: str) -> str:
    """Accent-, case- and punctuation-insensitive card name key.

    Double-faced / split names collapse to `front // back` regardless of how
    the source spaces the slashes.
    """
    folded = unicodedata.normalize("NFKD", unescape(name)).casefold()
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    parts = [" ".join(_TOKEN_RE.findall(p)) for p in re.split(r"/+", folded)]
    return " // ".join(p for p in parts if p)


@dataclass(frozen=True)
class _Printing:
    """One search-result row: a printing (variable product) of one card."""

    product_id: int
    title: str  # Italian printed name
    english_name: str | None  # English name without the "(V.n)" decoration
    edition: str | None
    in_stock: bool  # the row's coarse class; variations carry the real stock


class MagicStoreAdapter(ShopAdapter):
    shop_id = "magicstore"
    base_url = BASE
    supports_login = False
    supports_cart = False
    supports_watchlist = False

    def __init__(
        self,
        *,
        eur_to_czk: float | None = None,
        scryfall: ScryfallClient | None = None,
    ) -> None:
        self._scryfall = scryfall
        self._eur_to_czk_override = eur_to_czk
        self._eur_to_czk = fx.rate_to_czk_nolive(
            "EUR",
            override=eur_to_czk,
        )

    def _search_url(self, query: SearchQuery, page: int = 1) -> str:
        params = urllib.parse.urlencode({"s": query.name, "post_type": "product"})
        prefix = f"{BASE}/page/{page}/" if page > 1 else f"{BASE}/"
        return f"{prefix}?{params}"

    def _variations_url(self, parent_ids: list[int], page: int = 1) -> str:
        params: dict[str, Any] = {
            "type": "variation",
            "parent": ",".join(str(i) for i in parent_ids),
            "per_page": VARIATIONS_PER_PAGE,
        }
        if page > 1:
            params["page"] = page
        return f"{VARIATIONS_URL}?{urllib.parse.urlencode(params, safe=',')}"

    def _scryfall_client(self) -> ScryfallClient:
        if self._scryfall is None:
            self._scryfall = ScryfallClient()
        return self._scryfall

    async def _known_names(self, query: SearchQuery) -> tuple[set[str], str]:
        """Normalized English + printed names for the queried card.

        Returns (name keys, canonical English display name). Lookup failures
        degrade to the literal query name only: precision over recall.
        """
        keys = {_norm_name(query.name)}
        canonical = query.name

        async def lookup() -> tuple[str, set[str]] | None:
            client = self._scryfall_client()
            info = await client.resolve(query.name)
            if info is None or not info.name:
                return None
            found = {info.name, *info.printed_names.values()}
            found.update(await client.printed_names(info.name))
            return info.name, found

        try:
            # Own client without the service's backoff: a Scryfall slowdown must
            # not eat the shop's time budget before the shop is even asked.
            result = await asyncio.wait_for(lookup(), SCRYFALL_TIMEOUT_S)
        except TimeoutError:
            log.warning(
                "magicstore: scryfall name lookup exceeded %.0fs, using the literal name",
                SCRYFALL_TIMEOUT_S,
            )
            return keys, canonical
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("magicstore: scryfall name lookup failed: %r", exc)
            return keys, canonical
        if result is None:
            return keys, canonical
        canonical, names = result
        for name in names:
            keys.add(_norm_name(name))
            if "//" in name:
                keys.add(_norm_name(name.split("//", 1)[0]))
        keys.discard("")
        return keys, canonical

    async def search(self, query: SearchQuery) -> list[Offer]:
        deadline = Deadline()

        async def rate() -> float:
            if self._eur_to_czk_override is not None:
                return self._eur_to_czk
            return await fx.rate_to_czk("EUR")

        async def fetch_printings(names: set[str]) -> list[_Printing]:
            client = await get_client()
            printings: list[_Printing] = []
            for page in range(1, MAX_SEARCH_PAGES + 1):
                if page > 1 and deadline.passed():
                    break  # slow shop: answer with the pages read so far
                async with host_slot(HOST):
                    response = await client.get(
                        self._search_url(query, page), timeout=_SHOP_TIMEOUT
                    )
                response.raise_for_status()
                rows, has_next = self._parse_rows(response.text)
                matched = [r for r in rows if self._row_matches(r, names)]
                printings.extend(matched)
                if not (has_next and matched):
                    break
            return printings

        # FX resolves while the shop is asked; the names are needed first
        # because they decide which result rows (and pages) count.
        names_task = asyncio.ensure_future(self._known_names(query))
        rate_task = asyncio.ensure_future(rate())
        try:
            names, canonical = await names_task
            printings = await fetch_printings(names)
            wanted = [
                p for p in printings if p.in_stock or not query.in_stock_only
            ][:MAX_PARENTS]
            variations = (
                await self._fetch_variations(
                    [p.product_id for p in wanted], deadline
                )
                if wanted
                else []
            )
            eur_to_czk = await rate_task
        finally:
            for task in (names_task, rate_task):
                task.cancel()
        return self._build_offers(wanted, variations, query, eur_to_czk, canonical)

    async def parse(self, html: str, query: SearchQuery) -> list[Offer]:
        """Parse a pre-fetched search page. The page carries no variation
        prices (condition, language, foil, price and stock come from the Store
        API), so this yields no offers by itself; use ``search``. Kept for the
        shared adapter contract (empty and garbage input give ``[]``)."""
        names, canonical = await self._known_names(query)
        rows, _ = self._parse_rows(html)
        wanted = [r for r in rows if self._row_matches(r, names)]
        return self._build_offers(wanted, [], query, self._eur_to_czk, canonical)

    async def _fetch_variations(
        self, parent_ids: list[int], deadline: Deadline
    ) -> list[dict[str, Any]]:
        client = await get_client()
        variations: list[dict[str, Any]] = []
        for page in range(1, MAX_VARIATION_PAGES + 1):
            if page > 1 and deadline.passed():
                break
            async with host_slot(HOST):
                response = await client.get(
                    self._variations_url(parent_ids, page),
                    headers={"Accept": "application/json"},
                    timeout=_SHOP_TIMEOUT,
                )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list):
                raise ValueError("magicstore: variations payload is not a list")
            variations.extend(v for v in payload if isinstance(v, dict))
            total_pages = _int(response.headers.get("X-WP-TotalPages"), 1)
            if page >= (total_pages or 1):
                break
        return variations

    def _parse_rows(self, html: str) -> tuple[list[_Printing], bool]:
        """Magic-single rows of the results list plus whether a next page
        exists. The page's other ``ul.products`` (featured carousels) sit
        outside ``main`` and are ignored."""
        main = HTMLParser(html).css_first("main.site-main")
        if main is None:
            return [], False
        rows = [r for r in map(self._parse_row, main.css("li.product")) if r]
        return rows, main.css_first("a.next") is not None

    @staticmethod
    def _parse_row(item: Node) -> _Printing | None:
        classes = (item.attributes.get("class") or "").split()
        if not _SINGLE_CLASSES.issubset(classes):
            return None  # sealed product, other card games, books...
        id_match = _PRODUCT_ID_RE.search(" ".join(classes))
        title_node = item.css_first("h2.woocommerce-loop-product__title")
        if id_match is None or title_node is None:
            return None
        title = " ".join(unescape(title_node.text(strip=True)).split())
        if not title:
            return None
        english_node = item.css_first("span.meta-custom-englishName")
        english = (
            _VARIANT_SUFFIX_RE.sub("", " ".join(english_node.text(strip=True).split()))
            if english_node is not None
            else ""
        )
        set_node = item.css_first("span.meta-custom-set")
        edition = (
            _SET_NUMBER_RE.sub("", " ".join(set_node.text(strip=True).split()))
            if set_node is not None
            else ""
        )
        return _Printing(
            product_id=int(id_match.group(1)),
            title=title,
            english_name=english or None,
            edition=edition or None,
            in_stock="instock" in classes,
        )

    @staticmethod
    def _row_matches(row: _Printing, names: set[str]) -> bool:
        """The site search is fuzzy (Sol Ring also finds Solcaflutti Audace and
        "Art Series: ..." cards): accept a row only when its English name, or
        failing that its Italian title, equals a known name of the card."""
        if row.english_name is not None:
            return _norm_name(row.english_name) in names
        return _norm_name(row.title) in names

    def _build_offers(
        self,
        printings: list[_Printing],
        variations: list[dict[str, Any]],
        query: SearchQuery,
        eur_to_czk: float,
        canonical: str,
    ) -> list[Offer]:
        by_id = {p.product_id: p for p in printings}
        edition_filter = (query.edition or "").strip().casefold() or None
        offers: list[Offer] = []
        for variation in variations:
            printing = by_id.get(_int(variation.get("parent"), -1) or -1)
            if printing is None:
                continue
            if edition_filter and (
                not printing.edition
                or edition_filter not in printing.edition.casefold()
            ):
                continue
            offer = self._variation_offer(variation, printing, eur_to_czk, canonical)
            if offer is None:
                continue
            if query.in_stock_only and offer.stock_qty <= 0:
                continue
            offers.append(offer)
        return offers if query.include_non_playable else filter_playable(offers)

    @staticmethod
    def _variation_offer(
        variation: dict[str, Any],
        printing: _Printing,
        eur_to_czk: float,
        canonical: str,
    ) -> Offer | None:
        url = str(variation.get("permalink") or "").strip()
        # Attributes live in the permalink query (machine slugs). A cart URL
        # (`add-to-cart=`, disallowed by robots.txt) is never used.
        if not url or "add-to-cart" in url or not is_same_site(url, HOST):
            return None
        attrs = {
            key: values[0]
            for key, values in urllib.parse.parse_qs(
                urllib.parse.urlsplit(url).query
            ).items()
            if values
        }
        # Altered and signed cards are collectibles, not the plain single.
        if (
            attrs.get("attribute_pa_isaltered") == "yes"
            or attrs.get("attribute_pa_issigned") == "yes"
        ):
            return None

        prices = variation.get("prices")
        prices = prices if isinstance(prices, dict) else {}
        price_eur = _minor_units(
            prices.get("price"), _int(prices.get("currency_minor_unit"), 2)
        )
        if price_eur is None or price_eur <= 0:
            return None

        stock_qty = 0
        stock_exact = True
        if variation.get("is_in_stock"):
            availability = variation.get("stock_availability")
            text = (
                str(availability.get("text") or "")
                if isinstance(availability, dict)
                else ""
            )
            match = _STOCK_QTY_RE.search(text)
            quantity = (
                int(match.group(1))
                if match
                else _int(variation.get("low_stock_remaining"), 0)
            )
            if quantity and quantity > 0:
                stock_qty = quantity
            else:
                stock_qty, stock_exact = 1, False  # in stock, count not stated

        language = (attrs.get("attribute_pa_language") or "").replace("_", " ")
        variation_id = _int(variation.get("id"))
        return Offer(
            shop="magicstore",
            card_name=printing.english_name or canonical,
            edition=printing.edition,
            set_code=None,
            condition=normalize_condition(attrs.get("attribute_pa_condition")),
            language=language or None,
            foil=attrs.get("attribute_pa_isfoil") == "yes",
            price_czk=round(price_eur * eur_to_czk, 2),
            price_native=price_eur,
            currency="EUR",
            stock_qty=stock_qty,
            stock_exact=stock_exact,
            url=url,
            shop_ref=str(variation_id) if variation_id else None,
        )


def _int(value: Any, default: int | None = None) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _minor_units(value: Any, minor_unit: int | None) -> float | None:
    """Store API prices are integer strings in minor units ("228" = 2.28)."""
    try:
        amount = float(value) / 10 ** (2 if minor_unit is None else minor_unit)
    except (TypeError, ValueError):
        return None
    return amount if math.isfinite(amount) and amount >= 0 else None
