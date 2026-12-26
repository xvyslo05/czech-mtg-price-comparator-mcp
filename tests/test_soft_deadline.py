"""Adapters past the soft deadline answer with what they have instead of hanging or raising."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
import respx

from cz_mtg_compare import http_client
from cz_mtg_compare.adapters import base, cernyrytir
from cz_mtg_compare.adapters.base import (
    Deadline,
    DeadlineExceeded,
    PartialMarker,
    partial_marker,
)
from cz_mtg_compare.adapters.blacklotus import BlackLotusAdapter
from cz_mtg_compare.adapters.cernyrytir import CernyRytirAdapter
from cz_mtg_compare.adapters.manaleak import ManaleakAdapter
from cz_mtg_compare.adapters.threeforone import ThreeForOneAdapter
from cz_mtg_compare.adapters.untap import UntapAdapter
from cz_mtg_compare.models import Condition, SearchQuery

from ._factories import make_offer


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(base, "_now", c)
    return c


def test_deadline_measures_from_creation(clock):
    d = Deadline()
    assert not d.passed() and d.remaining() == base.SOFT_DEADLINE_S
    clock.advance(base.SOFT_DEADLINE_S + 1)
    assert d.passed() and d.remaining() == 0.0
    assert base.SOFT_DEADLINE_S < 20.0  # aggregator.PER_SHOP_TIMEOUT_S


@pytest.mark.asyncio
async def test_deadline_gather_cancels_unfinished(monkeypatch):
    monkeypatch.setattr(base, "SOFT_DEADLINE_S", 0.1)

    async def quick():
        return [1]

    async def boom():
        raise ValueError("x")

    async def hang():
        await asyncio.sleep(30)

    out = await Deadline().gather([quick(), boom(), hang()])
    assert out[0] == [1] and isinstance(out[1], ValueError) and isinstance(out[2], DeadlineExceeded)


@pytest.mark.asyncio
async def test_untap_stops_paging_after_deadline(load_fixture, clock, monkeypatch):
    page = load_fixture("untap_counterspell.html")
    assert "page=2" in page
    requested: list[str] = []

    class _Resp:
        text = page

        def raise_for_status(self) -> None:
            pass

    class _Client:
        async def get(self, url, **kwargs):
            requested.append(url)
            clock.advance(base.SOFT_DEADLINE_S + 1)  # one slow page
            return _Resp()

    async def _get_client():
        return _Client()

    monkeypatch.setattr("cz_mtg_compare.adapters.untap.get_client", _get_client)
    offers = await UntapAdapter().search(SearchQuery(name="Counterspell", in_stock_only=True))
    assert len(requested) == 1
    assert offers and all(o.stock_qty > 0 for o in offers)


@pytest.mark.asyncio
async def test_cernyrytir_stops_paging_after_deadline(clock):
    def card(uid: str) -> dict:
        return {
            "name": "Sol Ring",
            "calculatedName": "ABC-C Sol Ring",
            "cardEditionName": "Alpha",
            "eshopCardId": {"mtgCardId": 1, "internalCardsFoil": "REGULAR"},
            "internalCards": [
                {"productUid": uid, "foil": "REGULAR", "condition": "NM", "language": "EN",
                 "priceSellDiscounted": 10.0, "availEshopQty": 1}
            ],
        }

    total = cernyrytir.API_PAGE_SIZE * 3
    body = {"list": [card(f"a{i}") for i in range(cernyrytir.API_PAGE_SIZE)], "pagination": {"rowsNumber": total}}

    def slow(request):
        clock.advance(base.SOFT_DEADLINE_S + 1)
        return httpx.Response(200, json=body)

    async with respx.mock() as mock:
        route = mock.post(cernyrytir.CARD_LIST_URL).mock(side_effect=slow)
        offers = await CernyRytirAdapter().search(SearchQuery(name="Sol Ring"))
    assert route.call_count == 1
    assert len(offers) == cernyrytir.API_PAGE_SIZE


MANALEAK = "https://www.manaleak.com/index.php"


@pytest.mark.asyncio
async def test_manaleak_past_deadline_skips_page_2_and_details(load_fixture, clock):
    pages = [load_fixture("manaleak_search_counterspell.html")]

    def listing(request):
        clock.advance(base.SOFT_DEADLINE_S + 1)
        return httpx.Response(200, text=pages[0])

    async with respx.mock() as mock:
        route = mock.get(MANALEAK).mock(side_effect=listing)
        offers = await ManaleakAdapter(gbp_to_czk=30.0).search(SearchQuery(name="Counterspell"))
    assert route.call_count == 1  # no page 2, no detail fetch
    assert offers and all(o.condition == Condition.UNKNOWN for o in offers)  # listing data kept


@pytest.mark.asyncio
async def test_manaleak_slow_detail_fetch_is_cancelled_and_keeps_listing(load_fixture, monkeypatch):
    monkeypatch.setattr(base, "SOFT_DEADLINE_S", 0.3)
    calls = {"n": 0}

    async def respond(request):
        calls["n"] += 1
        if "product_id" in request.url.params:
            await asyncio.sleep(30)
        return httpx.Response(200, text=load_fixture("manaleak_search_counterspell.html"))

    started = time.monotonic()
    async with respx.mock() as mock:
        mock.get(MANALEAK).mock(side_effect=respond)
        offers = await ManaleakAdapter(gbp_to_czk=30.0).search(SearchQuery(name="Counterspell"))
    assert time.monotonic() - started < 5
    assert offers and all(o.condition == Condition.UNKNOWN for o in offers)


SHOP = "https://shop.threeforonetrading.com"


@pytest.mark.asyncio
async def test_threeforone_slow_detail_fetches_return_partial(load_fixture, monkeypatch):
    monkeypatch.setattr(base, "SOFT_DEADLINE_S", 0.3)

    async def slow(request):
        await asyncio.sleep(30)

    started = time.monotonic()
    async with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{SHOP}/search/suggest.json").mock(
            return_value=httpx.Response(200, text=load_fixture("threeforone_lightning_bolt_suggest.json"))
        )
        mock.get(f"{SHOP}/products/lightning-bolt-international-edition.js").mock(
            return_value=httpx.Response(
                200, text=load_fixture("threeforone_lightning_bolt_international_product.js.json")
            )
        )
        mock.get(url__regex=rf"{SHOP}/products/(?!lightning-bolt-international).*\.js").mock(side_effect=slow)
        offers = await ThreeForOneAdapter(eur_to_czk=25.0).search(SearchQuery(name="Lightning Bolt"))
    assert time.monotonic() - started < 5
    assert offers  # the finished fetch is kept


@pytest.mark.asyncio
async def test_threeforone_all_details_too_slow_is_a_timeout_not_no_offers(load_fixture, monkeypatch):
    monkeypatch.setattr(base, "SOFT_DEADLINE_S", 0.2)

    async def slow(request):
        await asyncio.sleep(30)

    async with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{SHOP}/search/suggest.json").mock(
            return_value=httpx.Response(200, text=load_fixture("threeforone_lightning_bolt_suggest.json"))
        )
        mock.get(url__regex=rf"{SHOP}/products/.*\.js").mock(side_effect=slow)
        # Nothing fetched in time must not read as "this shop has no offers".
        with pytest.raises(TimeoutError):
            await ThreeForOneAdapter(eur_to_czk=25.0).search(SearchQuery(name="Lightning Bolt"))


AXION = "https://axionnow.com"


def _axion_suggest(*handles: str) -> str:
    return json.dumps({"resources": {"results": {"products": [
        {"type": "singles", "tags": ["Magic"], "title": f"Lightning Bolt ({i}) - CLB", "handle": h}
        for i, h in enumerate(handles, start=400)
    ]}}})


@pytest.mark.asyncio
async def test_axionnow_slow_product_fetches_return_partial(load_fixture, monkeypatch):
    from cz_mtg_compare.adapters.axionnow import AxionNowAdapter

    monkeypatch.setattr(base, "SOFT_DEADLINE_S", 0.3)

    async def slow(request):
        await asyncio.sleep(30)

    started = time.monotonic()
    async with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{AXION}/search/suggest.json").mock(
            return_value=httpx.Response(200, text=_axion_suggest("fast", "slow-1", "slow-2"))
        )
        mock.get(f"{AXION}/products/fast.js").mock(
            return_value=httpx.Response(200, text=load_fixture("axionnow_lightning_bolt_product.js.json"))
        )
        mock.get(url__regex=rf"{AXION}/products/slow-\d\.js").mock(side_effect=slow)
        offers = await AxionNowAdapter(gbp_to_czk=30.0).search(SearchQuery(name="Lightning Bolt", in_stock_only=False))
    assert time.monotonic() - started < 5
    assert offers  # the product fetched in time is kept


@pytest.mark.asyncio
async def test_axionnow_all_products_too_slow_is_a_timeout(monkeypatch):
    from cz_mtg_compare.adapters.axionnow import AxionNowAdapter

    monkeypatch.setattr(base, "SOFT_DEADLINE_S", 0.2)

    async def slow(request):
        await asyncio.sleep(30)

    async with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{AXION}/search/suggest.json").mock(
            return_value=httpx.Response(200, text=_axion_suggest("slow-1", "slow-2"))
        )
        mock.get(url__regex=rf"{AXION}/products/slow-\d\.js").mock(side_effect=slow)
        with pytest.raises(TimeoutError):
            await AxionNowAdapter(gbp_to_czk=30.0).search(SearchQuery(name="Lightning Bolt"))


# --- partial results are cached briefly ------------------------------------------


class _DeadlineAdapter(base.ShopAdapter):
    """Reads one page, then (when ``slow``) runs past the soft deadline and asks
    for a second page the way the paging adapters do."""

    shop_id = "untap"
    base_url = "https://example.com"

    def __init__(self, clock: Clock, *, slow: bool, via_gather: bool = False) -> None:
        self.clock, self.slow, self.via_gather = clock, slow, via_gather
        self.calls = 0

    async def search(self, query):
        from ._factories import make_offer

        self.calls += 1
        deadline = Deadline()
        if self.slow:
            self.clock.advance(base.SOFT_DEADLINE_S + 1)
        if self.via_gather:
            async def hang():
                await asyncio.sleep(30)

            await deadline.gather([hang()])
        else:
            deadline.passed()
        return [make_offer("untap", "Lightning Bolt")]


@pytest.fixture
def cache_clock(monkeypatch, clock):
    from cz_mtg_compare import cache

    monkeypatch.setattr(cache.time, "monotonic", clock)
    return clock


@pytest.mark.asyncio
@pytest.mark.parametrize("via_gather", [False, True])
async def test_partial_result_is_cached_only_briefly(cache_clock, via_gather):
    from cz_mtg_compare import aggregator
    from cz_mtg_compare.aggregator import Aggregator

    adapter = _DeadlineAdapter(cache_clock, slow=True, via_gather=via_gather)
    agg = Aggregator([adapter])
    query = SearchQuery(name="Lightning Bolt")
    await agg.search(query)
    await agg.search(query)
    assert adapter.calls == 1  # fresh partial result still served from cache
    cache_clock.advance(aggregator.PARTIAL_CACHE_TTL_S + 1)
    await agg.search(query)
    assert adapter.calls == 2  # expired long before CACHE_TTL_S


@pytest.mark.asyncio
async def test_complete_result_keeps_the_normal_ttl(cache_clock):
    from cz_mtg_compare import aggregator
    from cz_mtg_compare.aggregator import Aggregator

    adapter = _DeadlineAdapter(cache_clock, slow=False)
    agg = Aggregator([adapter])
    query = SearchQuery(name="Lightning Bolt")
    await agg.search(query)
    cache_clock.advance(aggregator.PARTIAL_CACHE_TTL_S + 1)
    await agg.search(query)
    assert adapter.calls == 1
    cache_clock.advance(aggregator.CACHE_TTL_S)
    await agg.search(query)
    assert adapter.calls == 2


def test_ttl_cache_entry_ttl_is_never_longer_than_the_cache_ttl(monkeypatch):
    from cz_mtg_compare import cache as cache_mod

    t = [0.0]
    monkeypatch.setattr(cache_mod.time, "monotonic", lambda: t[0])
    c: cache_mod.TTLCache[int] = cache_mod.TTLCache(ttl_seconds=10)
    c.set("short", 1, ttl=2)
    c.set("long", 2, ttl=99)
    t[0] = 3
    assert c.get("short") is None and c.get("long") == 2
    t[0] = 11
    assert c.get("long") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("shop", ["blacklotus", "manaleak"])
async def test_detail_fetch_held_back_by_a_429_pause_marks_the_result_partial(shop):
    """The listing offer stays, but the result must not be cached for the full 10 minutes."""
    host = {"blacklotus": "www.blacklotus.cz", "manaleak": "www.manaleak.com"}[shop]
    offer = make_offer(shop, "Sol Ring").model_copy(update={"url": f"https://{host}/sol-ring", "condition": Condition.UNKNOWN})
    http_client.pause_host(host, 30.0)
    marker = PartialMarker()
    token = partial_marker.set(marker)
    try:
        if shop == "blacklotus":
            offers = [offer]
            await BlackLotusAdapter()._enrich_offers(offers)
        else:
            async with httpx.AsyncClient() as client:
                offers = await ManaleakAdapter(gbp_to_czk=30.0)._enrich(client, [offer], 30.0)
    finally:
        partial_marker.reset(token)
    assert offers == [offer] and marker.partial
