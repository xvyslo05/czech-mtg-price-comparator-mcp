from __future__ import annotations

import pytest

from cz_mtg_compare.adapters.blacklotus import BlackLotusAdapter
from cz_mtg_compare.models import Condition, SearchQuery


@pytest.fixture
def adapter() -> BlackLotusAdapter:
    return BlackLotusAdapter()


@pytest.mark.asyncio
async def test_parses_lightning_bolt_fixture(load_fixture, adapter: BlackLotusAdapter):
    html = load_fixture("blacklotus_lightning_bolt.html")
    offers = await adapter.parse(html, SearchQuery(name="Lightning Bolt", in_stock_only=False))

    assert offers, "expected at least one offer"
    for o in offers:
        assert o.shop == "blacklotus"
        assert "lightning bolt" in o.card_name.lower()
        assert o.price_czk > 0
        assert o.url.startswith("https://www.blacklotus.cz/")


@pytest.mark.asyncio
async def test_in_stock_filter(load_fixture, adapter: BlackLotusAdapter):
    html = load_fixture("blacklotus_lightning_bolt.html")
    all_offers = await adapter.parse(html, SearchQuery(name="Lightning Bolt", in_stock_only=False))
    in_stock = await adapter.parse(html, SearchQuery(name="Lightning Bolt", in_stock_only=True))

    assert len(in_stock) <= len(all_offers)
    assert all(o.stock_qty > 0 for o in in_stock)


@pytest.mark.asyncio
async def test_alt_text_foil_and_condition(load_fixture, adapter: BlackLotusAdapter):
    html = load_fixture("blacklotus_lightning_bolt.html")
    offers = await adapter.parse(html, SearchQuery(name="Lightning Bolt", in_stock_only=False))

    # Fixture is known to contain Foil ANO, Foil NE, and various Stav values.
    assert any(o.foil for o in offers), "expected at least one foil offer"
    assert any(o.condition == Condition.NM for o in offers)
    assert any(o.condition == Condition.LP for o in offers), \
        "expected at least one Light Played offer"


@pytest.mark.asyncio
async def test_edition_extracted_from_description(load_fixture, adapter: BlackLotusAdapter):
    html = load_fixture("blacklotus_lightning_bolt.html")
    offers = await adapter.parse(html, SearchQuery(name="Lightning Bolt", in_stock_only=False))
    # Many products carry edition; at least one should resolve.
    assert any(o.edition for o in offers), "expected at least one offer with edition"


@pytest.mark.asyncio
async def test_detail_enrichment_fills_condition_and_edition(load_fixture):
    """When listing alt is generic ('Detail karty'), follow the detail page and
    extract condition + foil from the gtag view_item variant + edition from meta."""
    from cz_mtg_compare.models import Offer

    detail_html = load_fixture("blacklotus_detail_lightning-bolt-7.html")
    offer = Offer(
        shop="blacklotus",
        card_name="Lightning Bolt",
        edition=None,
        condition=Condition.UNKNOWN,
        foil=False,
        price_czk=33,
        stock_qty=1,
        url="https://www.blacklotus.cz/lightning-bolt-7/",
    )
    BlackLotusAdapter._apply_detail(offer, detail_html)

    assert offer.condition == Condition.NM
    assert offer.foil is False
    assert offer.edition is not None
    assert "Baldur" in offer.edition


@pytest.mark.asyncio
async def test_all_bolts_out_of_stock_2026_11_26(load_fixture, adapter: BlackLotusAdapter):
    """Live capture: every Lightning Bolt listing is schema.org OutOfStock ("Momentálně nedostupné")."""
    html = load_fixture("blacklotus_lightning_bolt_2026-11-26.html")
    all_offers = await adapter.parse(html, SearchQuery(name="Lightning Bolt", in_stock_only=False))
    in_stock = await adapter.parse(html, SearchQuery(name="Lightning Bolt", in_stock_only=True))
    assert len(all_offers) == 12
    assert all(o.stock_qty == 0 for o in all_offers)
    assert in_stock == []


@pytest.mark.asyncio
async def test_flesh_and_blood_items_are_dropped(load_fixture, adapter: BlackLotusAdapter):
    """Live capture: /vyhledavani/?string=Brainstorm also lists Flesh and Blood cards."""
    html = load_fixture("blacklotus_mixed_games.html")
    offers = await adapter.parse(html, SearchQuery(name="Brainstorm", in_stock_only=False))

    assert [o.url for o in offers] == ["https://www.blacklotus.cz/brainstorm-8/"]
    assert offers[0].edition == "Eternal Masters"


@pytest.mark.asyncio
async def test_sub_one_czk_price_keeps_decimals(load_fixture, adapter: BlackLotusAdapter):
    html = load_fixture("blacklotus_mixed_games.html")
    offers = await adapter.parse(html, SearchQuery(name="Lightning Wolf", in_stock_only=False))

    assert len(offers) == 1
    assert offers[0].price_czk == 0.49


def test_detail_page_category_flags_non_mtg(load_fixture):
    from cz_mtg_compare.models import Offer

    offer = Offer(
        shop="blacklotus",
        card_name="Brainstorm",
        condition=Condition.UNKNOWN,
        price_czk=5.99,
        stock_qty=1,
        url="https://www.blacklotus.cz/brainstorm--regular/",
    )
    assert BlackLotusAdapter._apply_detail(offer, load_fixture("blacklotus_detail_fab.html")) is False
    mtg_detail = load_fixture("blacklotus_detail_lightning-bolt-7.html")
    assert BlackLotusAdapter._apply_detail(offer, mtg_detail) is True


def test_missing_amount_with_in_stock_schema_is_not_exact():
    from selectolax.parser import HTMLParser

    html = """<div class="p" data-micro="product"><a href="/x/" data-micro="url"><span data-micro="name">X</span></a>
    <div data-micro="offer" data-micro-price="1.50" data-micro-availability="https://schema.org/InStock"></div></div>"""
    node = HTMLParser(html).css_first('div[data-micro="product"]')
    offer = BlackLotusAdapter(enrich_detail=False)._parse_product(node)
    assert offer is not None
    assert (offer.price_czk, offer.stock_qty, offer.stock_exact) == (1.5, 1, False)


def _listing(name: str, desc: str | None, sku: str | None, amount: str | None = None) -> str:
    desc_html = f'<p data-micro="description">{desc}</p>' if desc else ""
    sku_html = f'<span data-micro="sku">{sku}</span>' if sku else ""
    amount_html = f'<span class="availability-amount">{amount}</span>' if amount else ""
    return f"""<div class="product"><div class="p" data-micro="product">
    <a href="/{name.lower().replace(' ', '-')}/" data-micro="url"><span data-micro="name">{name}</span></a>
    {amount_html}
    <div data-micro="offer" data-micro-price="4.99" data-micro-availability="https://schema.org/InStock"></div>
    {desc_html}{sku_html}</div></div>"""


def _page(*items: str) -> str:
    return "<html><body><div class='products'>" + "".join(items) + "</div></body></html>"


@pytest.mark.asyncio
async def test_named_other_games_are_dropped(adapter: BlackLotusAdapter):
    html = _page(
        _listing("Pikachu Lorcana", "Kusová karta Disney Lorcana z edice Into the Inklands.", "LOR001"),
        _listing("Pikachu Star", "Kusová karta Star Wars: Unlimited z edice Spark of Rebellion.", "SWU001"),
        _listing("Pikachu Magic", "Kusová karta z edice Eternal Masters.", "2016040401"),
    )
    offers = await adapter.parse(html, SearchQuery(name="Pikachu", in_stock_only=False))
    assert [o.card_name for o in offers] == ["Pikachu Magic"]


@pytest.mark.asyncio
async def test_unverified_non_mtg_sku_dropped_offline_kept_without_sku(adapter: BlackLotusAdapter):
    html = _page(
        _listing("Pikachu V", "Kusová karta z edice Vivid Voltage.", "PKM0012"),
        _listing("Pikachu Nodesc", None, "PKM0099"),
        _listing("Pikachu Old", None, "2024DSC113"),
        _listing("Pikachu NoSku", "Kusová karta z edice Alpha.", None),
    )
    offers = await adapter.parse(html, SearchQuery(name="Pikachu", in_stock_only=False))
    assert sorted(o.card_name for o in offers) == ["Pikachu NoSku", "Pikachu Old"]


@pytest.mark.asyncio
async def test_search_verifies_unverified_items_via_detail(monkeypatch):
    from cz_mtg_compare.adapters import blacklotus as bl

    pokemon_html = '<script>{"item_category":"Pokémon"}</script>'
    magic_html = '<script>{"item_category":"Magic: The Gathering"}</script>'
    listing = _page(
        _listing("Pikachu V", "Kusová karta z edice Vivid Voltage.", "PKM0012"),
        _listing("Pikachu Odd", "Kusová karta z edice Alpha.", "XYZ1"),
        _listing("Pikachu Fail", "Kusová karta z edice Beta.", "ABC2"),
    )

    class Resp:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class Client:
        async def get(self, url, **kwargs):
            if "pikachu-v" in url:
                return Resp(pokemon_html)
            if "pikachu-odd" in url:
                return Resp(magic_html)
            if "pikachu-fail" in url:
                raise RuntimeError("boom")
            return Resp(listing)

    async def fake_client():
        return Client()

    class Slot:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(bl, "get_client", fake_client)
    monkeypatch.setattr(bl, "host_slot", lambda host: Slot())
    offers = await BlackLotusAdapter().search(SearchQuery(name="Pikachu", in_stock_only=False))
    assert [o.card_name for o in offers] == ["Pikachu Odd"]


@pytest.mark.asyncio
async def test_lower_bound_amount_is_not_exact(adapter: BlackLotusAdapter):
    html = _page(
        _listing("Pikachu A", "Kusová karta z edice Alpha.", "2020A", "(&gt;4&nbsp;ks)"),
        _listing("Pikachu B", "Kusová karta z edice Alpha.", "2020B", "(3&nbsp;ks)"),
    )
    offers = await adapter.parse(html, SearchQuery(name="Pikachu", in_stock_only=False))
    by_name = {o.card_name: o for o in offers}
    assert (by_name["Pikachu A"].stock_qty, by_name["Pikachu A"].stock_exact) == (4, False)
    assert (by_name["Pikachu B"].stock_qty, by_name["Pikachu B"].stock_exact) == (3, True)


@pytest.mark.asyncio
async def test_non_finite_price_is_skipped(adapter: BlackLotusAdapter):
    html = _page(_listing("Pikachu N", "Kusová karta z edice Alpha.", "2020N")).replace("4.99", "nan")
    assert await adapter.parse(html, SearchQuery(name="Pikachu", in_stock_only=False)) == []


@pytest.mark.asyncio
async def test_off_site_href_is_not_fetched_and_offer_keeps_shop_url(monkeypatch):
    from cz_mtg_compare.adapters import blacklotus as bl

    html = _page(
        _listing("Pikachu Evil", None, None).replace('href="/pikachu-evil/"', 'href="https://evil.example/x/"'),
        _listing("Pikachu Http", None, None).replace('href="/pikachu-http/"', 'href="http://www.blacklotus.cz/x/"'),
        _listing("Pikachu Good", None, None),
    )
    fetched: list[str] = []

    class Resp:
        text = ""

        def raise_for_status(self):
            return None

    class Client:
        async def get(self, url, **kwargs):
            fetched.append(url)
            assert kwargs.get("follow_redirects") is False or url.startswith(bl.BASE + "/vyhledavani")
            return Resp() if "vyhledavani" not in url else type("R", (Resp,), {"text": html})()

    async def fake_client():
        return Client()

    class Slot:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(bl, "get_client", fake_client)
    monkeypatch.setattr(bl, "host_slot", lambda host: Slot())
    offers = await BlackLotusAdapter().search(SearchQuery(name="Pikachu", in_stock_only=False))

    urls = {o.card_name: o.url for o in offers}
    assert urls["Pikachu Evil"] == bl.BASE and urls["Pikachu Http"] == bl.BASE
    assert urls["Pikachu Good"] == "https://www.blacklotus.cz/pikachu-good/"
    assert not any("evil.example" in u or u.startswith("http://") for u in fetched)
