"""Static public metadata for supported shop identifiers."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from ..models import ALL_SHOPS, ShopId


class ShopCatalogEntry(BaseModel):
    shop: ShopId
    label: str
    country: str
    currency: str
    home_url: str
    enabled: bool
    notice: Literal["long_term_unavailable"] | None = None


# Shops that are paused for a long time (not just a failing request). The web
# shows them greyed out with a tooltip instead of hiding them, so people know
# why a familiar shop is missing. An operator who enables one gets no notice.
# spellenwinkel is deliberately absent: it has no Magic singles at all, so the
# web hides it like any other disabled shop.
LONG_TERM_UNAVAILABLE: frozenset[ShopId] = frozenset(
    {"bazaarofmagic", "magicstore", "axionnow", "threeforone"}
)

# Metadata is intentionally static. Runtime health belongs to per-request
# search results and is not inferred from this catalog.
_SHOP_METADATA: dict[ShopId, tuple[str, str, str, str]] = {
    "cernyrytir": ("Černý rytíř", "CZ", "CZK", "https://cernyrytir.cz"),
    "najada": ("Najáda", "CZ", "CZK", "https://najada.games"),
    "blacklotus": ("Black Lotus", "CZ", "CZK", "https://www.blacklotus.cz"),
    "tolarie": ("Tolarie", "CZ", "CZK", "https://www.tolarie.cz"),
    "rishada": ("Rishada", "CZ", "CZK", "https://www.rishada.cz"),
    "untap": ("Untap", "CZ", "CZK", "https://untap.cz"),
    "cardmarket": ("Cardmarket", "DE", "EUR", "https://www.cardmarket.com"),
    "axionnow": ("Axion Now", "GB", "GBP", "https://axionnow.com"),
    "mtgspot": ("MTGSpot", "PL", "PLN", "https://mtgspot.pl"),
    "magiccorporation": (
        "MagicCorporation",
        "FR",
        "EUR",
        "https://boutique.magiccorporation.com",
    ),
    "jkentertainment": (
        "JK Entertainment",
        "DE",
        "EUR",
        "https://www.jk-entertainment.de",
    ),
    "bazaarofmagic": ("Bazaar of Magic", "NL", "EUR", "https://www.bazaarofmagic.eu"),
    "spellenwinkel": ("Spellenwinkel", "NL", "EUR", "https://www.spellenwinkel.nl"),
    "traderonline": ("Trader-Online", "DE", "EUR", "https://trader-online.de"),
    "magicmadhouse": (
        "Magic Madhouse",
        "GB",
        "GBP",
        "https://magicmadhouse.co.uk",
    ),
    "magicstore": ("Magic Store", "IT", "EUR", "https://www.magicstore.it"),
    "arcanainn": ("Arcana Inn", "RO", "RON", "https://arcanainn.ro"),
    "playin": ("Play-in", "FR", "EUR", "https://www.play-in.com"),
    "threeforone": (
        "Three for One Trading",
        "AT",
        "EUR",
        "https://shop.threeforonetrading.com",
    ),
    "faraos": ("Faraos Cigarer", "DK", "DKK", "https://www.faraos.dk"),
    "manaleak": ("Manaleak", "GB", "GBP", "https://www.manaleak.com"),
}


def _metadata(shop: ShopId) -> tuple[str, str, str, str]:
    # A newly added adapter may land before its catalog row; describe it with
    # neutral placeholders instead of failing the whole catalog.
    return _SHOP_METADATA.get(shop, (shop, "EU", "EUR", ""))


def shop_catalog(enabled_shop_ids: list[ShopId] | set[ShopId]) -> list[ShopCatalogEntry]:
    """Return the complete static catalog with enabled derived from config."""
    enabled = set(enabled_shop_ids)
    entries = []
    for shop in ALL_SHOPS:
        label, country, currency, home_url = _metadata(shop)
        entries.append(
            ShopCatalogEntry(
                shop=shop,
                label=label,
                country=country,
                currency=currency,
                home_url=home_url,
                enabled=shop in enabled,
                notice=(
                    "long_term_unavailable"
                    if shop in LONG_TERM_UNAVAILABLE and shop not in enabled
                    else None
                ),
            )
        )
    return entries
