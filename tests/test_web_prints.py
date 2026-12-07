"""Web contract: card printings proxy Scryfall, one entry per set."""

from __future__ import annotations

import os
import time

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from cz_mtg_compare import http_client, scryfall
from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.scryfall import ScryfallClient
from cz_mtg_compare.service import CardCompareService
from cz_mtg_compare.web.app import create_app
from cz_mtg_compare.web.rate_limit import RateLimitSettings

from ._factories import StubAdapter

SEARCH_URL = "https://api.scryfall.com/cards/search"


@pytest.fixture(autouse=True)
def _fresh_http_client(monkeypatch):
    monkeypatch.setattr(http_client, "_client", None)


def _client(tmp_path, **kwargs) -> TestClient:
    service = CardCompareService(
        aggregator=Aggregator(adapters=[StubAdapter("tolarie")]),
        scryfall=ScryfallClient(cache_dir=tmp_path),
    )
    return TestClient(create_app(service, **kwargs))


def _card(set_code, *, number="1", released="2020-01-01", faces=False, name=None):
    card = {
        "set": set_code,
        "set_name": name or f"Set {set_code.upper()}",
        "collector_number": number,
        "released_at": released,
    }
    images = {
        "normal": f"https://cards.scryfall.io/normal/{set_code}.jpg",
        "small": f"https://cards.scryfall.io/small/{set_code}.jpg",
    }
    if faces:
        card["card_faces"] = [{"image_uris": images}, {"image_uris": {"normal": "back"}}]
    else:
        card["image_uris"] = images
    return card


def test_prints_happy_path_shape_and_order(tmp_path):
    cards = [
        _card("2x2", number="117", released="2022-07-08", name="Double Masters 2022"),
        _card("lea", number="161", released="1993-08-05"),
    ]
    with respx.mock(assert_all_called=True) as mock:
        mock.get(SEARCH_URL).respond(200, json={"data": cards, "has_more": False})
        with _client(tmp_path) as client:
            response = client.get("/v1/cards/prints", params={"name": "Lightning Bolt"})
    assert response.status_code == 200
    assert response.json() == {
        "prints": [
            {
                "set_code": "2X2",
                "set_name": "Double Masters 2022",
                "collector_number": "117",
                "released_at": "2022-07-08",
                "image_url": "https://cards.scryfall.io/normal/2x2.jpg",
                "thumb_url": "https://cards.scryfall.io/small/2x2.jpg",
            },
            {
                "set_code": "LEA",
                "set_name": "Set LEA",
                "collector_number": "161",
                "released_at": "1993-08-05",
                "image_url": "https://cards.scryfall.io/normal/lea.jpg",
                "thumb_url": "https://cards.scryfall.io/small/lea.jpg",
            },
        ]
    }


def test_prints_keeps_lowest_collector_number_per_set(tmp_path):
    # Scryfall lists variants (higher numbers, promo suffixes) before the regular printing.
    cards = [
        _card("sos", number="332"),
        _card("sos", number="113p"),
        _card("sos", number="113"),
        _card("lea"),
        _card("plst", number="CLB-187"),
    ]
    with respx.mock(assert_all_called=True) as mock:
        mock.get(SEARCH_URL).respond(200, json={"data": cards})
        with _client(tmp_path) as client:
            data = client.get("/v1/cards/prints", params={"name": "Sol Ring"}).json()
    assert [(p["set_code"], p["collector_number"]) for p in data["prints"]] == [
        ("SOS", "113"),
        ("LEA", "1"),
        ("PLST", "CLB-187"),
    ]


def test_prints_double_faced_uses_front_face_images(tmp_path):
    with respx.mock(assert_all_called=True) as mock:
        mock.get(SEARCH_URL).respond(200, json={"data": [_card("isd", faces=True)]})
        with _client(tmp_path) as client:
            data = client.get("/v1/cards/prints", params={"name": "Delver of Secrets"}).json()
    assert data["prints"][0]["image_url"] == "https://cards.scryfall.io/normal/isd.jpg"
    assert data["prints"][0]["thumb_url"] == "https://cards.scryfall.io/small/isd.jpg"


def test_prints_missing_optional_fields_are_null(tmp_path):
    with respx.mock(assert_all_called=True) as mock:
        mock.get(SEARCH_URL).respond(200, json={"data": [{"set": "abc"}]})
        with _client(tmp_path) as client:
            data = client.get("/v1/cards/prints", params={"name": "X"}).json()
    assert data == {
        "prints": [
            {
                "set_code": "ABC",
                "set_name": None,
                "collector_number": None,
                "released_at": None,
                "image_url": None,
                "thumb_url": None,
            }
        ]
    }


def test_prints_follows_next_page_and_stops_at_page_cap(tmp_path):
    assert scryfall.PRINTS_MAX_PAGES == 3
    page2 = "https://api.scryfall.com/cards/search?page=2"
    page3 = "https://api.scryfall.com/cards/search?page=3"
    page4 = "https://api.scryfall.com/cards/search?page=4"
    with respx.mock(assert_all_called=False) as mock:
        mock.get(SEARCH_URL, params={"unique": "prints"}).respond(
            200, json={"data": [_card("aaa")], "has_more": True, "next_page": page2}
        )
        mock.get(SEARCH_URL, params={"page": "2"}).respond(
            200, json={"data": [_card("bbb")], "has_more": True, "next_page": page3}
        )
        mock.get(SEARCH_URL, params={"page": "3"}).respond(
            200, json={"data": [_card("ccc")], "has_more": True, "next_page": page4}
        )
        page4_route = mock.get(SEARCH_URL, params={"page": "4"}).respond(
            200, json={"data": [_card("ddd")]}
        )
        with _client(tmp_path) as client:
            data = client.get("/v1/cards/prints", params={"name": "Island"}).json()
    assert [p["set_code"] for p in data["prints"]] == ["AAA", "BBB", "CCC"]
    assert page4_route.call_count == 0


def test_prints_unknown_card_is_empty_list(tmp_path):
    with respx.mock(assert_all_called=True) as mock:
        mock.get(SEARCH_URL).respond(404, json={"object": "error", "code": "not_found"})
        with _client(tmp_path) as client:
            response = client.get("/v1/cards/prints", params={"name": "Nope"})
    assert response.status_code == 200
    assert response.json() == {"prints": []}


def test_prints_second_call_served_from_disk_cache(tmp_path):
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(SEARCH_URL).respond(200, json={"data": [_card("lea")]})
        with _client(tmp_path) as client:
            first = client.get("/v1/cards/prints", params={"name": "Sol Ring"}).json()
            second = client.get("/v1/cards/prints", params={"name": "Sol Ring"}).json()
    assert first == second
    assert route.call_count == 1


def test_prints_empty_result_is_cached(tmp_path):
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(SEARCH_URL).respond(404, json={})
        with _client(tmp_path) as client:
            client.get("/v1/cards/prints", params={"name": "Nope"})
            second = client.get("/v1/cards/prints", params={"name": "Nope"}).json()
    assert second == {"prints": []}
    assert route.call_count == 1


def test_prints_expired_cache_refetches(tmp_path):
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(SEARCH_URL).respond(200, json={"data": [_card("lea")]})
        with _client(tmp_path) as client:
            client.get("/v1/cards/prints", params={"name": "Sol Ring"})
            (cache_file,) = tmp_path.glob("prints-*.json")
            old = time.time() - scryfall.PRINTS_CACHE_TTL_S - 60
            os.utime(cache_file, (old, old))
            client.get("/v1/cards/prints", params={"name": "Sol Ring"})
    assert route.call_count == 2


def test_prints_upstream_failure_is_502_and_not_cached(tmp_path):
    with respx.mock(assert_all_called=True) as mock:
        mock.get(SEARCH_URL).respond(500, text="boom https://internal.example/secret")
        with _client(tmp_path) as client:
            response = client.get("/v1/cards/prints", params={"name": "Sol Ring"})
    assert response.status_code == 502
    assert response.json() == {"detail": "Prints unavailable"}
    assert "secret" not in response.text
    assert list(tmp_path.glob("prints-*.json")) == []


def test_prints_transport_error_is_502(tmp_path):
    with respx.mock(assert_all_called=True) as mock:
        mock.get(SEARCH_URL).mock(side_effect=httpx.ConnectError("secret-host unreachable"))
        with _client(tmp_path) as client:
            response = client.get("/v1/cards/prints", params={"name": "Sol Ring"})
    assert response.status_code == 502
    assert response.json() == {"detail": "Prints unavailable"}
    assert "secret" not in response.text


@pytest.mark.parametrize("params", [{}, {"name": ""}, {"name": "x" * 201}])
def test_prints_rejects_invalid_name_without_upstream(tmp_path, params):
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(SEARCH_URL).respond(200, json={"data": []})
        with _client(tmp_path) as client:
            response = client.get("/v1/cards/prints", params=params)
    assert response.status_code == 422
    assert route.call_count == 0


def test_prints_blank_name_skips_upstream(tmp_path):
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(SEARCH_URL).respond(200, json={"data": [_card("lea")]})
        with _client(tmp_path) as client:
            response = client.get("/v1/cards/prints", params={"name": "   "})
    assert response.status_code == 200
    assert response.json() == {"prints": []}
    assert route.call_count == 0


def test_prints_query_uses_exact_name_and_paper(tmp_path):
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(SEARCH_URL).respond(200, json={"data": []})
        with _client(tmp_path) as client:
            client.get("/v1/cards/prints", params={"name": " Lightning Bolt "})
    params = route.calls.last.request.url.params
    assert params["q"] == '!"Lightning Bolt" game:paper'
    assert params["unique"] == "prints"
    assert params["order"] == "released"
    assert params["dir"] == "desc"


def test_prints_shares_search_rate_limit_bucket(tmp_path):
    with respx.mock(assert_all_called=False) as mock:
        mock.get(SEARCH_URL).respond(200, json={"data": []})
        settings = RateLimitSettings(search_per_minute=2)
        with _client(tmp_path, rate_limit_settings=settings) as client:
            assert client.get("/v1/cards/prints", params={"name": "Sol Ring"}).status_code == 200
            assert client.get("/v1/cards/compare", params={"name": "Sol Ring"}).status_code == 200
            limited = client.get("/v1/cards/prints", params={"name": "Sol Ring"})
    assert limited.status_code == 429
