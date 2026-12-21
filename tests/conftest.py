from __future__ import annotations

import os
from pathlib import Path

import pytest

from cz_mtg_compare import fx as _fx
from cz_mtg_compare import http_client as _http_client

FIXTURES = Path(__file__).parent / "fixtures"

# ``cz_mtg_compare.web.app`` builds the module-level ``app`` at import time,
# which refuses to start without a public base URL; set it before collection.
os.environ.setdefault("CZ_MTG_PUBLIC_BASE_URL", "http://localhost:8080")


@pytest.fixture(autouse=True)
def _public_base_url_loopback(monkeypatch):
    """A bare ``create_app()`` needs the base URL (loopback = development);
    tests of the refusal or of production opt out with delenv / setenv."""
    monkeypatch.setenv("CZ_MTG_PUBLIC_BASE_URL", "http://localhost:8080")


@pytest.fixture(autouse=True)
def _isolate_fx_cache(tmp_path, monkeypatch):
    """Keep the FX layer hermetic: tests must never read the developer's real
    ~/.cache/cz-mtg-compare/fx/rates.json (a populated cache shadows the static
    defaults some tests assert) nor write to it. Point the cache dir at a per-test
    tmp dir and clear the module-level memory cache on both sides."""
    monkeypatch.setenv("CZ_MTG_FX_CACHE", str(tmp_path / "fx-cache"))
    _fx._reset_cache()
    yield
    _fx._reset_cache()


@pytest.fixture(autouse=True)
def _isolate_scryfall_cache(tmp_path, monkeypatch):
    """The daily maintenance prunes the default Scryfall cache directory;
    tests must never touch the developer's real one."""
    monkeypatch.setenv("CZ_MTG_SCRYFALL_CACHE", str(tmp_path / "scryfall-default"))


class _OfflineScryfall:
    """Default Scryfall client for services built without one: knows no card,
    so every name stays unresolved and tests never touch the network or the
    developer's real Scryfall cache."""

    def cached(self, name):
        return None

    async def resolve(self, name, *, exact=False):
        return None

    async def exact_many(self, names):
        return {}

    def exact_cached(self, names):
        return {}

    async def printed_names(self, name):
        return set()

    async def autocomplete(self, query, *, limit=10):
        return []

    async def prints(self, name):
        return []

    async def popular_containing(self, text):
        return []


@pytest.fixture(autouse=True)
def _offline_default_scryfall(monkeypatch):
    monkeypatch.setattr("cz_mtg_compare.service.ScryfallClient", _OfflineScryfall)


@pytest.fixture(autouse=True)
def _quota_and_billing_off_by_default(monkeypatch):
    """Most web tests build ``create_app`` on the default tableless in-memory
    DB and call search endpoints anonymously; quota/billing tests opt in via
    explicit ``QuotaSettings(enabled=True, ...)`` and injected providers."""
    monkeypatch.setenv("CZ_MTG_QUOTA_ENABLED", "false")
    for name in (
        "CZ_MTG_STRIPE_SECRET_KEY",
        "CZ_MTG_STRIPE_WEBHOOK_SECRET",
        "CZ_MTG_BILLING_DEV_FAKE",
        "CZ_MTG_QUOTA_HASH_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture
def load_fixture(fixtures_dir: Path):
    def _load(name: str) -> str:
        return (fixtures_dir / name).read_text(encoding="utf-8")

    return _load


@pytest.fixture(autouse=True)
def _no_host_pacing(monkeypatch):
    """Real pacing would slow adapter tests down; pacing tests set their own
    intervals. Pause and pacing state never leaks between tests."""
    monkeypatch.setattr(_http_client, "HOST_MIN_INTERVAL_S", {})
    for name in ("_host_locks", "_next_start", "_pause_until", "_pause_recorded_at"):
        monkeypatch.setattr(_http_client, name, {})


@pytest.fixture(autouse=True)
async def _reset_http_client():
    """The shared httpx.AsyncClient is bound to its creation event loop.
    pytest-asyncio creates a fresh loop per test, so we must release the client
    between tests to avoid 'Event loop is closed' errors.
    """
    yield
    try:
        await _http_client.close_client()
    except Exception:  # noqa: BLE001 - teardown: drop a client that cannot close
        _http_client._client = None
