from __future__ import annotations

import asyncio

import pytest

from cz_mtg_compare.adapters.base import ShopAdapter
from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.models import SearchQuery
from cz_mtg_compare.service import CardCompareService
from cz_mtg_compare.web.catalog import shop_catalog

from ._factories import StubAdapter, make_offer


@pytest.mark.asyncio
async def test_compare_status_is_scoped_to_each_concurrent_query():
    class QueryDependentAdapter(ShopAdapter):
        shop_id = "tolarie"
        base_url = "https://example.com"

        async def search(self, query: SearchQuery):
            if query.name == "fails":
                await asyncio.sleep(0.01)
                raise RuntimeError("upstream token=secret https://internal.invalid/trace")
            await asyncio.sleep(0.04)
            return [make_offer("tolarie", query.name)]

    service = CardCompareService(aggregator=Aggregator([QueryDependentAdapter()]))
    failed_query, successful_query = await asyncio.gather(
        service.compare_card("fails"),
        service.compare_card("works"),
    )

    assert failed_query.status == "failed"
    assert failed_query.shops[0].status == "error"
    assert failed_query.shops[0].error is not None
    assert failed_query.shops[0].error.code == "adapter_error"
    assert failed_query.shops[0].error.message == "Shop request failed"
    assert "secret" not in str(failed_query.model_dump())
    assert "internal.invalid" not in str(failed_query.model_dump())

    assert successful_query.status == "success"
    assert successful_query.shops[0].status == "success"
    assert successful_query.shops[0].offer_count == 1
    assert successful_query.offers[0].card_name == "works"


@pytest.mark.asyncio
async def test_partial_failure_and_all_failure_are_distinct():
    partial = Aggregator(
        [
            StubAdapter("tolarie", [make_offer("tolarie")]),
            StubAdapter("najada", raise_exc=RuntimeError("private detail")),
        ]
    )
    result = await partial.search_with_status(SearchQuery(name="Lightning Bolt"))
    assert result.status == "partial"
    assert [shop.status for shop in result.shops] == ["success", "error"]
    assert result.offers[0].shop == "tolarie"
    assert "private detail" not in str(result.model_dump())

    failed = Aggregator(
        [
            StubAdapter("tolarie", raise_exc=RuntimeError("one")),
            StubAdapter("najada", raise_exc=RuntimeError("two")),
        ]
    )
    result = await failed.search_with_status(SearchQuery(name="Lightning Bolt"))
    assert result.status == "failed"
    assert result.offers == []
    assert all(shop.status == "error" for shop in result.shops)


@pytest.mark.asyncio
async def test_no_results_and_explicit_empty_selection_do_not_mean_failure_or_all():
    adapter = StubAdapter("tolarie", [])
    agg = Aggregator([adapter])

    no_results = await agg.search_with_status(SearchQuery(name="Missing"))
    assert no_results.status == "no_results"
    assert no_results.shops[0].status == "success"
    assert no_results.shops[0].offer_count == 0

    empty = await agg.search_with_status(SearchQuery(name="Missing"), shops=[])
    assert empty.status == "no_shops"
    assert empty.shops == []
    assert adapter.call_count == 1

    # The old list-returning API keeps its former empty-list-means-all behavior.
    await agg.search(SearchQuery(name="Legacy missing"), shops=[])
    assert adapter.call_count == 2  # different query; empty list still selects all


def test_shop_catalog_enabled_flag_comes_from_configured_adapter_ids():
    entries = {entry.shop: entry for entry in shop_catalog(["tolarie"])}
    assert entries["tolarie"].enabled is True
    assert entries["tolarie"].country == "CZ"
    assert entries["tolarie"].currency == "CZK"
    assert entries["cardmarket"].enabled is False


def test_query_text_is_trimmed_and_bounded():
    assert SearchQuery(name="  Lightning Bolt  ").name == "Lightning Bolt"
    assert SearchQuery(name="X", edition="  M10  ").edition == "M10"
    assert SearchQuery(name="X", edition="   ").edition is None
    with pytest.raises(ValueError):
        SearchQuery(name="   ")
    with pytest.raises(ValueError):
        SearchQuery(name="x" * 121)


def test_shop_catalog_notice_only_for_paused_shops_that_are_not_enabled():
    entries = {entry.shop: entry for entry in shop_catalog(["tolarie"])}
    assert entries["bazaarofmagic"].notice == "long_term_unavailable"
    # magicstore is paused (HTTP 403 to every request from the server).
    assert entries["magicstore"].notice == "long_term_unavailable"
    # axionnow and threeforone are paused (HTTP 429 on product pages).
    assert entries["axionnow"].notice == "long_term_unavailable"
    assert entries["threeforone"].notice == "long_term_unavailable"
    # spellenwinkel has no Magic singles at all: hidden by the web, no notice.
    assert entries["spellenwinkel"].notice is None
    assert entries["tolarie"].notice is None
    # Disabled for other reasons (not in the notice set): no notice.
    assert entries["magicmadhouse"].notice is None


def test_shop_catalog_no_notice_when_operator_enables_the_shop():
    entries = {
        entry.shop: entry for entry in shop_catalog(["magicstore", "bazaarofmagic"])
    }
    assert entries["magicstore"].enabled is True
    assert entries["magicstore"].notice is None
    assert entries["bazaarofmagic"].notice is None
