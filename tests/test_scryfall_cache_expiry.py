"""Scryfall disk cache: max age per kind, stale reads while backing off, daily prune."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
import respx

from cz_mtg_compare.scryfall import ScryfallClient, prune_cache

NAMED = "https://api.scryfall.com/cards/named"
SEARCH = "https://api.scryfall.com/cards/search"
DAY = 24 * 3600


@pytest.fixture(autouse=True)
def _no_throttle(monkeypatch):
    monkeypatch.setattr("cz_mtg_compare.scryfall.MIN_REQUEST_INTERVAL_S", 0)


def _age(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


def _card(name: str = "Sol Ring") -> dict:
    return {"name": name, "set": "c21", "layout": "normal"}


async def test_exact_fresh_is_served_stale_is_refetched(tmp_path: Path):
    client = ScryfallClient(cache_dir=tmp_path)
    path = client._cache_path("exact", "Sol Ring")
    path.write_text(json.dumps(_card()), encoding="utf-8")
    _age(path, 29 * DAY)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(NAMED).respond(200, json=_card() | {"set": "new"})
        assert (await client.resolve("Sol Ring", exact=True)).set_code == "C21"
        assert not route.called
        _age(path, 31 * DAY)
        assert (await client.resolve("Sol Ring", exact=True)).set_code == "NEW"
        assert route.call_count == 1
    assert time.time() - path.stat().st_mtime < 60  # rewritten


async def test_exact_many_stale_is_a_miss_and_rewritten(tmp_path: Path):
    client = ScryfallClient(cache_dir=tmp_path)
    path = client._cache_path("exact", "Sol Ring")
    path.write_text(json.dumps(_card()), encoding="utf-8")
    _age(path, 31 * DAY)
    with respx.mock() as mock:
        route = mock.post("https://api.scryfall.com/cards/collection").respond(
            200, json={"data": [_card() | {"set": "new"}]}
        )
        found = await client.exact_many(["Sol Ring"])
    assert route.called and found["sol ring"].set_code == "NEW"
    assert time.time() - path.stat().st_mtime < 60


def test_exact_cached_returns_stale_files(tmp_path: Path):
    client = ScryfallClient(cache_dir=tmp_path)
    path = client._cache_path("exact", "Sol Ring")
    path.write_text(json.dumps(_card()), encoding="utf-8")
    _age(path, 200 * DAY)  # stale, but the prune still keeps it (365 days)
    assert prune_cache(tmp_path) == 0
    assert client.exact_cached(["Sol Ring"])["sol ring"].name == "Sol Ring"
    assert client._read_exact_cache(["Sol Ring"])[1] == ["Sol Ring"]  # but not fresh


async def test_printed_names_fresh_stale(tmp_path: Path):
    client = ScryfallClient(cache_dir=tmp_path)
    path = client._cache_path("printed-names", "Sol Ring")
    path.write_text(json.dumps({"names": ["Sonnenring"]}), encoding="utf-8")
    _age(path, 29 * DAY)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(SEARCH).respond(
            200, json={"data": [{"printed_name": "Anillo Solar"}], "has_more": False}
        )
        assert await client.printed_names("Sol Ring") == {"Sonnenring"}
        assert not route.called
        _age(path, 31 * DAY)
        assert await client.printed_names("Sol Ring") == {"Anillo Solar"}
    assert json.loads(path.read_text(encoding="utf-8")) == {"names": ["Anillo Solar"]}


async def test_prints_stale_after_seven_days(tmp_path: Path):
    client = ScryfallClient(cache_dir=tmp_path)
    path = client._cache_path("prints", "Sol Ring")
    path.write_text(json.dumps({"prints": []}), encoding="utf-8")
    _age(path, 8 * DAY)
    with respx.mock() as mock:
        route = mock.get(SEARCH).respond(200, json={"data": [], "has_more": False})
        assert await client.prints("Sol Ring") == []
    assert route.called


def test_prune_deletes_only_old_cache_files(tmp_path: Path):
    client = ScryfallClient(cache_dir=tmp_path)
    plan = {
        ("exact", "Old Card", 366 * DAY): True,
        ("exact", "Stale Card", 31 * DAY): False,  # unread as fresh, kept for exact_cached
        ("exact", "New Card", 29 * DAY): False,
        ("printed-names", "Old Card", 31 * DAY): True,
        ("printed-names", "New Card", 1 * DAY): False,
        ("prints", "Old Card", 8 * DAY): True,
        ("prints", "New Card", 6 * DAY): False,
        ("fuzzy", "Old Card", 31 * DAY): True,
        ("fuzzy", "New Card", 29 * DAY): False,
    }
    for (mode, name, age), _gone in plan.items():
        path = client._cache_path(mode, name)
        path.write_text("{}", encoding="utf-8")
        _age(path, age)
    stray = tmp_path / "notes.json"
    stray.write_text("{}", encoding="utf-8")
    _age(stray, 500 * DAY)
    near_miss = tmp_path / "exact-no-hash.json"
    near_miss.write_text("{}", encoding="utf-8")
    _age(near_miss, 500 * DAY)
    subdir = tmp_path / "exact-sub-0123456789abcdef.json"
    subdir.mkdir()
    _age(subdir, 500 * DAY)

    assert prune_cache(tmp_path) == 4
    for (mode, name, _age_s), gone in plan.items():
        assert client._cache_path(mode, name).exists() is (not gone)
    assert stray.exists() and near_miss.exists() and subdir.is_dir()


def test_prune_skips_symlinks_and_survives_a_failing_file(tmp_path: Path, monkeypatch):
    client = ScryfallClient(cache_dir=tmp_path)
    target = tmp_path / "target.txt"
    target.write_text("x", encoding="utf-8")
    _age(target, 500 * DAY)
    link = client._cache_path("prints", "Linked")
    link.symlink_to(target)
    broken = client._cache_path("prints", "Broken")
    broken.write_text("{}", encoding="utf-8")
    _age(broken, 500 * DAY)
    good = client._cache_path("prints", "Good")
    good.write_text("{}", encoding="utf-8")
    _age(good, 500 * DAY)

    real_unlink = Path.unlink

    def flaky(self, *args, **kwargs):
        if self == broken:
            raise OSError("busy")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky)
    assert prune_cache(tmp_path) == 1  # only the good one
    assert link.is_symlink() and target.exists() and broken.exists() and not good.exists()


def test_prune_never_raises(tmp_path: Path):
    assert prune_cache(tmp_path / "missing") == 0
    file_not_dir = tmp_path / "f"
    file_not_dir.write_text("x", encoding="utf-8")
    assert prune_cache(file_not_dir) == 0


async def test_maintenance_prunes_cache_and_survives_failure(tmp_path, monkeypatch):
    from cz_mtg_compare.web import maintenance

    calls = []
    monkeypatch.setattr(maintenance, "prune_cache", lambda: calls.append(1))

    # run_maintenance needs a DB; call the prune step through a failing factory.
    import sqlalchemy.exc

    def factory():
        raise sqlalchemy.exc.SQLAlchemyError("db down")

    import datetime as dt
    from types import SimpleNamespace

    quota = SimpleNamespace(
        clock=lambda: dt.datetime.now(dt.UTC),
        settings=SimpleNamespace(tz=dt.UTC),
        enabled=False,
    )
    await maintenance.run_maintenance(factory, quota)
    assert calls == [1]

    def boom():
        raise OSError("disk")

    monkeypatch.setattr(maintenance, "prune_cache", boom)
    await maintenance.run_maintenance(factory, quota)  # must not raise


async def test_startup_pass_does_not_prune(monkeypatch):
    import datetime as dt
    from types import SimpleNamespace

    import sqlalchemy.exc

    from cz_mtg_compare.web import maintenance

    calls = []
    monkeypatch.setattr(maintenance, "prune_cache", lambda: calls.append(1))

    def factory():
        raise sqlalchemy.exc.SQLAlchemyError("db down")

    quota = SimpleNamespace(
        clock=lambda: dt.datetime.now(dt.UTC), settings=SimpleNamespace(tz=dt.UTC), enabled=False
    )
    await maintenance.run_maintenance(factory, quota, prune=False)
    assert calls == []
