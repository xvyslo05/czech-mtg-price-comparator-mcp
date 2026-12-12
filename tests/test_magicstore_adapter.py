from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
import respx

from cz_mtg_compare import fx
from cz_mtg_compare.adapters.magicstore import (
    MagicStoreAdapter,
)
from cz_mtg_compare.http_client import USER_AGENT
from cz_mtg_compare.models import Condition, SearchQuery
from cz_mtg_compare.scryfall import ScryfallClient

NAMED = "https://api.scryfall.com/cards/named"
SEARCH = "https://api.scryfall.com/cards/search"
SHOP = "https://www.magicstore.it"
API = f"{SHOP}/wp-json/wc/store/v1/products"
FIXTURES = Path(__file__).parent / "fixtures" / "magicstore"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _card(name: str) -> dict:
    return {"object": "card", "name": name, "oracle_id": "o", "lang": "en"}


def _it_list(*printed: str) -> dict:
    return {
        "object": "list",
        "data": [{"lang": "it", "printed_name": n} for n in printed],
    }


def _variation(**overrides) -> dict:
    base = {
        "id": 900001,
        "parent": 288896,
        "permalink": (
            f"{SHOP}/-/anello-solare/?attribute_pa_condition=nm"
            "&attribute_pa_language=english&attribute_pa_isfoil=no"
            "&attribute_pa_isaltered=no&attribute_pa_issigned=no"
        ),
        "prices": {"price": "250", "currency_minor_unit": 2},
        "is_in_stock": True,
        "low_stock_remaining": None,
        "stock_availability": {"text": "3 disponibili", "class": "in-stock"},
    }
    base.update(overrides)
    return base


@pytest.fixture
def mock():
    with respx.mock(assert_all_called=False) as mock:
        mock.get(NAMED, params={"fuzzy": "Lightning Bolt"}).mock(
            return_value=httpx.Response(200, json=_card("Lightning Bolt"))
        )
        mock.get(NAMED, params={"fuzzy": "Sol Ring"}).mock(
            return_value=httpx.Response(200, json=_card("Sol Ring"))
        )
        mock.get(NAMED, params={"fuzzy": "Burst Lightning"}).mock(
            return_value=httpx.Response(200, json=_card("Burst Lightning"))
        )
        mock.get(NAMED, params={"fuzzy": "Counterspell"}).mock(
            return_value=httpx.Response(200, json=_card("Counterspell"))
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
def adapter(tmp_path, mock) -> MagicStoreAdapter:
    return MagicStoreAdapter(
        eur_to_czk=25.0, scryfall=ScryfallClient(cache_dir=tmp_path)
    )


async def _rows(adapter, fixture: str, name: str):
    names, _ = await adapter._known_names(SearchQuery(name=name))  # noqa: SLF001
    rows, has_next = adapter._parse_rows(_fixture(fixture))  # noqa: SLF001
    return [r for r in rows if adapter._row_matches(r, names)], has_next  # noqa: SLF001


# --- row parsing -----------------------------------------------------------


@pytest.mark.asyncio
async def test_sol_ring_rows_drop_fuzzy_neighbours_and_carousel(adapter, mock):
    rows, has_next = await _rows(adapter, "search_sol_ring.html", "Sol Ring")

    # 32 results: 30 Sol Ring printings, Solcaflutti Audace and Arixmetes are
    # fuzzy noise; the 6 books of the featured carousel are outside <main>.
    assert len(rows) == 30
    assert {r.english_name for r in rows} == {"Sol Ring"}
    assert {r.title for r in rows} == {"Anello Solare"}
    assert not has_next
    tarkir = next(r for r in rows if r.product_id == 271028)
    assert tarkir.edition == "Commander: Tarkir: La Dracotempesta"
    assert tarkir.in_stock is True
    fallout = next(r for r in rows if r.product_id == 290056)
    assert fallout.in_stock is False


@pytest.mark.asyncio
async def test_other_cards_with_the_name_inside_are_dropped(adapter, mock):
    rows, _ = await _rows(adapter, "search_lightning_bolt.html", "Lightning Bolt")

    # "Emeritus of Conflict // Lightning Bolt" and the Yu-Gi-Oh! "Lightning
    # Vortex" rows are other cards.
    assert {r.product_id for r in rows} == {268447, 245572}
    assert {r.edition for r in rows} == {
        "FINAL FANTASY Through the Ages",
        "Avatar: The Last Airbender: Eternal",
    }


@pytest.mark.asyncio
async def test_art_series_and_yugioh_rows_are_not_magic_singles(adapter, mock):
    rows, _ = await _rows(adapter, "search_burst_lightning.html", "Burst Lightning")

    assert {r.product_id for r in rows} == {275269, 236843, 236999, 236921}
    # (V.n) printing decoration is stripped from the English name.
    assert {r.english_name for r in rows} == {"Burst Lightning"}


@pytest.mark.asyncio
async def test_counterspell_matches_through_english_name(adapter, mock):
    rows, _ = await _rows(adapter, "search_counterspell.html", "Counterspell")

    assert len(rows) == 4
    assert {r.title for r in rows} == {"Contromagia"}
    assert not any(r.in_stock for r in rows)


def test_non_single_rows_and_pagination(adapter):
    rows, has_next = adapter._parse_rows(  # noqa: SLF001
        _fixture("search_forest_page1_first6rows.html")
    )

    assert has_next is True
    assert all(r.english_name or r.title for r in rows)
    # Books, comics and other products among the results are not singles.
    assert len(rows) < 6


@pytest.mark.asyncio
async def test_italian_title_matches_when_english_name_missing(
    adapter, mock, tmp_path
):
    html = re.sub(
        r'<span class="meta-custom-englishName">[^<]*</span>',
        "",
        _fixture("search_sol_ring.html"),
    )
    rows, _ = adapter._parse_rows(html)  # noqa: SLF001
    assert all(r.english_name is None for r in rows if r.title == "Anello Solare")

    names, _ = await adapter._known_names(SearchQuery(name="Sol Ring"))  # noqa: SLF001
    assert any(adapter._row_matches(r, names) for r in rows)  # noqa: SLF001

    # Scryfall unavailable: no Italian name known, the Italian rows go.
    offline = MagicStoreAdapter(
        eur_to_czk=25.0, scryfall=ScryfallClient(cache_dir=tmp_path / "x")
    )
    mock.get(NAMED, params={"fuzzy": "Sol Ring"}).mock(
        return_value=httpx.Response(404, json={})
    )
    names, _ = await offline._known_names(SearchQuery(name="Sol Ring"))  # noqa: SLF001
    assert not any(offline._row_matches(r, names) for r in rows)  # noqa: SLF001


def test_search_urls(adapter):
    query = SearchQuery(name="Lightning Bolt")
    assert adapter._search_url(query) == (  # noqa: SLF001
        "https://www.magicstore.it/?s=Lightning+Bolt&post_type=product"
    )
    assert adapter._search_url(query, 2) == (  # noqa: SLF001
        "https://www.magicstore.it/page/2/?s=Lightning+Bolt&post_type=product"
    )
    assert adapter._variations_url([1, 2, 3]) == (  # noqa: SLF001
        f"{API}?type=variation&parent=1,2,3&per_page=100"
    )
    assert adapter._variations_url([1], 2).endswith("&page=2")  # noqa: SLF001
    for url in (adapter._search_url(query), adapter._variations_url([1])):  # noqa: SLF001
        assert "add-to-cart" not in url
        assert "_category" not in url and "min_price" not in url


# --- full search (respx) ---------------------------------------------------


@pytest.mark.asyncio
async def test_search_sol_ring_end_to_end(adapter, mock):
    search = mock.get(f"{SHOP}/").mock(
        return_value=httpx.Response(200, text=_fixture("search_sol_ring.html"))
    )
    variations = mock.get(API).mock(
        return_value=httpx.Response(
            200,
            text=_fixture("variations_sol_ring.json"),
            headers={"X-WP-TotalPages": "1"},
        )
    )
    offers = await adapter.search(SearchQuery(name="Sol Ring"))

    assert search.call_count == 1 and variations.call_count == 1
    assert dict(search.calls[0].request.url.params) == {
        "s": "Sol Ring",
        "post_type": "product",
    }
    params = variations.calls[0].request.url.params
    assert params["type"] == "variation"
    parents = {int(p) for p in params["parent"].split(",")}
    # Only in-stock printings are asked for when in_stock_only (default).
    assert 290056 not in parents and 288896 in parents

    assert len(offers) == 14  # 18 variations, 4 sold out
    assert all(o.stock_qty > 0 for o in offers)
    assert {o.card_name for o in offers} == {"Sol Ring"}
    assert {o.currency for o in offers} == {"EUR"}
    assert all(o.url.startswith(f"{SHOP}/") for o in offers)
    assert all("add-to-cart" not in o.url for o in offers)
    assert all(o.condition is Condition.NM and not o.foil for o in offers)
    assert {o.language for o in offers} == {"EN", "IT"}

    cheapest = min(offers, key=lambda o: o.price_native)
    assert cheapest.price_native == 1.75
    assert cheapest.price_czk == round(1.75 * 25.0, 2)
    ixalan = next(o for o in offers if o.shop_ref == "288935")
    assert ixalan.price_native == 2.38
    assert ixalan.stock_qty == 19
    assert ixalan.stock_exact is True
    assert ixalan.language == "EN"
    assert ixalan.edition == "Commander: Banditi di Crocevia Tonante"
    assert ixalan.url.startswith(f"{SHOP}/-/anello-solare")


@pytest.mark.asyncio
async def test_every_request_uses_the_honest_user_agent(adapter, mock):
    search = mock.get(f"{SHOP}/").mock(
        return_value=httpx.Response(200, text=_fixture("search_sol_ring.html"))
    )
    variations = mock.get(API).mock(
        return_value=httpx.Response(200, text=_fixture("variations_sol_ring.json"))
    )
    await adapter.search(SearchQuery(name="Sol Ring"))

    for route in (search, variations):
        for call in route.calls:
            assert call.request.headers["user-agent"] == USER_AGENT
            assert "Mozilla/" not in call.request.headers["user-agent"]
    assert USER_AGENT.startswith("CardTutor/")


@pytest.mark.asyncio
async def test_foil_language_and_stock_of_burst_lightning(adapter, mock):
    mock.get(f"{SHOP}/").mock(
        return_value=httpx.Response(
            200, text=_fixture("search_burst_lightning.html")
        )
    )
    variations = mock.get(API).mock(
        return_value=httpx.Response(
            200, text=_fixture("variations_burst_lightning.json")
        )
    )
    offers = await adapter.search(
        SearchQuery(name="Burst Lightning", in_stock_only=False)
    )

    assert len(offers) == 6
    assert {o.card_name for o in offers} == {"Burst Lightning"}
    foil = [o for o in offers if o.foil]
    assert len(foil) == 3
    sold_out = next(o for o in offers if o.shop_ref == "275336")
    assert sold_out.stock_qty == 0
    assert sold_out.price_native == 0.49
    plain = next(o for o in offers if o.shop_ref == "305462")
    assert (plain.language, plain.foil, plain.stock_qty) == ("EN", False, 44)
    assert plain.edition == "I Segreti di Strixhaven: Archivio Mistico"
    # in_stock_only=False asks for the sold-out printings too.
    parents = variations.calls[0].request.url.params["parent"].split(",")
    assert "236999" in parents

    mock.get(f"{SHOP}/").mock(
        return_value=httpx.Response(
            200, text=_fixture("search_burst_lightning.html")
        )
    )
    variations = mock.get(API).mock(
        return_value=httpx.Response(
            200, text=_fixture("variations_burst_lightning.json")
        )
    )
    in_stock = await adapter.search(SearchQuery(name="Burst Lightning"))
    assert len(in_stock) == 5
    assert all(o.stock_qty > 0 for o in in_stock)
    assert "236999" not in variations.calls[-1].request.url.params["parent"]


@pytest.mark.asyncio
async def test_edition_filter(adapter, mock):
    mock.get(f"{SHOP}/").mock(
        return_value=httpx.Response(200, text=_fixture("search_sol_ring.html"))
    )
    mock.get(API).mock(
        return_value=httpx.Response(200, text=_fixture("variations_sol_ring.json"))
    )
    offers = await adapter.search(
        SearchQuery(name="Sol Ring", edition="Marvel Super Heroes")
    )

    assert offers
    assert {o.edition for o in offers} == {"Commander: Marvel Super Heroes"}


@pytest.mark.asyncio
async def test_out_of_stock_only_card_costs_one_request(adapter, mock):
    mock.get(f"{SHOP}/").mock(
        return_value=httpx.Response(
            200, text=_fixture("search_counterspell.html")
        )
    )
    variations = mock.get(API)
    offers = await adapter.search(SearchQuery(name="Counterspell"))

    assert offers == []
    assert variations.call_count == 0


@pytest.mark.asyncio
async def test_follows_next_page_while_rows_match(adapter, mock):
    page_one = _fixture("search_sol_ring.html").replace(
        "</main>",
        '<a class="next page-numbers" href="https://www.magicstore.it/page/2/'
        '?s=Sol+Ring&amp;post_type=product">Succ</a></main>',
    )
    first = mock.get(f"{SHOP}/").mock(
        return_value=httpx.Response(200, text=page_one)
    )
    second = mock.get(f"{SHOP}/page/2/").mock(
        return_value=httpx.Response(200, text=_fixture("search_counterspell.html"))
    )
    mock.get(API).mock(return_value=httpx.Response(200, json=[]))
    await adapter.search(SearchQuery(name="Sol Ring"))

    assert first.call_count == 1
    assert second.call_count == 1  # no match on page 2: stops there


# --- variation mapping -----------------------------------------------------


@pytest.mark.asyncio
async def test_condition_language_and_stock_mapping(adapter, mock):
    rows, _ = adapter._parse_rows(_fixture("search_sol_ring.html"))  # noqa: SLF001
    printing = next(r for r in rows if r.product_id == 288896)

    def build(**kw):
        return adapter._build_offers(  # noqa: SLF001
            [printing],
            [_variation(**kw)],
            SearchQuery(name="Sol Ring", in_stock_only=False),
            25.0,
            "Sol Ring",
        )

    ex = build(
        permalink=_variation()["permalink"].replace("condition=nm", "condition=ex")
    )[0]
    assert ex.condition is Condition.EX
    poor = build(
        permalink=_variation()["permalink"].replace("condition=nm", "condition=po")
    )[0]
    assert poor.condition is Condition.HP
    zh = build(
        permalink=_variation()["permalink"].replace(
            "language=english", "language=simplified_chinese"
        )
    )[0]
    assert zh.language == "ZHS"
    foil = build(
        permalink=_variation()["permalink"].replace("isfoil=no", "isfoil=yes")
    )[0]
    assert foil.foil is True

    # Stock text without a number: in stock, count unknown.
    unknown = build(stock_availability={"text": "Disponibile"})[0]
    assert (unknown.stock_qty, unknown.stock_exact) == (1, False)
    gone = build(is_in_stock=False, stock_availability={"text": "Esaurito"})[0]
    assert gone.stock_qty == 0

    # Altered / signed cards, zero prices and foreign hosts are not offers.
    assert not build(
        permalink=_variation()["permalink"].replace("isaltered=no", "isaltered=yes")
    )
    assert not build(
        permalink=_variation()["permalink"].replace("issigned=no", "issigned=yes")
    )
    assert not build(prices={"price": "0", "currency_minor_unit": 2})
    assert not build(permalink="https://evil.example/-/anello-solare/")
    assert not build(permalink=_variation()["permalink"] + "&add-to-cart=1")
    assert not build(parent=1)  # not a matched printing


# --- errors ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 429, 500])
async def test_http_error_on_search_raises(adapter, mock, status):
    mock.get(f"{SHOP}/").mock(return_value=httpx.Response(status))
    with pytest.raises(httpx.HTTPStatusError):
        await adapter.search(SearchQuery(name="Sol Ring"))


@pytest.mark.asyncio
async def test_http_error_on_variations_raises(adapter, mock):
    mock.get(f"{SHOP}/").mock(
        return_value=httpx.Response(200, text=_fixture("search_sol_ring.html"))
    )
    mock.get(API).mock(return_value=httpx.Response(500))
    with pytest.raises(httpx.HTTPStatusError):
        await adapter.search(SearchQuery(name="Sol Ring"))


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["not json {{{", json.dumps({"code": "x"})])
async def test_malformed_variations_raise(adapter, mock, body):
    mock.get(f"{SHOP}/").mock(
        return_value=httpx.Response(200, text=_fixture("search_sol_ring.html"))
    )
    mock.get(API).mock(return_value=httpx.Response(200, text=body))
    with pytest.raises(ValueError):
        await adapter.search(SearchQuery(name="Sol Ring"))


@pytest.mark.asyncio
async def test_malformed_search_page_gives_no_offers(adapter, mock):
    mock.get(f"{SHOP}/").mock(
        return_value=httpx.Response(200, text="<html><body>maintenance</body>")
    )
    api = mock.get(API)
    offers = await adapter.search(SearchQuery(name="Sol Ring"))

    assert offers == []
    assert api.call_count == 0


@pytest.mark.asyncio
async def test_parse_contract_on_empty_and_garbage(adapter, mock):
    assert await adapter.parse("", SearchQuery(name="Sol Ring")) == []
    assert (
        await adapter.parse("<html>nothing</html>", SearchQuery(name="Sol Ring")) == []
    )


def test_invalid_shared_eur_env_falls_back(monkeypatch):
    monkeypatch.setenv("CZ_MTG_EUR_TO_CZK", "invalid")
    adapter = MagicStoreAdapter()
    assert adapter._eur_to_czk == fx.STATIC_DEFAULTS["EUR"]  # noqa: SLF001
