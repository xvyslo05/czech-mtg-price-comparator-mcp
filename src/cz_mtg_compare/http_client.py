from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from importlib import metadata
from urllib.parse import urlsplit

import httpx

from . import __version__

log = logging.getLogger(__name__)
# httpx logs every outgoing URL (searched card names included) at INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)

_PACKAGE = "cz-mtg-compare-mcp"
_FALLBACK_HOMEPAGE = "https://github.com/cardtutor/czech-mtg-price-comparator-mcp"


def build_user_agent() -> str:
    """``CardTutor/<version> (+<contact>)``. The contact is ``CZ_MTG_CONTACT``
    (URL or e-mail) or else the project homepage from ``pyproject.toml``. A
    contact with control characters (CR/LF would break every request) is
    ignored."""
    try:
        dist = metadata.distribution(_PACKAGE)
        homepage = next(
            (v.split(",", 1)[1].strip() for v in dist.metadata.get_all("Project-URL") or []
             if v.startswith("Homepage,")),
            _FALLBACK_HOMEPAGE,
        )
    except metadata.PackageNotFoundError:
        homepage = _FALLBACK_HOMEPAGE
    contact = os.environ.get("CZ_MTG_CONTACT", "").strip()
    if not contact or any(ord(ch) < 32 or ord(ch) == 127 for ch in contact):
        contact = homepage
    return f"CardTutor/{__version__} (+{contact})"


USER_AGENT = build_user_agent()
DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
PER_HOST_CONCURRENCY = 3
# Largest decoded response body accepted, and the longest redirect chain.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_REDIRECTS = 5
# Request extension holding the host a redirect chain started at (httpx copies
# extensions to the redirect requests).
_ORIGIN_EXTENSION = "cz_mtg_origin_host"

HOST_MIN_INTERVAL_ENV = "CZ_MTG_HOST_MIN_INTERVAL"
RETRY_AFTER_DEFAULT_S = 5.0
RETRY_AFTER_MAX_S = 30.0
_PAUSE_RECORD_TTL_S = 120.0
# A request facing a longer 429 pause than this is not sent (``HostPaused``).
PAUSE_WAIT_MAX_S = 5.0


class UnsafeResponse(httpx.HTTPError):
    """Raised by the shared client's hooks for a response above
    ``MAX_RESPONSE_BYTES`` or a request that leaves https or the site it started
    at. It is not an ``httpx.TransportError``."""


class HostPaused(httpx.HTTPError):
    """Raised by ``host_slot`` when the host's 429 pause has more than
    ``PAUSE_WAIT_MAX_S`` left: the request was not sent. It is not an
    ``httpx.TransportError``. ``remaining`` is the rest of the pause in seconds."""

    def __init__(self, message: str, remaining: float = 0.0) -> None:
        super().__init__(message)
        self.remaining = remaining


def describe_error(exc: BaseException) -> str:
    """``exc`` for a log line: the class name, plus status code and host of an
    HTTP status error. Never the URL's path or query (searched card names)."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{type(exc).__name__} {exc.response.status_code} {exc.request.url.host}"
    return type(exc).__name__


def normalize_host(host: str) -> str:
    """Lowercase and drop a leading ``www.``: host_slot keys and request URL hosts
    both go through this so ``blacklotus.cz`` matches ``www.blacklotus.cz``."""
    host = host.strip().lower()
    return host[4:] if host.startswith("www.") else host


def _parse_host_intervals(raw: str) -> dict[str, float]:
    result: dict[str, float] = {}
    for part in raw.split(","):
        if not part.strip():
            continue
        try:
            host, sep, seconds = part.partition("=")
            value = float(seconds)
            if not host.strip() or not sep or not 0 <= value < float("inf"):
                raise ValueError
        except ValueError as exc:
            raise ValueError(
                f"{HOST_MIN_INTERVAL_ENV} must look like 'host=seconds,host=seconds'"
            ) from exc
        result[normalize_host(host)] = value
    return result


def _load_host_intervals() -> dict[str, float]:
    defaults = {
        "axionnow.com": 0.5,
        "shop.threeforonetrading.com": 0.5,
        "gateway.mtgspot.pl": 0.25,
        "untap.cz": 0.25,
        # ~1 MB search pages: keep the request rate low.
        "magicstore.it": 0.5,
    }
    return {**defaults, **_parse_host_intervals(os.environ.get(HOST_MIN_INTERVAL_ENV, ""))}


# Minimum seconds between two request starts per host (absent = no pacing).
HOST_MIN_INTERVAL_S: dict[str, float] = _load_host_intervals()

_client: httpx.AsyncClient | None = None
_client_lock = asyncio.Lock()
_host_semaphores: dict[str, asyncio.Semaphore] = {}
_host_locks: dict[str, asyncio.Lock] = {}
_next_start: dict[str, float] = {}
_pause_until: dict[str, float] = {}
_pause_recorded_at: dict[str, float] = {}


def _now() -> float:
    return time.monotonic()


def _retry_after_s(header: str | None) -> float:
    """Seconds to pause after a 429: ``Retry-After`` as seconds or HTTP-date,
    missing/unparseable -> 5 s, capped at 30 s."""
    value = (header or "").strip()
    if not value:
        return RETRY_AFTER_DEFAULT_S
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            seconds = (when - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError):
            return RETRY_AFTER_DEFAULT_S
    if not 0 <= seconds < float("inf"):
        return 0.0 if seconds < 0 else RETRY_AFTER_MAX_S
    return min(seconds, RETRY_AFTER_MAX_S)


def pause_host(host: str, seconds: float) -> None:
    """Hold new requests to ``host`` for ``seconds``: host_slot waits, or raises
    ``HostPaused`` while more than ``PAUSE_WAIT_MAX_S`` is left."""
    key = normalize_host(host)
    now = _now()
    _pause_until[key] = max(_pause_until.get(key, 0.0), now + seconds)
    _pause_recorded_at[key] = now


def pause_remaining(host: str) -> float:
    """Seconds until ``host_slot`` lets new requests to ``host`` start again after a 429."""
    return max(0.0, _pause_until.get(normalize_host(host), 0.0) - _now())


def pause_recorded(host: str) -> bool:
    """Whether a 429 pause was recorded for ``host`` recently."""
    at = _pause_recorded_at.get(normalize_host(host))
    return at is not None and _now() - at <= _PAUSE_RECORD_TTL_S


async def _on_request(request: httpx.Request) -> None:
    """Runs for every hop of a redirect chain: https only, and only within the
    site the chain started at (a subdomain may redirect to its parent and back)."""
    origin = request.extensions.setdefault(_ORIGIN_EXTENSION, request.url.host)
    host = request.url.host
    if request.url.scheme == "https" and (
        is_same_site(f"https://{host}/", origin) or is_same_site(f"https://{origin}/", host)
    ):
        return
    log.warning("blocked request to %s (started at %s)", host, origin)
    exc = UnsafeResponse("request leaves https or the site it started at")
    exc.request = request
    raise exc


async def _on_response(response: httpx.Response) -> None:
    if response.status_code == 429:
        host = response.request.url.host
        header = response.headers.get("Retry-After")
        seconds = _retry_after_s(header)
        pause_host(host, seconds)
        log.warning("429 from %s (Retry-After %.40r), pausing %.1f s", host, header, seconds)
    # Read the body here, decoded and capped; redirect responses included.
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            exc = UnsafeResponse("response too large")
            exc.request = response.request
            raise exc
        chunks.append(chunk)
    response._content = b"".join(chunks)  # what aread() would set; the body is read once, here


async def get_client() -> httpx.AsyncClient:
    global _client
    if _client is not None and not _client.is_closed:
        return _client
    async with _client_lock:
        if _client is None or _client.is_closed:
            _client = httpx.AsyncClient(
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept-Language": "cs-CZ,cs;q=0.9,en;q=0.8",
                },
                timeout=DEFAULT_TIMEOUT,
                follow_redirects=True,
                max_redirects=MAX_REDIRECTS,
                http2=True,
                event_hooks={"request": [_on_request], "response": [_on_response]},
            )
    return _client


async def close_client() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None


def is_same_site(url: str, host: str) -> bool:
    """Whether ``url`` is an https URL on the shop ``host`` or a subdomain of it
    (a leading ``www.`` is ignored on both sides). Deliberately no "last two
    labels" shortcut: that is wrong for suffixes like ``co.uk``. Shop-supplied
    hrefs must pass this before being fetched server-side or shown as links."""
    if "\\" in url:
        return False  # browsers read a backslash as a slash, Python does not
    try:
        # urlsplit itself raises ValueError on a malformed host ("https://[x]/");
        # a bad shop href must be a "no", never an exception for the caller.
        parts = urlsplit(url)
        hostname = normalize_host(parts.hostname or "")
    except ValueError:
        return False
    allowed = normalize_host(host)
    if parts.scheme != "https" or not hostname or not allowed:
        return False
    return hostname == allowed or hostname.endswith("." + allowed)


def _host_sem(host: str) -> asyncio.Semaphore:
    sem = _host_semaphores.get(host)
    if sem is None:
        sem = asyncio.Semaphore(PER_HOST_CONCURRENCY)
        _host_semaphores[host] = sem
    return sem


async def _pace(key: str) -> None:
    """Wait until a new request to ``key`` may start (min interval, 429 pause),
    then reserve the next start time. Sleeps under a per-host lock so concurrent
    callers queue up one interval apart; never blocks the event loop. Raises
    ``HostPaused`` while the 429 pause has more than ``PAUSE_WAIT_MAX_S`` left,
    also for a caller already waiting; the interval queue is never cut."""
    interval = HOST_MIN_INTERVAL_S.get(key, 0.0)
    lock = _host_locks.get(key)
    if lock is None:
        lock = _host_locks[key] = asyncio.Lock()
    async with lock:
        while True:
            now = _now()
            # Compared this way round so a pause of exactly the limit is waited out.
            if _pause_until.get(key, 0.0) > now + PAUSE_WAIT_MAX_S:
                raise HostPaused(f"{key} asked us to wait", _pause_until[key] - now)
            ready = max(_pause_until.get(key, 0.0), _next_start.get(key, 0.0))
            if ready <= now:
                break
            await asyncio.sleep(ready - now)
        if interval:
            _next_start[key] = _now() + interval


@asynccontextmanager
async def host_slot(host: str) -> AsyncIterator[None]:
    key = normalize_host(host)
    sem = _host_sem(key)
    async with sem:
        await _pace(key)
        yield
