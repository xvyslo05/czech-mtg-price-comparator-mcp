import logging
import os

from .arcanainn import ArcanaInnAdapter
from .axionnow import AxionNowAdapter
from .base import ShopAdapter
from .bazaargames import BazaarGamesAdapter
from .blacklotus import BlackLotusAdapter
from .cardmarket import CardmarketAdapter, MkmCredentials
from .cernyrytir import CernyRytirAdapter
from .faraos import FaraosAdapter
from .jkentertainment import JkEntertainmentAdapter
from .magiccorporation import MagicCorporationAdapter
from .magicmadhouse import MagicMadhouseAdapter
from .magicstore import MagicStoreAdapter
from .manaleak import ManaleakAdapter
from .mtgspot import MtgspotAdapter
from .najada import NajadaAdapter
from .playin import PlayinAdapter
from .rishada import RishadaAdapter
from .threeforone import ThreeForOneAdapter
from .tolarie import TolarieAdapter
from .traderonline import TraderOnlineAdapter
from .untap import UntapAdapter

__all__ = [
    "DISABLED_SHOPS_ENV",
    "ArcanaInnAdapter",
    "AxionNowAdapter",
    "BazaarGamesAdapter",
    "BlackLotusAdapter",
    "CardmarketAdapter",
    "CernyRytirAdapter",
    "FaraosAdapter",
    "JkEntertainmentAdapter",
    "MagicCorporationAdapter",
    "MagicMadhouseAdapter",
    "MagicStoreAdapter",
    "ManaleakAdapter",
    "MkmCredentials",
    "MtgspotAdapter",
    "NajadaAdapter",
    "PlayinAdapter",
    "RishadaAdapter",
    "ShopAdapter",
    "ThreeForOneAdapter",
    "TolarieAdapter",
    "TraderOnlineAdapter",
    "UntapAdapter",
    "build_default_adapters",
]

DISABLED_SHOPS_ENV = "CZ_MTG_DISABLED_SHOPS"

log = logging.getLogger(__name__)


def _disabled_from_env() -> set[str]:
    raw = os.environ.get(DISABLED_SHOPS_ENV, "")
    return {s.strip().lower() for s in raw.split(",") if s.strip()}


def build_default_adapters() -> list[ShopAdapter]:
    """Adapters enabled by default. Adapters are added here as they come online.

    Cardmarket is only included when its OAuth1 credentials are present in the
    environment; otherwise it's silently dropped to avoid useless 401s.

    Shops listed in the ``CZ_MTG_DISABLED_SHOPS`` env var (comma-separated, case
    insensitive — e.g. ``CZ_MTG_DISABLED_SHOPS=blacklotus,untap``) are removed
    here so they never even get instantiated. Useful for users who have a
    standing reason to never query a particular shop.
    """
    # Disabled by default since 2026-11-26 (adapters kept; re-enable by adding
    # the line back): MagicMadhouseAdapter() - Cloudflare blocks the client's
    # TLS fingerprint, every search errors; JkEntertainmentAdapter() - the shop
    # dropped MTG singles.
    # Disabled by default since 2026-12-11 (adapters kept, same way):
    # - BazaarGamesAdapter() for bazaarofmagic - with the honest User-Agent the
    #   first request is 200 and every next one 429 (Cloudflare rate-limits
    #   non-browser agents); not supported for now, the shop is not being
    #   contacted (owner decision 2026-12-12).
    # - BazaarGamesAdapter() for spellenwinkel - the shop has no Magic singles
    #   catalog, it always returns 0 offers (same 429 finding as above).
    # Disabled by default since 2026-12-12 (adapter kept, same way):
    # PlayinAdapter() - the shop's terms of sale (section 19.1) restrict
    # automated access and stock monitoring (owner decision).
    # Disabled by default since 2026-12-21 (adapter kept, same way):
    # MagicStoreAdapter() - the shop answers every request from the production
    # server with HTTP 403 (and was unreachable from a test machine on
    # 2026-12-12); paused until that is resolved (owner decision). The catalog
    # marks it long_term_unavailable, so the web shows it greyed out.
    # Disabled by default since 2026-12-26 (adapters kept, same way):
    # AxionNowAdapter() and ThreeForOneAdapter() - both shops answer product
    # pages with HTTP 429 (Retry-After: 60) to our client on the first request
    # (verified 2026-12-26 from the production server and a second network;
    # Axion Now rate-limited since at least the 2026-11-26 health audit), and
    # the search suggest endpoint alone has no per-variant price, condition or
    # foil. Re-enable after the shop agrees. The catalog marks both
    # long_term_unavailable.
    candidates: list[ShopAdapter] = [
        TolarieAdapter(),
        NajadaAdapter(),
        BlackLotusAdapter(),
        CernyRytirAdapter(),
        RishadaAdapter(),
        UntapAdapter(),
        MtgspotAdapter(),
        MagicCorporationAdapter(),
        TraderOnlineAdapter(),
        ArcanaInnAdapter(),
        FaraosAdapter(),
        ManaleakAdapter(),
    ]
    creds = MkmCredentials.from_env()
    if creds is not None:
        candidates.append(CardmarketAdapter(credentials=creds))

    disabled = _disabled_from_env()
    if not disabled:
        return candidates

    kept: list[ShopAdapter] = []
    dropped: list[str] = []
    for adapter in candidates:
        if adapter.shop_id.lower() in disabled:
            dropped.append(adapter.shop_id)
        else:
            kept.append(adapter)
    if dropped:
        log.info("disabled adapters via %s: %s", DISABLED_SHOPS_ENV, ", ".join(dropped))
    return kept
