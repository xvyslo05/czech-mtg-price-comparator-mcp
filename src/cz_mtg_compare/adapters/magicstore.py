from __future__ import annotations

import asyncio
import logging
import math
import re
import unicodedata
import urllib.parse
from html import unescape

import httpx
from selectolax.parser import HTMLParser, Node

from .. import fx
from ..filters import filter_playable
from ..http_client import get_client, host_slot
from ..models import Condition, Offer, SearchQuery
from ..scryfall import API_BASE, ScryfallClient
from .base import ShopAdapter

BASE = "https://www.magicstore.it"
DEFAULT_EUR_TO_CZK = fx.STATIC_DEFAULTS["EUR"]
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

_PRICE_RE = re.compile(r"(\d[\d.,]*)")
_STOCK_RE = re.compile(r"\((\d+)\)")
# Variant decorations the shop appends: "NAME FOIL", "NAME - FOIL PROMO X",
# "NAME (BETA)". The base name must still equal a known card name.
_VARIANT_SUFFIX_RE = re.compile(r"\s+-\s+.*$|\s*\([^)]*\)\s*$|\s+foil\s*$", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9]+")

log = logging.getLogger(__name__)

# The shop answers a search in 4-10 s; the shared client default (10 s read)
# is too tight. The aggregator enforces its own 20 s per-shop ceiling.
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

    def _search_url(self, query: SearchQuery) -> str:
        params = {"q": query.name, "id_cat": 9}
        return f"{BASE}/ricerca.php?{urllib.parse.urlencode(params)}"

    def _scryfall_client(self) -> ScryfallClient:
        if self._scryfall is None:
            self._scryfall = ScryfallClient()
        return self._scryfall

    async def _known_names(self, query: SearchQuery) -> tuple[set[str], str]:
        """Normalized English + Italian printed names for the queried card.

        Returns (name keys, canonical English display name). Lookup failures
        degrade to the literal query name only: precision over recall.
        """
        keys = {_norm_name(query.name)}
        canonical = query.name
        try:
            client = self._scryfall_client()
            info = await client.resolve(query.name)
            if info is None or not info.name:
                return keys, canonical
            canonical = info.name
            names = {canonical, *info.printed_names.values()}
            names.update(await self._italian_printed_names(client, canonical))
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("magicstore: scryfall name lookup failed: %r", exc)
            return keys, canonical
        for name in names:
            keys.add(_norm_name(name))
            if "//" in name:
                keys.add(_norm_name(name.split("//", 1)[0]))
        keys.discard("")
        return keys, canonical

    @staticmethod
    async def _italian_printed_names(
        client: ScryfallClient,
        canonical: str,
    ) -> list[str]:
        # Reuses the Scryfall client's disk cache and throttle; the client has
        # no multilingual lookup of its own (see report: proposed method).
        path = client._cache_path("it-printed", canonical)  # noqa: SLF001
        cached = client._read_cache(path)  # noqa: SLF001
        if cached is not None:
            return [n for n in cached.get("names", []) if isinstance(n, str)]
        await client._throttle()  # noqa: SLF001
        http = await get_client()
        async with host_slot("api.scryfall.com"):
            resp = await http.get(
                f"{API_BASE}/cards/search",
                params={
                    "q": f'!"{canonical}" lang:it',
                    "unique": "prints",
                },
                headers={"Accept": "application/json"},
            )
        if resp.status_code == 404:
            names: list[str] = []
        else:
            resp.raise_for_status()
            found: set[str] = set()
            for card in resp.json().get("data") or []:
                if card.get("lang") != "it":
                    continue
                if printed := card.get("printed_name"):
                    found.add(printed)
                faces = [
                    f.get("printed_name")
                    for f in card.get("card_faces") or []
                    if isinstance(f, dict)
                ]
                if faces and all(faces):
                    found.add(" // ".join(faces))
                    found.add(faces[0])
            names = sorted(found)
        client._write_cache(path, {"names": names})  # noqa: SLF001
        return names

    async def search(self, query: SearchQuery) -> list[Offer]:
        async def fetch() -> str:
            client = await get_client()
            async with host_slot("www.magicstore.it"):
                response = await client.get(
                    self._search_url(query),
                    headers={"User-Agent": BROWSER_USER_AGENT},
                    timeout=_SHOP_TIMEOUT,
                )
            response.raise_for_status()
            return response.text

        async def rate() -> float:
            if self._eur_to_czk_override is not None:
                return self._eur_to_czk
            return await fx.rate_to_czk("EUR")

        # The shop is the slow leg; resolve names and FX while it responds.
        html, (names, canonical), eur_to_czk = await asyncio.gather(
            fetch(), self._known_names(query), rate()
        )
        return self._parse(html, query, eur_to_czk, names, canonical)

    async def parse(self, html: str, query: SearchQuery) -> list[Offer]:
        names, canonical = await self._known_names(query)
        return self._parse(html, query, self._eur_to_czk, names, canonical)

    def _parse(
        self,
        html: str,
        query: SearchQuery,
        eur_to_czk: float,
        names: set[str],
        canonical: str,
    ) -> list[Offer]:
        tree = HTMLParser(html)
        edition_filter = (query.edition or "").strip().casefold() or None
        offers: list[Offer] = []

        for row in tree.css("div.s_item.clearfix"):
            offer = self._parse_row(row, eur_to_czk)
            if offer is None:
                continue
            # The site search is fuzzy (Sol Ring → OFFERTA SOLENNE) and rows
            # carry only the Italian name, so accept a row only when its name
            # equals a known English/Italian printed name of the queried card.
            if (
                _norm_name(offer.card_name) not in names
                and _norm_name(_VARIANT_SUFFIX_RE.sub("", offer.card_name))
                not in names
            ):
                continue
            # Offer has no field for the shop's printed name; surface the
            # English name (foil stays in `Offer.foil`).
            offer = offer.model_copy(update={"card_name": canonical})
            if edition_filter and (
                not offer.edition
                or edition_filter not in offer.edition.casefold()
            ):
                continue
            if query.in_stock_only and offer.stock_qty <= 0:
                continue
            offers.append(offer)

        return offers if query.include_non_playable else filter_playable(offers)

    def _parse_row(
        self,
        row: Node,
        eur_to_czk: float,
    ) -> Offer | None:
        name_node = row.css_first("h3 a[href]")
        if name_node is None:
            return None
        raw_name = " ".join(unescape(name_node.text(strip=True)).split())
        if not raw_name:
            image = row.css_first("a.s_thumb img[title]")
            raw_name = (
                " ".join(
                    unescape(image.attributes.get("title") or "").split()
                )
                if image is not None
                else ""
            )
        href = (name_node.attributes.get("href") or "").strip()
        if not raw_name or not href:
            return None

        edition_links = row.css("p.subcat-rel a")
        edition = (
            " ".join(unescape(edition_links[1].text(strip=True)).split()) or None
            if len(edition_links) >= 2
            else None
        )

        stock_icon = row.css_first('img[src*="semaforo"]')
        stock_src = (
            stock_icon.attributes.get("src") or ""
            if stock_icon is not None
            else ""
        )
        if "semaforo_0" in stock_src:
            stock_qty = 0
        else:
            stock_text = (
                unescape(stock_icon.parent.text(separator=" ", strip=True))
                if stock_icon is not None and stock_icon.parent is not None
                else ""
            )
            stock_match = _STOCK_RE.search(stock_text)
            stock_qty = int(stock_match.group(1)) if stock_match else 0
            if stock_qty == 0 and any(
                marker in stock_src
                for marker in ("semaforo_1", "semaforo_2")
            ):
                stock_qty = 1

        price_node = row.css_first("p.s_price")
        price_classes = (
            (price_node.attributes.get("class") or "").split()
            if price_node is not None
            else []
        )
        # Captured pages use `s_no_price` for unavailable rows, alongside an
        # optional `Valutazione` buyback amount. Neither is a current sale offer.
        if price_node is None or "s_no_price" in price_classes or stock_qty <= 0:
            return None
        price_eur = self._parse_price_eur(price_node.text(strip=True))
        if price_eur is None:
            return None

        cart = row.css_first(
            'a.s_button_add_to_cart[href*="/carrello/update.php"]'
        )
        shop_ref: str | None = None
        if cart is not None:
            value = (cart.attributes.get("rel") or "").strip()
            if value.isdigit():
                shop_ref = value
            else:
                values = urllib.parse.parse_qs(
                    urllib.parse.urlsplit(
                        cart.attributes.get("href") or ""
                    ).query
                ).get("id")
                if values and values[0].isdigit():
                    shop_ref = values[0]

        return Offer(
            shop="magicstore",
            card_name=raw_name,
            edition=edition,
            set_code=None,
            # `M`, `R`, `NC`, and `C` in the row are rarity codes, not grades.
            # Magic Store exposes no condition axis and sells a single NM grade.
            condition=Condition.NM,
            language=None,
            foil="foil" in raw_name.casefold(),
            price_czk=int(round(price_eur * eur_to_czk)),
            price_native=price_eur,
            currency="EUR",
            stock_qty=stock_qty,
            url=urllib.parse.urljoin(BASE, href),
            shop_ref=shop_ref,
        )

    @staticmethod
    def _parse_price_eur(text: str) -> float | None:
        match = _PRICE_RE.search(unescape(text).replace("\u00a0", " "))
        if match is None:
            return None
        raw = match.group(1)
        if "," in raw:
            raw = raw.replace(".", "").replace(",", ".")
        try:
            value = float(raw)
        except ValueError:
            return None
        return value if math.isfinite(value) and value >= 0 else None
