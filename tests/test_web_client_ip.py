"""client_ip helper: ASGI client host with an "unknown" fallback."""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from cz_mtg_compare.web.client_ip import client_ip


def test_client_ip_returns_asgi_client_host():
    app = FastAPI()

    @app.get("/ip")
    def ip(request: Request) -> dict[str, str]:
        return {"ip": client_ip(request)}

    # X-Forwarded-For is only honoured by uvicorn for trusted peers, never here.
    r = TestClient(app).get("/ip", headers={"X-Forwarded-For": "9.9.9.9"})
    assert r.json() == {"ip": "testclient"}


def test_client_ip_unknown_without_client():
    assert client_ip(SimpleNamespace(client=None)) == "unknown"  # type: ignore[arg-type]


def test_web_entry_point_passes_trusted_proxies(monkeypatch):
    import sys
    from unittest.mock import patch

    from cz_mtg_compare.web.main import main

    monkeypatch.setattr(sys, "argv", ["cz-mtg-compare-web"])
    with patch("uvicorn.run") as run:
        monkeypatch.delenv("CZ_MTG_TRUSTED_PROXIES", raising=False)
        main()
        assert run.call_args.kwargs["proxy_headers"] is True
        assert run.call_args.kwargs["forwarded_allow_ips"] == "127.0.0.1"
        monkeypatch.setenv("CZ_MTG_TRUSTED_PROXIES", "10.0.0.0/8")
        main()
        assert run.call_args.kwargs["forwarded_allow_ips"] == "10.0.0.0/8"
