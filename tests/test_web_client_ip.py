"""client_ip helper: ASGI client host with an "unknown" fallback."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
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
    monkeypatch.setenv("CZ_MTG_PUBLIC_BASE_URL", "http://127.0.0.1:8080")  # required to start
    with patch("uvicorn.run") as run:
        monkeypatch.delenv("CZ_MTG_TRUSTED_PROXIES", raising=False)
        main()
        assert run.call_args.kwargs["proxy_headers"] is True
        assert run.call_args.kwargs["access_log"] is False
        assert run.call_args.kwargs["forwarded_allow_ips"] == "127.0.0.1"
        monkeypatch.setenv("CZ_MTG_TRUSTED_PROXIES", "10.0.0.0/8")
        main()
        assert run.call_args.kwargs["forwarded_allow_ips"] == "10.0.0.0/8"


def test_web_entry_point_refuses_without_public_base_url(monkeypatch):
    import sys
    from unittest.mock import patch

    from cz_mtg_compare.web.main import main

    monkeypatch.setattr(sys, "argv", ["cz-mtg-compare-web"])
    for value in (None, "  "):
        if value is None:
            monkeypatch.delenv("CZ_MTG_PUBLIC_BASE_URL", raising=False)
        else:
            monkeypatch.setenv("CZ_MTG_PUBLIC_BASE_URL", value)
        with patch("uvicorn.run") as run, pytest.raises(SystemExit) as exc:
            main()
        assert "CZ_MTG_PUBLIC_BASE_URL" in str(exc.value) and "loopback" in str(exc.value)
        run.assert_not_called()
