"""Shared client: body size cap, redirect and https rules, credential posts, cart shapes."""
from __future__ import annotations

import gzip
import logging

import httpx
import pytest
import respx

from cz_mtg_compare import http_client
from cz_mtg_compare.adapters.blacklotus import CART_CONTENT_URL, BlackLotusAdapter
from cz_mtg_compare.adapters.najada import AUTH_LOGIN_URL, NajadaAdapter
from cz_mtg_compare.adapters.tolarie import CART_URL as TOLARIE_CART_URL
from cz_mtg_compare.adapters.tolarie import LOGIN_URL as TOLARIE_LOGIN_URL
from cz_mtg_compare.adapters.tolarie import TolarieAdapter
from cz_mtg_compare.adapters.untap import CART_URL as UNTAP_CART_URL
from cz_mtg_compare.adapters.untap import UntapAdapter
from cz_mtg_compare.aggregator import Aggregator
from cz_mtg_compare.http_client import UnsafeResponse, get_client
from cz_mtg_compare.models import SearchQuery

from ._factories import StubAdapter

URL = "https://shop.example/x"


async def _get(url: str = URL, **kwargs) -> httpx.Response:
    client = await get_client()
    return await client.get(url, **kwargs)


@pytest.mark.parametrize("compressed", [False, True])
async def test_body_stays_readable(compressed):
    body = b'{"a": 1}'
    headers = {"content-encoding": "gzip"} if compressed else {}
    with respx.mock:
        respx.get(URL).respond(200, content=gzip.compress(body) if compressed else body, headers=headers)
        response = await _get()
    assert response.json() == {"a": 1}
    assert response.text == body.decode()


async def test_decoded_body_above_the_cap_is_refused(monkeypatch):
    monkeypatch.setattr(http_client, "MAX_RESPONSE_BYTES", 1000)
    with respx.mock:
        respx.get(URL).respond(200, content=gzip.compress(b"a" * 5000), headers={"content-encoding": "gzip"})
        with pytest.raises(UnsafeResponse, match="too large"):
            await _get()


async def test_redirect_body_is_capped_too(monkeypatch):
    monkeypatch.setattr(http_client, "MAX_RESPONSE_BYTES", 1000)
    with respx.mock:
        respx.get(URL).respond(302, headers={"location": "/y"}, content=b"a" * 5000)
        with pytest.raises(UnsafeResponse, match="too large"):
            await _get()


@pytest.mark.parametrize(
    "start, target",
    [
        (URL, "https://www.shop.example/y"),
        (URL, "/y"),
        ("https://cdn.shop.example/x", "https://shop.example/y"),
    ],
)
async def test_same_site_redirects_are_followed(start, target):
    with respx.mock:
        respx.get(start).respond(302, headers={"location": target})
        respx.get(str(httpx.URL(start).join(target))).respond(200, text="ok")
        assert (await _get(start)).text == "ok"


@pytest.mark.parametrize(
    "target, status, method",
    [
        ("http://127.0.0.1:2019/config/", 302, "GET"),
        ("http://shop.example/y", 302, "GET"),
        ("https://other.example/y", 302, "GET"),
        ("https://other.example/y", 307, "POST"),
    ],
)
async def test_redirect_off_the_site_or_off_https_is_refused(target, status, method):
    client = await get_client()
    with respx.mock(assert_all_called=False) as mock:
        mock.route(url=URL).respond(status, headers={"location": target})
        foreign = mock.route(url=target).respond(200)
        with pytest.raises(UnsafeResponse):
            await client.request(method, URL)
        assert not foreign.called


async def test_plain_http_first_request_is_refused():
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get("http://shop.example/x").respond(200)
        with pytest.raises(UnsafeResponse):
            await _get("http://shop.example/x")
        assert not route.called


async def test_unfollowed_redirect_is_returned_untouched():
    with respx.mock:
        respx.get(URL).respond(302, headers={"location": "https://other.example/y"})
        response = await _get(follow_redirects=False)
    assert response.status_code == 302


async def test_unsafe_response_is_not_a_breaker_fault():
    assert issubclass(UnsafeResponse, httpx.HTTPError)
    assert not issubclass(UnsafeResponse, httpx.TransportError)
    adapter = StubAdapter("tolarie", raise_exc=UnsafeResponse("response too large"))
    agg = Aggregator([adapter], failure_threshold=1, cooldown_s=1000)
    for name in ("a", "b"):
        result = await agg.search_with_status(SearchQuery(name=name))
        assert result.shops[0].error.code == "adapter_error"
    assert adapter.call_count == 2


def test_httpx_request_lines_are_not_logged():
    assert logging.getLogger("httpx").level == logging.WARNING


# --- account features ----------------------------------------------------------------


async def test_najada_login_does_not_follow_redirects(monkeypatch):
    monkeypatch.setenv("CZ_MTG_NAJADA_USER", "alice@example.com")
    monkeypatch.setenv("CZ_MTG_NAJADA_PASS", "secret")
    with respx.mock(assert_all_called=False) as mock:
        mock.post(AUTH_LOGIN_URL).respond(307, headers={"location": "https://other.example/login"})
        other = mock.post("https://other.example/login").respond(200, json={"auth_token": "t"})
        with pytest.raises(httpx.HTTPStatusError):
            await NajadaAdapter().login()
        assert not other.called


async def test_tolarie_login_does_not_follow_redirects(monkeypatch):
    monkeypatch.setenv("CZ_MTG_TOLARIE_USER", "bob")
    monkeypatch.setenv("CZ_MTG_TOLARIE_PASS", "pass")
    form = '<input name="csrfmiddlewaretoken" value="token">'
    with respx.mock(assert_all_called=False) as mock:
        mock.get(TOLARIE_LOGIN_URL).respond(200, text=form)
        mock.post(TOLARIE_LOGIN_URL).respond(307, headers={"location": "https://other.example/login"})
        other = mock.post("https://other.example/login").respond(200)
        with pytest.raises(Exception, match="tolarie login failed"):
            await TolarieAdapter().login()
        assert not other.called


@pytest.mark.parametrize(
    "adapter_class, url", [(BlackLotusAdapter, CART_CONTENT_URL), (UntapAdapter, UNTAP_CART_URL)]
)
async def test_non_json_cart_response_is_not_echoed(adapter_class, url):
    adapter = adapter_class()
    adapter._authenticated = True
    with respx.mock:
        respx.get(url__startswith=url).respond(200, text="<html>private</html>")
        cart = await adapter.view_cart()
    assert cart == {"items": [], "note": "cart response was not JSON"}


async def test_tolarie_cart_items_carry_no_remove_url():
    adapter = TolarieAdapter()
    adapter._authenticated = True
    html = '<table><tr><td><a href="/eshop/cart/del-buy/11/">x</a></td></tr></table>'
    with respx.mock:
        respx.get(TOLARIE_CART_URL).respond(200, text=html)
        cart = await adapter.view_cart()
    assert cart["items"] == [{"cart_item_id": "11", "row_text": "x"}]
