"""Alembic migration environment.

Async-aware. Reads ``CZ_MTG_DATABASE_URL`` so the same alembic config
works for tests and production (sqlite+aiosqlite on one VPS); a Postgres DSN
(postgres+asyncpg) is supported but not verified.
"""

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import make_url
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from cz_mtg_compare.db.config import DATABASE_URL_ENV, DatabaseSettings
from cz_mtg_compare.db.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Pull the URL from the env each invocation so secrets never live in
# alembic.ini. Refuse to run without one: ``DatabaseSettings`` falls back to
# in-memory SQLite, and migrating a database that vanishes with the process
# would "succeed" and leave the real database untouched.
_url = DatabaseSettings.from_env().url
if not os.environ.get(DATABASE_URL_ENV) or make_url(_url).database in (None, "", ":memory:"):
    raise SystemExit(
        f"{DATABASE_URL_ENV} is unset or points to an in-memory database; "
        "set it to the database to migrate, e.g. "
        "sqlite+aiosqlite:////path/to/app.sqlite"
    )
config.set_main_option("sqlalchemy.url", _url)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Generate SQL without a live DB. Useful for review of pending migrations."""
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
