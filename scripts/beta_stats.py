"""Read-only product statistics for the open beta, straight from the service DB.

Usage (production, SQLite):

    CZ_MTG_DATABASE_URL=sqlite+aiosqlite:////path/to/prod.sqlite \\
        PYTHONPATH=src python scripts/beta_stats.py [--days 14] [--json]

Days are in the quota time zone (``CZ_MTG_QUOTA_TZ``, default Europe/Prague).
Only SELECTs are issued; nothing is written and no table is created. A SQLite
file is opened read-only (URI ``mode=ro``) and none of the app's connect
pragmas (``journal_mode=WAL`` ...) run, so the script never changes the file or
creates ``-wal`` / ``-shm`` files itself. Run it as the OS user that runs the
service (reading a WAL database needs access to its ``-shm`` file). The output
holds counts and card names only: no e-mail address, user id or IP hash.

Caveats the schema imposes:
* Anonymous usage rows (``ip:`` subjects) are pruned by the app once older than
  yesterday, so the anonymous columns are only meaningful for the last 2 days.
* Deleting an account removes its usage rows and the account itself; those
  disappear from every number here.
* "Via Google" = a Google identity created within a minute of the account.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sqlalchemy import func, select  # noqa: E402
from sqlalchemy.engine import URL, make_url  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine  # noqa: E402

from cz_mtg_compare.db.config import DATABASE_URL_ENV, DatabaseSettings  # noqa: E402
from cz_mtg_compare.db.engine import (  # noqa: E402
    create_engine_from_settings,
    session_factory_from_engine,
)
from cz_mtg_compare.web.startup_guard import is_in_memory_database  # noqa: E402
from cz_mtg_compare.db.models import Feedback, OAuthIdentity, SearchUsage, User  # noqa: E402

TOP_CARDS = 15
GOOGLE_LINK_WINDOW = timedelta(minutes=1)
COLUMNS = (
    "new_accounts",
    "verified",
    "via_google",
    "active_users",
    "card_signed_in",
    "card_anon",
    "list_signed_in",
    "list_anon",
    "anon_visitors",
    "feedback",
)


def quota_tz() -> ZoneInfo:
    name = os.environ.get("CZ_MTG_QUOTA_TZ", "Europe/Prague")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise SystemExit("CZ_MTG_QUOTA_TZ must be an IANA time zone name") from exc


def _local_day(value: datetime, tz: ZoneInfo) -> date:
    if value.tzinfo is None:  # SQLite drops the offset: stored values are UTC
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(tz).date()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


@dataclass
class _Day:
    new_accounts: int = 0
    verified: int = 0
    via_google: int = 0
    card_signed_in: int = 0
    card_anon: int = 0
    list_signed_in: int = 0
    list_anon: int = 0
    feedback: int = 0

    def __post_init__(self) -> None:
        self.active: set[str] = set()
        self.visitors: set[str] = set()


async def collect_stats(
    session: AsyncSession, now: datetime, days: int = 14, tz: ZoneInfo | None = None
) -> dict[str, Any]:
    tz = tz or quota_tz()
    today = _local_day(now, tz)
    first = today - timedelta(days=days - 1)
    day_list = [first + timedelta(days=i) for i in range(days)]
    buckets = {d: _Day() for d in day_list}
    start_utc = datetime.combine(first, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)

    users = (
        await session.execute(
            select(User.id, User.email_verified, User.created_at).where(
                User.created_at >= start_utc - timedelta(days=1)
            )
        )
    ).all()
    google_created = {
        user_id: _aware(identity_at)
        for user_id, identity_at in (
            await session.execute(
                select(OAuthIdentity.user_id, OAuthIdentity.created_at).where(
                    OAuthIdentity.provider == "google"
                )
            )
        ).all()
    }
    for user_id, verified, created_at in users:
        bucket = buckets.get(_local_day(created_at, tz))
        if bucket is None:
            continue
        bucket.new_accounts += 1
        bucket.verified += bool(verified)
        linked = google_created.get(user_id)
        if linked is not None and abs(linked - _aware(created_at)) <= GOOGLE_LINK_WINDOW:
            bucket.via_google += 1

    for created_at in (
        await session.execute(
            select(Feedback.created_at).where(Feedback.created_at >= start_utc - timedelta(days=1))
        )
    ).scalars():
        bucket = buckets.get(_local_day(created_at, tz))
        if bucket is not None:
            bucket.feedback += 1

    usage = (
        await session.execute(
            select(SearchUsage.day, SearchUsage.kind, SearchUsage.subject, SearchUsage.user_id).where(
                SearchUsage.day >= first, SearchUsage.day <= today
            )
        )
    ).all()
    for day, kind, subject, user_id in usage:
        bucket = buckets[day]
        signed_in = user_id is not None or subject.startswith("user:")
        if signed_in:
            bucket.active.add(user_id or subject)
        elif subject.startswith("ip:"):
            bucket.visitors.add(subject)
        else:
            continue
        field = ("list_" if kind == "decklist" else "card_") + ("signed_in" if signed_in else "anon")
        if kind in ("card", "decklist"):
            setattr(bucket, field, getattr(bucket, field) + 1)

    label_by_key = (
        await session.execute(
            select(SearchUsage.key, func.max(SearchUsage.label), func.count())
            .where(SearchUsage.kind == "card", SearchUsage.day >= first, SearchUsage.day <= today)
            .group_by(SearchUsage.key)
            .order_by(func.count().desc(), SearchUsage.key)
            .limit(TOP_CARDS)
        )
    ).all()

    accounts_total = (await session.execute(select(func.count()).select_from(User))).scalar_one()
    verified_total = (
        await session.execute(
            select(func.count()).select_from(User).where(User.email_verified.is_(True))
        )
    ).scalar_one()

    rows = []
    for d in day_list:
        b = buckets[d]
        rows.append(
            {
                "day": d.isoformat(),
                "new_accounts": b.new_accounts,
                "verified": b.verified,
                "via_google": b.via_google,
                "active_users": len(b.active),
                "card_signed_in": b.card_signed_in,
                "card_anon": b.card_anon,
                "list_signed_in": b.list_signed_in,
                "list_anon": b.list_anon,
                "anon_visitors": len(b.visitors),
                "feedback": b.feedback,
            }
        )
    totals: dict[str, Any] = {c: sum(r[c] for r in rows) for c in COLUMNS}
    totals["active_users"] = len(set().union(*(buckets[d].active for d in day_list)))
    totals["anon_visitors"] = len(set().union(*(buckets[d].visitors for d in day_list)))
    return {
        "timezone": str(tz),
        "days": days,
        "from": first.isoformat(),
        "to": today.isoformat(),
        "rows": rows,
        "totals": totals,
        "top_cards": [{"name": label, "count": count} for _key, label, count in label_by_key],
        "accounts_total": accounts_total,
        "accounts_verified_total": verified_total,
    }


def render_text(stats: dict[str, Any]) -> str:
    heads = {
        "new_accounts": "new",
        "verified": "verif",
        "via_google": "google",
        "active_users": "active",
        "card_signed_in": "card_in",
        "card_anon": "card_anon",
        "list_signed_in": "list_in",
        "list_anon": "list_anon",
        "anon_visitors": "anon_vis",
        "feedback": "feedback",
    }
    widths = {c: max(len(heads[c]), 4) for c in COLUMNS}

    def line(label: str, values: dict[str, Any]) -> str:
        cells = "  ".join(str(values[c]).rjust(widths[c]) for c in COLUMNS)
        return f"{label:<10}  {cells}"

    out = [
        f"Card Tutor beta stats {stats['from']} .. {stats['to']} ({stats['timezone']})",
        line("day", heads),
    ]
    out += [line(r["day"], r) for r in stats["rows"]]
    out.append(line("TOTAL", stats["totals"]))
    out.append("(TOTAL active and anon_vis are distinct over the period; anon rows are kept ~2 days only)")
    out.append("")
    out.append(f"Top {TOP_CARDS} searched cards:")
    out += [f"  {c['count']:>5}  {c['name']}" for c in stats["top_cards"]] or ["  (none)"]
    out.append("")
    out.append(
        f"Accounts total: {stats['accounts_total']}, verified: {stats['accounts_verified_total']}"
    )
    return "\n".join(out)


def _engine_for(settings: DatabaseSettings):
    """Read-only engine for a SQLite file; other databases as the app opens them."""
    url = make_url(settings.url)
    if url.get_backend_name() == "sqlite" and not is_in_memory_database(settings.url):
        readonly = URL.create(
            url.drivername,
            database=f"file:{url.database}",
            query={"mode": "ro", "uri": "true"},
        )
        return create_async_engine(readonly)
    return create_engine_from_settings(settings)


async def _run(days: int, as_json: bool) -> None:
    settings = DatabaseSettings.from_env()
    if DATABASE_URL_ENV not in os.environ:
        raise SystemExit(f"Set {DATABASE_URL_ENV} to the production database URL.")
    engine = _engine_for(settings)
    try:
        async with session_factory_from_engine(engine)() as session:
            stats = await collect_stats(session, datetime.now(timezone.utc), days)
    finally:
        await engine.dispose()
    print(json.dumps(stats, indent=2, ensure_ascii=False) if as_json else render_text(stats))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args()
    if args.days < 1:
        parser.error("--days must be at least 1")
    asyncio.run(_run(args.days, args.json))


if __name__ == "__main__":
    main()
