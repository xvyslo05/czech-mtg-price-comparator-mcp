"""Web contract: card-name autocomplete proxies Scryfall safely."""

from __future__ import annotations

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from cz_mtg_compare import http_client
from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.scryfall import ScryfallClient
from cz_mtg_compare.service import CardCompareService
from cz_mtg_compare.web.app import create_app
from cz_mtg_compare.web.catalog import shop_catalog
from cz_mtg_compare.web.rate_limit import RateLimitSettings

from ._factories import StubAdapter

AUTOCOMPLETE_URL = "https://api.scryfall.com/cards/autocomplete"


@pytest.fixture(autouse=True)
def _fresh_http_client(monkeypatch):
    # The shared client is bound to the loop that created it; TestClient
    # runs its own loop, so start every test without a cached client.
    monkeypatch.setattr(http_client, "_client", None)


def _client(tmp_path, **kwargs) -> TestClient:
    service = CardCompareService(
        aggregator=Aggregator(adapters=[StubAdapter("tolarie")]),
        scryfall=ScryfallClient(cache_dir=tmp_path),
    )
    return TestClient(create_app(service, **kwargs))


def test_autocomplete_returns_at_most_ten_suggestions(tmp_path):
    names = [f"Card {i}" for i in range(20)]
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(AUTOCOMPLETE_URL).respond(
            200, json={"object": "catalog", "total_values": 20, "data": names}
        )
        with _client(tmp_path) as client:
            response = client.get("/v1/cards/autocomplete", params={"q": "  Card "})
    assert response.status_code == 200
    assert response.json() == {"suggestions": names[:10]}
    assert route.calls.last.request.url.params["q"] == "Card"


def test_autocomplete_passes_double_faced_names_through(tmp_path):
    dfc = "Delver of Secrets // Insectile Aberration"
    with respx.mock(assert_all_called=True) as mock:
        mock.get(AUTOCOMPLETE_URL).respond(200, json={"data": [dfc, 42, None]})
        with _client(tmp_path) as client:
            data = client.get("/v1/cards/autocomplete", params={"q": "delver"}).json()
    assert data == {"suggestions": [dfc]}


@pytest.mark.parametrize("q", ["", "a", "x" * 121])
def test_autocomplete_rejects_invalid_length_without_upstream(tmp_path, q):
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(AUTOCOMPLETE_URL).respond(200, json={"data": []})
        with _client(tmp_path) as client:
            response = client.get("/v1/cards/autocomplete", params={"q": q})
    assert response.status_code == 422
    assert route.call_count == 0


def test_autocomplete_whitespace_padded_short_query_skips_upstream(tmp_path):
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(AUTOCOMPLETE_URL).respond(200, json={"data": ["x"]})
        with _client(tmp_path) as client:
            response = client.get("/v1/cards/autocomplete", params={"q": " a "})
    assert response.status_code == 200
    assert response.json() == {"suggestions": []}
    assert route.call_count == 0


@pytest.mark.parametrize(
    "upstream",
    [
        httpx.Response(500, text="boom https://internal.example/secret"),
        httpx.ConnectError("secret-host unreachable"),
        httpx.Response(200, text="not json"),
    ],
)
def test_autocomplete_upstream_failure_is_generic(tmp_path, upstream):
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(AUTOCOMPLETE_URL)
        if isinstance(upstream, Exception):
            route.mock(side_effect=upstream)
        else:
            route.mock(return_value=upstream)
        with _client(tmp_path) as client:
            response = client.get("/v1/cards/autocomplete", params={"q": "bolt"})
    assert response.status_code == 502
    assert response.json() == {"detail": "Autocomplete unavailable"}
    assert "secret" not in response.text


def test_autocomplete_shares_search_rate_limit_bucket(tmp_path):
    with respx.mock(assert_all_called=False) as mock:
        mock.get(AUTOCOMPLETE_URL).respond(200, json={"data": ["Sol Ring"]})
        settings = RateLimitSettings(search_per_minute=2)
        with _client(tmp_path, rate_limit_settings=settings) as client:
            assert client.get("/v1/cards/autocomplete", params={"q": "sol"}).status_code == 200
            assert client.get("/v1/cards/compare", params={"name": "Sol Ring"}).status_code == 200
            limited = client.get("/v1/cards/autocomplete", params={"q": "sol"})
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers


def test_compare_rejects_overlong_name_with_validation_error(tmp_path):
    with _client(tmp_path) as client:
        response = client.get("/v1/cards/compare", params={"name": "a" * 121})
        config = client.get("/v1/config").json()
    assert response.status_code == 422
    assert config["search"]["max_name_length"] == 120


def test_catalog_tolerates_shop_without_metadata(monkeypatch):
    from cz_mtg_compare.web import catalog

    monkeypatch.setattr(catalog, "_SHOP_METADATA", {})
    rows = shop_catalog(["tolarie"])
    tolarie = next(row for row in rows if row.shop == "tolarie")
    assert tolarie.label == "tolarie"
    assert tolarie.enabled is True
