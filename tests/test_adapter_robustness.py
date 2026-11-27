"""Adapters must not crash on empty / malformed input — they should return []."""
from __future__ import annotations

import json

import pytest

from cz_mtg_compare.adapters.blacklotus import BlackLotusAdapter
from cz_mtg_compare.adapters.axionnow import AxionNowAdapter
from cz_mtg_compare.adapters.bazaargames import BazaarGamesAdapter
from cz_mtg_compare.adapters.cernyrytir import CernyRytirAdapter
from cz_mtg_compare.adapters.jkentertainment import JkEntertainmentAdapter
from cz_mtg_compare.adapters.magiccorporation import MagicCorporationAdapter
from cz_mtg_compare.adapters.magicmadhouse import MagicMadhouseAdapter
from cz_mtg_compare.adapters.magicstore import MagicStoreAdapter
from cz_mtg_compare.adapters.mtgspot import MtgspotAdapter
from cz_mtg_compare.adapters.najada import NajadaAdapter
from cz_mtg_compare.adapters.rishada import RishadaAdapter
from cz_mtg_compare.adapters.tolarie import TolarieAdapter
from cz_mtg_compare.adapters.traderonline import TraderOnlineAdapter
from cz_mtg_compare.adapters.untap import UntapAdapter
from cz_mtg_compare.models import SearchQuery

HTML_ADAPTER_FACTORIES = [
    TolarieAdapter,
    BlackLotusAdapter,
    CernyRytirAdapter,
    RishadaAdapter,
    UntapAdapter,
    MagicCorporationAdapter,
    JkEntertainmentAdapter,
    TraderOnlineAdapter,
    MagicMadhouseAdapter,
    MagicStoreAdapter,
    lambda: BazaarGamesAdapter(
        shop_id="bazaarofmagic",
        base_url="https://www.bazaarofmagic.eu",
    ),
    lambda: BazaarGamesAdapter(
        shop_id="spellenwinkel",
        base_url="https://www.spellenwinkel.nl",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "adapter_factory",
    HTML_ADAPTER_FACTORIES,
)
async def test_html_adapter_returns_empty_for_empty_html(adapter_factory):
    adapter = adapter_factory()
    offers = await adapter.parse("", SearchQuery(name="Lightning Bolt"))
    assert offers == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "adapter_factory",
    HTML_ADAPTER_FACTORIES,
)
async def test_html_adapter_handles_garbage_input(adapter_factory):
    adapter = adapter_factory()
    offers = await adapter.parse("<html><body>nothing useful</body></html>",
                                 SearchQuery(name="Lightning Bolt"))
    assert offers == []


@pytest.mark.asyncio
async def test_najada_adapter_handles_empty_payload():
    adapter = NajadaAdapter()
    offers = await adapter.parse(json.dumps({"results": []}),
                                 SearchQuery(name="Lightning Bolt"))
    assert offers == []


@pytest.mark.asyncio
async def test_najada_adapter_handles_missing_results_key():
    adapter = NajadaAdapter()
    offers = await adapter.parse(json.dumps({}),
                                 SearchQuery(name="Lightning Bolt"))
    assert offers == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "adapter",
    [AxionNowAdapter(), MtgspotAdapter()],
    ids=["axionnow", "mtgspot"],
)
@pytest.mark.parametrize("body", ["", "   ", "not json {{{", '"not a dict"', "[]", "null"])
async def test_new_json_adapters_handle_empty_or_malformed_body(adapter, body):
    offers = await adapter.parse(body, SearchQuery(name="Lightning Bolt"))
    assert offers == []


def test_axionnow_suggest_handles_wrong_product_field_types():
    adapter = AxionNowAdapter()
    payload = json.dumps(
        {
            "resources": {
                "results": {
                    "products": [
                        {
                            "type": 1,
                            "tags": ["Magic"],
                            "title": "Lightning Bolt (401) - CLB",
                            "handle": "mtg-singles-clb-lightningbolt-401",
                        }
                    ]
                }
            }
        }
    )

    products = adapter._parse_suggest(  # noqa: SLF001
        payload,
        SearchQuery(name="Lightning Bolt"),
    )
    assert products == []


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["", "   ", "not json {{{", '"not a dict"', "[]", "null"])
async def test_najada_adapter_handles_empty_or_malformed_body(body):
    """Empty / non-JSON / non-dict root must yield [] instead of raising."""
    adapter = NajadaAdapter()
    offers = await adapter.parse(body, SearchQuery(name="Lightning Bolt"))
    assert offers == []


@pytest.mark.asyncio
async def test_najada_adapter_skips_articles_without_price():
    adapter = NajadaAdapter()
    payload = {
        "results": [
            {
                "name": "Lightning Bolt",
                "expansion": {"localized_name": "M10", "short_code": "M10"},
                "articles": [
                    {"condition": "NM", "language_code": "EN"},  # no price fields
                    {
                        "condition": "NM",
                        "language_code": "EN",
                        "effective_price_czk": 50,
                        "total_availability": 1,
                        "additional_properties": {"is_foil": False},
                    },
                ],
            }
        ]
    }
    offers = await adapter.parse(json.dumps(payload),
                                 SearchQuery(name="Lightning Bolt", in_stock_only=False))
    assert len(offers) == 1
    assert offers[0].price_czk == 50


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "Krenko, Mob Boss",
        "Inventors' Fair",
        "Siege-Gang Commander",
        "Emeritus of Conflict // Lightning Bolt",
        "Sting, the Glinting Dagger",
    ],
)
async def test_tolarie_adapter_handles_special_characters_in_name(name):
    """Punctuation and split-card '//' must not break the search URL or filter."""
    adapter = TolarieAdapter()
    url = adapter._search_url(SearchQuery(name=name))  # noqa: SLF001
    # URL-encoded form should not contain raw spaces or '//' issues.
    assert " " not in url
    assert "%20" in url or "+" in url
