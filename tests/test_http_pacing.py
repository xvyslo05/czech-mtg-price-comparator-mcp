"""Per-host pacing, 429 Retry-After pause and host-key normalization."""
from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from cz_mtg_compare import http_client
from cz_mtg_compare.http_client import (
    HOST_MIN_INTERVAL_ENV,
    _load_host_intervals,
    _parse_host_intervals,
    _retry_after_s,
    host_slot,
    normalize_host,
)


class _FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = _FakeClock()
    monkeypatch.setattr(http_client, "_now", fake)
    monkeypatch.setattr(http_client.asyncio, "sleep", fake.sleep)
    for name in ("_host_semaphores", "_host_locks", "_next_start", "_pause_until", "_pause_recorded_at"):
        monkeypatch.setattr(http_client, name, {})
    monkeypatch.setattr(http_client, "HOST_MIN_INTERVAL_S", {"paced.example": 0.5})
    return fake


async def test_paced_host_starts_are_spaced(clock):
    starts = []
    for _ in range(3):
        async with host_slot("paced.example"):
            starts.append(clock.now)
    assert starts[1] - starts[0] >= 0.5
    assert starts[2] - starts[1] >= 0.5


async def test_concurrent_paced_starts_are_spaced(clock):
    starts = []

    async def one():
        async with host_slot("www.Paced.example"):
            starts.append(clock.now)

    await asyncio.gather(*(one() for _ in range(3)))
    assert starts == pytest.approx([100.0, 100.5, 101.0])


async def test_unpaced_host_is_not_delayed(clock):
    for _ in range(3):
        async with host_slot("free.example"):
            pass
    assert clock.sleeps == []


async def test_429_pause_delays_host_slot(clock):
    http_client.pause_host("www.free.example", 4.0)
    async with host_slot("free.example"):
        assert clock.now == pytest.approx(104.0)
    async with host_slot("other.example"):
        pass  # other hosts unaffected
    assert clock.sleeps == [pytest.approx(4.0)]


@pytest.mark.parametrize("pause", [4.0, 5.0])
async def test_short_429_pause_is_waited_out(clock, pause):
    http_client.pause_host("free.example", pause)
    async with host_slot("free.example"):
        assert clock.now == pytest.approx(100.0 + pause)


async def test_long_429_pause_raises_without_waiting_and_frees_the_slot(clock):
    http_client.pause_host("free.example", 7.0)
    for _ in range(http_client.PER_HOST_CONCURRENCY + 1):
        with pytest.raises(http_client.HostPaused):
            async with host_slot("free.example"):
                pytest.fail("the request must not be sent")
    assert clock.sleeps == []
    assert http_client._host_semaphores["free.example"]._value == http_client.PER_HOST_CONCURRENCY
    assert not isinstance(http_client.HostPaused("x"), httpx.TransportError)


async def test_sleeping_waiter_raises_when_a_longer_pause_arrives(clock, monkeypatch):
    async def sleep_then_pause(seconds):
        await clock.sleep(seconds)
        http_client.pause_host("free.example", 30.0)

    monkeypatch.setattr(http_client.asyncio, "sleep", sleep_then_pause)
    http_client.pause_host("free.example", 4.0)
    with pytest.raises(http_client.HostPaused):
        async with host_slot("free.example"):
            pass
    assert clock.sleeps == [pytest.approx(4.0)]


async def test_pacing_queue_is_not_cut(clock, monkeypatch):
    monkeypatch.setattr(http_client, "HOST_MIN_INTERVAL_S", {"paced.example": 20.0})
    for _ in range(2):
        async with host_slot("paced.example"):
            pass
    assert clock.sleeps == [pytest.approx(20.0)]


async def test_429_log_line_has_host_and_pause_but_no_path(clock, caplog):
    request = httpx.Request("GET", "https://free.example/cards/Sol-Ring?q=Sol+Ring")
    for status in (200, 503):
        await http_client._on_response(httpx.Response(status, request=request))
    assert not caplog.records
    header = "60" + "x" * 500
    await http_client._on_response(httpx.Response(429, headers={"Retry-After": header}, request=request))
    [record] = caplog.records
    message = record.getMessage()
    assert record.levelname == "WARNING"
    assert "free.example" in message and "'60xxx" in message and "pausing 5.0 s" in message
    assert "Sol" not in message and "cards" not in message and len(message) < 120


def test_describe_error_has_status_and_host_but_no_path():
    request = httpx.Request("GET", "https://free.example/cards/Sol-Ring?q=Sol+Ring")
    error = httpx.HTTPStatusError("x", request=request, response=httpx.Response(503, request=request))
    assert http_client.describe_error(error) == "HTTPStatusError 503 free.example"
    assert http_client.describe_error(httpx.ReadTimeout("slow")) == "ReadTimeout"


def test_retry_after_seconds_date_cap_and_missing():
    assert _retry_after_s("12") == 12.0
    assert _retry_after_s("0") == 0.0
    assert _retry_after_s("999") == 30.0
    assert _retry_after_s(None) == 5.0
    assert _retry_after_s("") == 5.0
    assert _retry_after_s("garbage") == 5.0
    soon = format_datetime(datetime.now(UTC) + timedelta(seconds=10), usegmt=True)
    assert 8.0 <= _retry_after_s(soon) <= 10.0
    far = format_datetime(datetime.now(UTC) + timedelta(hours=2), usegmt=True)
    assert _retry_after_s(far) == 30.0
    past = format_datetime(datetime.now(UTC) - timedelta(hours=1), usegmt=True)
    assert _retry_after_s(past) == 0.0


async def test_response_hook_pauses_host_on_429_only(clock):
    request = httpx.Request("GET", "https://www.free.example/x")
    await http_client._on_response(httpx.Response(200, request=request))
    assert not http_client.pause_recorded("free.example")
    await http_client._on_response(httpx.Response(429, headers={"Retry-After": "9"}, request=request))
    assert http_client.pause_recorded("free.example")
    assert http_client._pause_until["free.example"] == pytest.approx(109.0)
    await http_client._on_response(httpx.Response(429, request=httpx.Request("GET", "https://a.example/")))
    assert http_client._pause_until["a.example"] == pytest.approx(105.0)


async def test_shared_client_has_response_hook(monkeypatch):
    monkeypatch.setattr(http_client, "_client", None)
    client = await http_client.get_client()
    try:
        assert http_client._on_response in client.event_hooks["response"]
    finally:
        await http_client.close_client()


def test_env_override_and_invalid(monkeypatch):
    assert _parse_host_intervals("Axionnow.com=0.1, www.untap.cz=0") == {"axionnow.com": 0.1, "untap.cz": 0.0}
    for bad in ("axionnow.com", "axionnow.com=abc", "=1", "a=-1"):
        with pytest.raises(ValueError, match=HOST_MIN_INTERVAL_ENV):
            _parse_host_intervals(bad)
    monkeypatch.setenv(HOST_MIN_INTERVAL_ENV, "axionnow.com=2")
    loaded = _load_host_intervals()
    assert loaded["axionnow.com"] == 2.0
    assert loaded["untap.cz"] == 0.25


_ADAPTERS = Path(http_client.__file__).parent / "adapters"


def _adapter_constants():
    """(host_slot key as the adapter passes it, URL it really requests)."""
    from cz_mtg_compare.adapters import (
        axionnow,
        blacklotus,
        cernyrytir,
        manaleak,
        mtgspot,
        playin,
        threeforone,
        untap,
    )

    return [
        ("axionnow.com", axionnow.SHOP_BASE),
        ("untap.cz", untap.BASE),
        ("gateway.mtgspot.pl", mtgspot.GATEWAY),
        (threeforone.HOST, threeforone.SHOP_BASE),
        ("blacklotus.cz", blacklotus.BASE),
        (manaleak.HOST, manaleak.BASE),
        (playin.HOST, playin.SHOP_BASE),
        (cernyrytir._API_HOST, f"https://{cernyrytir._API_HOST}/"),
    ]


def test_adapter_host_keys_normalize_to_requested_hosts():
    for key, url in _adapter_constants():
        assert normalize_host(key) == normalize_host(urlsplit(url).hostname), (key, url)


def test_every_literal_host_slot_key_is_a_bare_host():
    keys = set()
    for path in _ADAPTERS.glob("*.py"):
        keys.update(re.findall(r'host_slot\("([^"]+)"\)', path.read_text()))
    assert keys
    for key in keys:
        assert normalize_host(key) == key.lower().removeprefix("www.")
        assert "/" not in key and ":" not in key


def test_default_paced_hosts_match_adapter_keys():
    from cz_mtg_compare.adapters import mtgspot, threeforone

    defaults = _load_host_intervals()  # the module dict is emptied for tests by conftest
    for host in ("axionnow.com", "shop.threeforonetrading.com", "gateway.mtgspot.pl", "untap.cz"):
        assert defaults[host] > 0
    assert normalize_host(threeforone.HOST) in defaults
    assert normalize_host(urlsplit(mtgspot.GATEWAY).hostname) in defaults
