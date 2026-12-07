from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import os
from importlib import metadata
from urllib.parse import urlsplit

import httpx

from . import __version__

_PACKAGE = "cz-mtg-compare-mcp"
_FALLBACK_HOMEPAGE = "https://github.com/xvyslo05/czech-mtg-price-comparator"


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

_client: httpx.AsyncClient | None = None
_client_lock = asyncio.Lock()
_host_semaphores: dict[str, asyncio.Semaphore] = {}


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
                http2=True,
            )
    return _client


async def close_client() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None


def is_same_site(url: str, host: str) -> bool:
    """Whether ``url`` is an https URL on the shop ``host`` or a subdomain of its
    registrable domain (the last two labels: fine for the .cz/.eu/.com shops here).
    Shop-supplied hrefs must pass this before being fetched server-side."""
    parts = urlsplit(url)
    hostname = (parts.hostname or "").casefold()
    host = host.casefold()
    if parts.scheme != "https" or not hostname or not host:
        return False
    registrable = ".".join(host.split(".")[-2:])
    return hostname == host or hostname == registrable or hostname.endswith("." + registrable)


def _host_sem(host: str) -> asyncio.Semaphore:
    sem = _host_semaphores.get(host)
    if sem is None:
        sem = asyncio.Semaphore(PER_HOST_CONCURRENCY)
        _host_semaphores[host] = sem
    return sem


@asynccontextmanager
async def host_slot(host: str) -> AsyncIterator[None]:
    sem = _host_sem(host)
    async with sem:
        yield
