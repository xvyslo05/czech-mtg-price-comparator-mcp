"""scripts/beta_stats.py: numbers, quota-tz day boundary, no personal data in output."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cz_mtg_compare.db.models import Base, Feedback, OAuthIdentity, SearchUsage, User

_spec = importlib.util.spec_from_file_location(
    "beta_stats", Path(__file__).resolve().parents[1] / "scripts" / "beta_stats.py"
)
beta_stats = importlib.util.module_from_spec(_spec)
sys.modules["beta_stats"] = beta_stats
_spec.loader.exec_module(beta_stats)

PRAGUE = ZoneInfo("Europe/Prague")
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)  # 2026-12-06 in Prague
D1, D2 = date(2026, 12, 5), date(2026, 12, 6)
EMAILS = ("alice@example.com", "bob@example.com", "carol@example.com")
IP_A, IP_B = "ip:" + "a1" * 16, "ip:" + "b2" * 16


def _usage(subject, day, kind, key, user_id=None, label=None):
    return SearchUsage(
        subject=subject, user_id=user_id, day=day, kind=kind, key=key, label=label or key.title()
    )


@pytest.fixture
async def db(tmp_path):
    path = tmp_path / "stats.sqlite"
    sync = sqlalchemy.create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(sync)
    sync.dispose()
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        # alice: created 2026-12-05 22:30 UTC = 23:30 Prague (D1), verified
        # bob: created 2026-12-05 23:30 UTC = 00:30 Prague on D2, unverified
        # carol: created via Google on D2, verified; dave: old account
        alice = User(id="u-alice", email=EMAILS[0], email_verified=True,
                     created_at=datetime(2026, 12, 5, 22, 30, tzinfo=timezone.utc))
        bob = User(id="u-bob", email=EMAILS[1], email_verified=False,
                   created_at=datetime(2026, 12, 5, 23, 30, tzinfo=timezone.utc))
        carol = User(id="u-carol", email=EMAILS[2], email_verified=True, password_hash=None,
                     created_at=datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc))
        dave = User(id="u-dave", email="dave@example.com", email_verified=True,
                    created_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
        s.add_all([alice, bob, carol, dave])
        await s.flush()
        s.add(OAuthIdentity(provider="google", provider_user_id="g1", user_id="u-carol",
                            email=EMAILS[2], created_at=datetime(2026, 12, 6, 9, 0, 1, tzinfo=timezone.utc)))
        s.add_all([
            _usage("user:u-alice", D1, "card", "lightning bolt", "u-alice", "Lightning Bolt"),
            _usage("user:u-alice", D1, "card", "counterspell", "u-alice", "Counterspell"),
            _usage("user:u-alice", D1, "decklist", "deckhash1", "u-alice", "list"),
            _usage("user:u-bob", D2, "card", "lightning bolt", "u-bob", "Lightning Bolt"),
            _usage("user:u-alice", D2, "decklist", "deckhash2", "u-alice", "list"),
            _usage(IP_A, D1, "card", "lightning bolt"),
            _usage(IP_A, D2, "card", "counterspell"),
            _usage(IP_B, D2, "card", "lightning bolt"),
            _usage(IP_B, D2, "card", "sol ring"),
        ])
        s.add_all([
            Feedback(category="bug", message="x", email=EMAILS[0], user_id="u-alice",
                     created_at=datetime(2026, 12, 5, 22, 59, tzinfo=timezone.utc)),   # D1
            Feedback(category="bug", message="y",
                     created_at=datetime(2026, 12, 5, 23, 0, tzinfo=timezone.utc)),    # D2 (00:00 Prague)
        ])
        await s.commit()
    async with factory() as s:
        yield s
    await engine.dispose()


async def test_numbers_and_day_boundary(db):
    stats = await beta_stats.collect_stats(db, NOW, days=2, tz=PRAGUE)
    d1, d2 = stats["rows"]
    assert (d1["day"], d2["day"]) == ("2026-12-05", "2026-12-06")
    # alice 23:30 Prague stays D1; bob 00:30 Prague is D2 even though UTC says D1
    assert (d1["new_accounts"], d1["verified"], d1["via_google"]) == (1, 1, 0)
    assert (d2["new_accounts"], d2["verified"], d2["via_google"]) == (2, 1, 1)
    assert (d1["active_users"], d2["active_users"]) == (1, 2)
    assert (d1["card_signed_in"], d1["list_signed_in"]) == (2, 1)
    assert (d2["card_signed_in"], d2["list_signed_in"]) == (1, 1)
    assert (d1["card_anon"], d2["card_anon"], d1["list_anon"], d2["list_anon"]) == (1, 3, 0, 0)
    assert (d1["anon_visitors"], d2["anon_visitors"]) == (1, 2)
    assert (d1["feedback"], d2["feedback"]) == (1, 1)  # Prague midnight boundary
    t = stats["totals"]
    assert t["new_accounts"] == 3 and t["active_users"] == 2 and t["anon_visitors"] == 2
    assert t["feedback"] == 2
    assert stats["accounts_total"] == 4 and stats["accounts_verified_total"] == 3
    top = {c["name"]: c["count"] for c in stats["top_cards"]}
    assert top == {"Lightning Bolt": 4, "Counterspell": 2, "Sol Ring": 1}
    assert stats["top_cards"][0]["name"] == "Lightning Bolt"


async def test_days_window_excludes_older_rows(db):
    stats = await beta_stats.collect_stats(db, NOW, days=1, tz=PRAGUE)
    assert [r["day"] for r in stats["rows"]] == ["2026-12-06"]
    assert stats["totals"]["card_signed_in"] == 1
    assert stats["totals"]["feedback"] == 1


async def test_output_has_no_personal_data(db):
    stats = await beta_stats.collect_stats(db, NOW, days=2, tz=PRAGUE)
    blob = beta_stats.render_text(stats) + json.dumps(stats)
    for secret in (*EMAILS, "dave@example.com", IP_A, IP_B, "a1a1a1", "b2b2b2", "u-alice", "user:"):
        assert secret not in blob
    assert "Lightning Bolt" in blob
    assert json.loads(json.dumps(stats))["totals"] == stats["totals"]


async def test_read_only(db):
    before = (await db.execute(sqlalchemy.text("select count(*) from search_usage"))).scalar_one()
    await beta_stats.collect_stats(db, NOW, days=2, tz=PRAGUE)
    assert not db.new and not db.dirty and not db.deleted
    after = (await db.execute(sqlalchemy.text("select count(*) from search_usage"))).scalar_one()
    assert before == after


async def test_cli_leaves_a_sqlite_file_untouched(tmp_path, monkeypatch, capsys):
    import hashlib

    path = tmp_path / "ro.sqlite"
    sync = sqlalchemy.create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(sync)
    with sync.connect() as conn:
        mode = conn.execute(sqlalchemy.text("PRAGMA journal_mode")).scalar()
    sync.dispose()
    assert mode == "delete"
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    monkeypatch.setenv("CZ_MTG_DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    await beta_stats._run(14, False)
    assert "Accounts total" in capsys.readouterr().out

    sync = sqlalchemy.create_engine(f"sqlite:///{path}")
    with sync.connect() as conn:
        assert conn.execute(sqlalchemy.text("PRAGMA journal_mode")).scalar() == "delete"
    sync.dispose()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["ro.sqlite"]  # no -wal / -shm / journal
