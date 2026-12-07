"""Client address as seen by the ASGI app."""

from __future__ import annotations

from fastapi import Request


def client_ip(request: Request) -> str:
    """The ASGI client host. Behind a proxy uvicorn rewrites it from
    ``X-Forwarded-For`` only when the TCP peer is in the trusted-proxy
    list (``CZ_MTG_TRUSTED_PROXIES``), so callers can rely on it."""
    return request.client.host if request.client else "unknown"
