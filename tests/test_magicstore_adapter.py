from __future__ import annotations

import httpx
import pytest
import respx

from cz_mtg_compare.adapters.magicstore import (
    DEFAULT_EUR_TO_CZK,
    MagicStoreAdapter,
)
from cz_mtg_compare.models import Condition, SearchQuery
from cz_mtg_compare.scryfall import ScryfallClient

NAMED = "https://api.scryfall.com/cards/named"
SEARCH = "https://api.scryfall.com/cards/search"


def _card(name: str) -> dict:
    return {"object": "card", "name": name, "oracle_id": "o", "lang": "en"}


def _it_list(*printed: str) -> dict:
    return {
        "object": "list",
        "data": [{"lang": "it", "printed_name": n} for n in printed],
    }


@pytest.fixture(autouse=True)
def scryfall_mock():
    with respx.mock(assert_all_called=False) as mock:
        mock.get(NAMED, params={"fuzzy": "Lightning Bolt"}).mock(
            return_value=httpx.Response(200, json=_card("Lightning Bolt"))
        )
        mock.get(NAMED, params={"fuzzy": "Sol Ring"}).mock(
            return_value=httpx.Response(200, json=_card("Sol Ring"))
        )
        mock.get(SEARCH).mock(
            side_effect=lambda req: httpx.Response(
                200,
                json=_it_list("Fulmine")
                if "Lightning Bolt" in req.url.params["q"]
                else _it_list("Anello Solare"),
            )
        )
        yield mock


@pytest.fixture
def adapter(tmp_path) -> MagicStoreAdapter:
    return MagicStoreAdapter(
        eur_to_czk=25.0, scryfall=ScryfallClient(cache_dir=tmp_path)
    )


@pytest.mark.asyncio
async def test_parses_italian_lightning_bolt_results(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("magicstore_lightning_bolt.html"),
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )

    # The 5th row of the old capture, "EMERITUS OF CONFLICT // LIGHTNING BOLT",
    # is a different card and is now dropped.
    assert len(offers) == 4
    assert {offer.card_name for offer in offers} == {"Lightning Bolt"}
    for offer in offers:
        assert offer.shop == "magicstore"
        assert offer.url.startswith("https://www.magicstore.it/")
        assert offer.condition is Condition.NM
        assert offer.price_czk > 0
        assert offer.price_native is not None
        assert offer.currency == "EUR"


@pytest.mark.asyncio
async def test_foil_detection_from_sol_ring_fixture(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("magicstore_sol_ring.html"),
        SearchQuery(name="Sol Ring", in_stock_only=False),
    )

    foil = next(offer for offer in offers if offer.foil)
    assert foil.card_name == "Sol Ring"
    assert "foil" in foil.url


@pytest.mark.asyncio
async def test_in_stock_filter_and_unavailable_prices(load_fixture, adapter):
    html = load_fixture("magicstore_lightning_bolt.html")
    all_offers = await adapter.parse(
        html,
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )
    in_stock = await adapter.parse(
        html,
        SearchQuery(name="Lightning Bolt", in_stock_only=True),
    )

    assert len(in_stock) <= len(all_offers)
    assert all(offer.stock_qty > 0 for offer in in_stock)
    assert all("fulmine-37265" not in offer.url for offer in all_offers)


@pytest.mark.asyncio
async def test_eur_price_converted(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("magicstore_lightning_bolt.html"),
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )

    avatar = next(
        offer
        for offer in offers
        if offer.edition
        == "Magic: The Gathering | Avatar: The Last Airbender: Eternal"
    )
    assert avatar.price_czk == round(4.0 * 25.0, 2)


@pytest.mark.asyncio
async def test_shop_ref_is_numeric_cart_id(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("magicstore_lightning_bolt.html"),
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )

    assert all((offer.shop_ref or "").isdigit() for offer in offers)
    assert all("/ritiro/" not in offer.url for offer in offers)


@pytest.mark.asyncio
async def test_valutazione_buyback_is_not_a_sale_offer(
    load_fixture,
    adapter,
):
    offers = await adapter.parse(
        load_fixture("magicstore_lightning_bolt.html"),
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )

    assert all("fulmine-foil-35932" not in offer.url for offer in offers)
    assert all(offer.price_czk >= 100 for offer in offers)


@pytest.mark.asyncio
async def test_edition_filter_uses_italian_set_label(load_fixture, adapter):
    offers = await adapter.parse(
        load_fixture("magicstore_lightning_bolt.html"),
        SearchQuery(
            name="Lightning Bolt",
            edition="Avatar",
            in_stock_only=False,
        ),
    )

    assert len(offers) == 1
    assert offers[0].card_name == "Lightning Bolt"


def test_search_url_requires_mtg_singles_category(adapter):
    url = adapter._search_url(SearchQuery(name="Lightning Bolt"))  # noqa: SLF001
    assert url == (
        "https://www.magicstore.it/ricerca.php?"
        "q=Lightning+Bolt&id_cat=9"
    )


def test_invalid_shared_eur_env_falls_back(monkeypatch):
    monkeypatch.setenv("CZ_MTG_EUR_TO_CZK", "invalid")
    adapter = MagicStoreAdapter()
    assert adapter._eur_to_czk == DEFAULT_EUR_TO_CZK  # noqa: SLF001


@pytest.mark.asyncio
async def test_sol_ring_search_drops_fuzzy_neighbours(load_fixture, adapter):
    # Real capture of ricerca.php?q=Sol+Ring: 18 rows, only the ANELLO SOLARE /
    # SOL RING ones are the card; OFFERTA SOLENNE (Solemn Offering), SOLI
    # COCENTI, ISOLA ANELLO DI LUNA etc. are fuzzy-search noise.
    offers = await adapter.parse(
        load_fixture("magicstore_sol_ring_search.html"),
        SearchQuery(name="Sol Ring", in_stock_only=False),
    )

    assert len(offers) == 9
    assert {offer.card_name for offer in offers} == {"Sol Ring"}
    for offer in offers:
        assert "offerta-solenne" not in offer.url
        assert "solcaflutti" not in offer.url
        assert "soli-cocenti" not in offer.url
    assert any(offer.foil for offer in offers)


@pytest.mark.asyncio
async def test_row_with_english_printed_name_matches_without_italian(
    load_fixture, tmp_path, scryfall_mock
):
    # Italian list empty (404): the English `SOL RING` row still matches, the
    # Italian-only ANELLO SOLARE rows are dropped.
    scryfall_mock.get(SEARCH).mock(return_value=httpx.Response(404, json={}))
    adapter = MagicStoreAdapter(
        eur_to_czk=25.0, scryfall=ScryfallClient(cache_dir=tmp_path)
    )
    offers = await adapter.parse(
        load_fixture("magicstore_sol_ring_search.html"),
        SearchQuery(name="Sol Ring", in_stock_only=False),
    )

    assert [offer.url for offer in offers] == [
        "https://www.magicstore.it/-/sol-ring"
    ]


@pytest.mark.asyncio
async def test_unresolvable_card_drops_italian_rows(
    load_fixture, tmp_path, scryfall_mock
):
    scryfall_mock.get(NAMED, params={"fuzzy": "Sol Ring"}).mock(
        return_value=httpx.Response(404, json={"object": "error"})
    )
    adapter = MagicStoreAdapter(
        eur_to_czk=25.0, scryfall=ScryfallClient(cache_dir=tmp_path)
    )
    offers = await adapter.parse(
        load_fixture("magicstore_sol_ring_search.html"),
        SearchQuery(name="Sol Ring", in_stock_only=False),
    )

    # Only the row whose shop name equals the English query survives.
    assert [offer.url for offer in offers] == [
        "https://www.magicstore.it/-/sol-ring"
    ]
    assert not any("solenne" in offer.url for offer in offers)


@pytest.mark.asyncio
async def test_unknown_italian_name_and_no_english_row_returns_nothing(
    load_fixture, tmp_path, scryfall_mock
):
    scryfall_mock.get(NAMED, params={"fuzzy": "Lightning Bolt"}).mock(
        return_value=httpx.Response(500)
    )
    adapter = MagicStoreAdapter(
        eur_to_czk=25.0, scryfall=ScryfallClient(cache_dir=tmp_path)
    )
    offers = await adapter.parse(
        load_fixture("magicstore_lightning_bolt.html"),
        SearchQuery(name="Lightning Bolt", in_stock_only=False),
    )

    assert offers == []
