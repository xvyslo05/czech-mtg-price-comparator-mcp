# Database: tables, migrations, engine and retention

Every table and column of the web service database, the ten Alembic migrations, how the engine is configured for SQLite, what the daily maintenance deletes, and the read-only statistics script. The MCP server does not use this database; only the HTTP surface does.

Source files: `src/cz_mtg_compare/db/models.py`, `db/engine.py`, `db/config.py`, `db/__init__.py`, `migrations/env.py`, `migrations/script.py.mako`, `migrations/versions/0001` to `0010`, `alembic.ini`, `src/cz_mtg_compare/web/maintenance.py`, `web/account.py`, `scripts/beta_stats.py`, `scripts/dev_web.py`.

Verified against commit b164c43 on 2026-12-11.

## 1. Entity relationships

```
users 1 ----< sessions                 (user_id, nullable: anonymous sessions have none; CASCADE)
users 1 ----< email_verification_tokens (user_id; CASCADE)
users 1 ----< password_reset_tokens     (user_id; CASCADE)
users 1 ----< oauth_identities          (user_id; CASCADE; one per provider)
users 1 ----< search_usage              (user_id, nullable: ip subjects have none; CASCADE)
users 1 ---- 0..1 subscriptions         (user_id unique; CASCADE)
users 1 ----< feedback                  (user_id, nullable; SET NULL)
users 1 ----< saved_lists               (user_id; CASCADE)
billing_events                          (no foreign key; webhook idempotency ledger)
```

All ids are `String(36)` UUID text (`_new_uuid`) except `sessions.id` (64-character SHA-256 hex), `billing_events.id` (Stripe event id, up to 255). The `ondelete` clauses are only enforced on a database with foreign keys on; the app runs SQLite without `PRAGMA foreign_keys`, so `web/account.py` `delete_user_account` deletes children explicitly (section 4).

Datetimes are `DateTime(timezone=True)`. SQLite drops the offset on a round trip and returns naive values; every comparison in the code therefore normalises (`Session.is_expired`, `_aware` in `web/billing.py` and `web/password_reset.py`, `created_at.replace(tzinfo=utc)` in routes). Stored values are UTC. Do the same in any new code that reads these columns.

## 2. Tables

`db/models.py`, declarative `Base`. Types shown as SQLAlchemy types; `NN` = not null.

### 2.1 `users`

| Column | Type | Notes |
|---|---|---|
| `id` | `String(36)` PK | UUID4 text |
| `email` | `String(320)` NN | unique, indexed (`ix_users_email`); stored lowercase by the routes |
| `email_verified` | `Boolean` NN | default false, `server_default text("0")` |
| `password_hash` | `String(255)` null | Argon2id PHC string; null for Google-only accounts |
| `created_at`, `updated_at` | `DateTime(tz)` NN | `updated_at` has `onupdate` |

### 2.2 `sessions`

| Column | Type | Notes |
|---|---|---|
| `id` | `String(64)` PK | SHA-256 hex of the cookie value (since migration 0009) |
| `user_id` | `String(36)` FK `users.id` CASCADE, null | indexed; null = anonymous (pre-login CSRF) session |
| `csrf_token` | `String(64)` NN | `token_urlsafe(32)`, stored in clear |
| `created_at`, `last_seen_at`, `expires_at` | `DateTime(tz)` NN | `last_seen_at` written at most once per 60 s |
| `oauth_state` | `String(64)` null | Google flow `state`; cleared on callback |

Methods: `Session.new(user_id, ttl)`, `is_expired(now)`. The model declares `ix_sessions_expires_at` (`Index("ix_sessions_expires_at", "expires_at")` in `__table_args__`), as migration 0002 created it.

### 2.3 `email_verification_tokens` and `password_reset_tokens`

Identical shape, two tables.

| Column | Type | Notes |
|---|---|---|
| `id` | `String(36)` PK | |
| `user_id` | `String(36)` FK CASCADE NN | indexed |
| `token_hash` | `String(64)` NN | SHA-256 hex of the token; unique |
| `created_at`, `expires_at` | `DateTime(tz)` NN | |
| `used_at` | `DateTime(tz)` null | set on use; single use |

Both have `is_expired(now)`.

### 2.4 `oauth_identities`

| Column | Type | Notes |
|---|---|---|
| `id` | `String(36)` PK | |
| `provider` | `String(32)` NN | `google` is the only value written |
| `provider_user_id` | `String(255)` NN | the provider's `sub` |
| `user_id` | `String(36)` FK CASCADE NN | indexed |
| `email` | `String(320)` NN | snapshot at link time; advisory (`users.email` is authoritative) |
| `created_at`, `updated_at` | `DateTime(tz)` NN | |

Constraints: `uq_oauth_identities_provider_subject` (`provider`, `provider_user_id`) and `uq_oauth_identities_provider_user` (`provider`, `user_id`): one identity per provider per user.

### 2.5 `search_usage`

| Column | Type | Notes |
|---|---|---|
| `id` | `String(36)` PK | |
| `subject` | `String(80)` NN | `user:<uuid>` or `ip:<32 hex>` (HMAC prefix; never the raw IP) |
| `user_id` | `String(36)` FK CASCADE, null | set only for `user:` subjects; indexed (`ix_search_usage_user_id`) |
| `day` | `Date` NN | quota day in `CZ_MTG_QUOTA_TZ` |
| `kind` | `String(16)` NN | `card` or `decklist` |
| `key` | `String(160)` NN | normalised front-face card name, or SHA-256 hex of a decklist |
| `label` | `String(200)` NN | human label for history |
| `created_at` | `DateTime(tz)` NN | |

`uq_search_usage_subject_day_kind_key` on (`subject`, `day`, `kind`, `key`) is the charge idempotency guard; index `ix_search_usage_subject_day` on (`subject`, `day`) serves the per-day count. Semantics: `quota-and-plans.md`.

### 2.6 `subscriptions`

| Column | Type | Notes |
|---|---|---|
| `id` | `String(36)` PK | |
| `user_id` | `String(36)` FK CASCADE NN | unique (one row per user) |
| `stripe_customer_id` | `String(64)` null | unique |
| `stripe_subscription_id` | `String(64)` null | unique |
| `plan` | `String(32)` null | plan id from `plans.py` |
| `status` | `String(32)` NN | default `'none'` (`server_default text("'none'")`), else the Stripe status |
| `current_period_end` | `DateTime(tz)` null | |
| `cancel_at_period_end` | `Boolean` NN | default false, `server_default text("0")` |
| `created_at`, `updated_at` | `DateTime(tz)` NN | |

A row can exist with status `none` (a customer id stored at checkout start before any subscription).

### 2.7 `billing_events`

`id` `String(255)` PK (Stripe event id), `type` `String(80)` NN, `received_at` `DateTime(tz)` NN. Written in the same transaction as the state change; a duplicate id means "already processed". Never purged.

### 2.8 `feedback`

| Column | Type | Notes |
|---|---|---|
| `id` | `String(36)` PK | |
| `user_id` | `String(36)` FK `SET NULL`, null | indexed; nulled on account deletion |
| `email` | `String(254)` null | the address typed in the form, nulled on account deletion |
| `category` | `String(16)` NN | `bug`, `idea`, `shop`, `other` |
| `message` | `Text` NN | |
| `page` | `String(300)` null | |
| `github_issue_url` | `String(300)` null | |
| `created_at` | `DateTime(tz)` NN | |

No IP address or user agent is stored.

### 2.9a `saved_lists`

| Column | Type | Notes |
|---|---|---|
| `id` | `String(36)` PK | UUID4 text (public id) |
| `user_id` | `String(36)` FK `users.id` CASCADE NN | indexed (`ix_saved_lists_user_id`) |
| `name` | `String(80)` NN | stripped, 1 to 80 characters (validated in `web/saved_lists.py`) |
| `text` | `Text` NN | the bulk-search list exactly as sent (at most `MAX_DECKLIST_LENGTH`) |
| `cards`, `pieces` | `Integer` NN | distinct cards and total quantity of `text`, computed by the decklist parser when the text is written (never on read) |
| `created_at`, `updated_at` | `DateTime(tz)` NN | `updated_at` is set by the route on every change (no `onupdate`) |

At most 20 rows per user (route check). Retention: kept until the user deletes the list or the account (`delete_user_account`); maintenance never purges it. Routes: `http-api.md`.

### 2.9 What the account export contains

`GET /v1/auth/account/export` (`web/account_export.py`, see `http-api.md`) returns one JSON object with these top-level keys, all read from the tables above for the signed-in user only: `exported_at`; `account` (`user_id`, `email`, `email_verified`, `created_at`, `updated_at` of `users`); `login_methods` (`password_set` boolean, never the hash; `oauth` list of `provider`, `provider_user_id` (the user's own identifier at the provider, personal data, not a secret), provider-side `email`, `linked_at` from `oauth_identities`); `email_tokens` (`kind` `verify` or `reset`, `created_at`, `expires_at`, `used_at`; never the hashes); `sessions` (`created_at`, `last_seen_at`, `expires_at` only); `search_history` (the user's `search_usage` rows: `day`, `kind`, `text` = `label`, `searched_at`); `subscription` (`plan`, `status`, `current_period_end`, `cancel_at_period_end`, `created_at`, `updated_at`, `stripe_customer_id`, `stripe_subscription_id`; `null` without a row); `saved_lists` (`name`, `text`, `created_at`, `updated_at`, oldest first); `feedback` (`created_at`, `category`, `message`, `page`, `email` as submitted, `published_url` = `github_issue_url`, `linked_by`: `account` for rows with the user's `user_id`, `email` for anonymous rows whose e-mail equals the account address case-insensitively; those are exported only when `users.email_verified` is true, otherwise registering a stranger's address would expose their feedback). `billing_events` is not exported: the table holds only processed Stripe event ids and types and has no user column. Never exported: `password_hash`, session ids and `csrf_token`, `oauth_state`, token hashes, the `subject` and `key` of usage rows, anonymous (IP-hash) usage rows, other users' data. The output dict is built field by field (`User` and `Subscription` are loaded as rows, the other tables select explicit columns), so a new sensitive column does not leak by default; a new user-referencing table or column needs a decision there (and in `account.delete_user_account`).

## 3. Migrations

`migrations/versions/`, revision ids are the four-digit strings `0001` to `0010` chained by `down_revision`. All use plain `op.create_table` / `op.add_column` (no batch mode). `tests/test_db.py` runs `alembic upgrade head` and `downgrade base` on a temporary SQLite file.

| Rev | File | What it does | Downgrade |
|---|---|---|---|
| 0001 | `create_users` | `users` with `uq_users_email`, `ix_users_email`; `email_verified` with `server_default=text("0")` | drops index and table |
| 0002 | `create_sessions` | `sessions` with FK CASCADE, `ix_sessions_user_id`, `ix_sessions_expires_at` | drops both and the table |
| 0003 | `add_password_hash` | `users.password_hash` nullable | `drop_column` |
| 0004 | `create_email_verification_tokens` | table, `uq_email_verification_token_hash`, indexes on `user_id` and `token_hash` | drops indexes and table |
| 0005 | `create_oauth_identities` | `oauth_identities` with its two unique constraints and `ix_oauth_identities_user_id`; adds `sessions.oauth_state` | drops column, index, table |
| 0006 | `create_password_reset_tokens` | same shape as 0004 for reset tokens (`uq_password_reset_token_hash`) | drops indexes and table |
| 0007 | `create_billing_and_usage` | `search_usage` (unique constraint, `ix_search_usage_user_id`, `ix_search_usage_subject_day`), `subscriptions` (three unique constraints; `status` default `'none'`, `cancel_at_period_end` default `text("0")`), `billing_events` | drops all three |
| 0008 | `create_feedback` | `feedback` with FK `SET NULL` and `ix_feedback_user_id` | drops index and table |
| 0009 | `hash_session_ids` | data migration: rewrites each `sessions.id` that is not already 64 lowercase hex characters to its SHA-256 digest (idempotent: digests are skipped, so a re-run changes nothing) | intentionally a no-op: a digest cannot be turned back into a cookie value; older code would treat those sessions as unknown (users sign in again) |
| 0010 | `create_saved_lists` | `saved_lists` (incl. `cards`, `pieces`) with FK CASCADE and `ix_saved_lists_user_id` | drops index and table |

Release note recorded in 0009: the same release switched Secure cookies to `__Host-` names, so users sign in once more.

`migrations/env.py`: async (`async_engine_from_config`, `NullPool`), the URL comes from `DatabaseSettings.from_env().url` every run (so secrets are not in `alembic.ini`, whose `sqlalchemy.url` is empty), `target_metadata = Base.metadata`. It exits (`SystemExit`, message names `CZ_MTG_DATABASE_URL`) when the variable is unset or the URL is an in-memory SQLite database (`make_url(url).database` in `None`, `""`, `:memory:`), because migrating a database that vanishes with the process would report success and leave the real one untouched (`tests/test_db.py` `test_alembic_refuses_unset_or_in_memory_database_url`). Offline mode (`--sql`) is supported with `literal_binds`. `migrations/script.py.mako` is the template (typed `revision`, `down_revision`, `branch_labels`, `depends_on`, `from __future__ import annotations`). `alembic.ini` sets no `file_template`.

### 3.1 Writing a new migration

1. Change `db/models.py` first (keep types portable: `String`, `Boolean`, `DateTime(timezone=True)`, no PostgreSQL-only types).
2. Create the file by hand following the existing convention: `migrations/versions/00NN_short_slug.py`, `revision = "00NN"`, `down_revision = "<previous>"`, docstring with Revision ID, Revises and Create Date. `alembic revision -m "..."` works (`PYTHONPATH=src` or an installed package, plus `CZ_MTG_DATABASE_URL`) but with the stock settings generates a random hex id and file name; rename or set the ids to the numeric convention yourself. `--autogenerate` needs a database at the previous head, and `compare_type` is not enabled in `env.py`, so it will not notice column type changes.
3. Write a real `downgrade()` (the downgrade test requires `downgrade base` to work); document it as irreversible only like 0009 does.
4. Name constraints and indexes explicitly (`uq_<table>_<what>`, `ix_<table>_<column>`) as the existing migrations do.
5. SQLite: `ALTER TABLE ADD COLUMN` works (0003, 0005). Anything that alters or drops constraints or changes a column type needs `op.batch_alter_table(...)` (table copy) on SQLite; no existing migration does this and `env.py` does not set `render_as_batch`. Dropping a column needs SQLite 3.35 or newer (0003 and 0005 downgrades rely on it).
6. Boolean defaults: existing migrations use `server_default=sa.text("0")` (0001, 0007), which is fine for SQLite. The project's open-questions list (#25) records the concern that PostgreSQL rejects an integer default on a boolean column; use `sa.false()` (or `sa.text("false")`, valid on SQLite 3.23+) in new migrations. Not verified: no migration was ever run on PostgreSQL.
7. Data migrations: make them idempotent (0009 pattern) and use lightweight `sa.table(...)` constructs, not the ORM models, so the migration keeps working after the models change.
8. Keep the models and the migrations identical: declare every index and named unique constraint in `db/models.py` (`__table_args__` or `index=True`), with the same names as the migration. `tests/test_db.py` `test_alembic_schema_has_no_drift_from_orm_models` runs `alembic upgrade head` and compares the result with `Base.metadata` through `alembic.autogenerate.compare_metadata` (columns, indexes, unique constraints; the diff must be empty); `test_alembic_migration_matches_orm_metadata` lists the expected column sets per table, so add the new table or columns there too. If account data is added, also update `web/account.py` and `web/maintenance.py`.
9. Apply: `alembic upgrade head` before starting the app (see 4.3). Most web tests build the schema with `Base.metadata.create_all`, but some run the real migrations in a subprocess: `tests/test_db.py` (upgrade head, downgrade base, drift, the in-memory refusal) and `tests/test_web_abuse_limits.py` (`test_migration_hashes_existing_session_ids`, upgrade to 0008 then head).

## 4. Engine, URL and operations

### 4.1 `db/config.py`

`DatabaseSettings(url, echo)`; `from_env()` reads `CZ_MTG_DATABASE_URL` (default `sqlite+aiosqlite:///:memory:`, `_DEFAULT_URL`) and `CZ_MTG_DATABASE_ECHO` (`1`, `true`, `yes`). The default is deliberately in-memory so tests and a bare local start work; it is not a production default. Production refuses it: `startup_guard.check_production_config` raises when `is_in_memory_database(url)` (empty path, `:memory:` or `mode=memory`) or the URL is unset, and refuses `CZ_MTG_DATABASE_ECHO` because it logs session ids. A bare `create_app()` with the in-memory URL has no tables (the lifespan does not create them), which is why many web tests build a file database with `create_all`.

### 4.2 `db/engine.py`

- `create_engine_from_settings(settings)` returns `create_async_engine(url, echo, future=True)`. For SQLite it registers a `connect` listener that runs `PRAGMA journal_mode=WAL` (file databases only, not in-memory), `PRAGMA busy_timeout=5000` and `PRAGMA synchronous=NORMAL` on every new connection (`tests/test_web_beta_hardening.py` `test_file_sqlite_runs_in_wal_with_busy_timeout`). Foreign keys are not switched on (no `PRAGMA foreign_keys`; SQLite default: off), which is why deletes are explicit.
- `session_factory_from_engine(engine)` is `async_sessionmaker(..., expire_on_commit=False, class_=AsyncSession)`. `expire_on_commit=False` is relied upon: routes read attributes after `commit()` and the middleware expunges rows.
- `get_session(factory)` (commit on success, rollback on error) is a helper no route uses (its docstring says so; tested as the commit/rollback reference, `tests/test_db.py` `test_get_session_commits_on_success`, `test_get_session_rolls_back_on_error`); routes open `async with request.app.state.session_factory() as db` and commit themselves.
- `db/__init__.py` imports lazily (`__getattr__`), so the MCP-only install, which lacks sqlalchemy, never imports the DB stack.
- The engine and `app.state.session_factory` are created in the app lifespan (`web/app.py` `_lifespan`), which also runs one maintenance pass and starts `maintenance_loop`; shutdown cancels the loop and disposes the engine. Code running outside the lifespan has no session factory.

### 4.3 Supported databases

SQLite through `aiosqlite` is the production decision (one VPS, a file such as `sqlite+aiosqlite:////var/lib/<app>/app.db`, WAL). PostgreSQL (`asyncpg` is in the `web` extra) is supported in code but has never been verified: not by tests, not by a live run (the docstrings of `db/models.py` and `migrations/env.py` say the same). What would verify it: run `alembic upgrade head` and the web test suite against a PostgreSQL URL.

SQLite operations notes (from `docs/production.md`): run `alembic upgrade head` before every start, start production on a fresh database, back up with `sqlite3 app.db ".backup ..."` or copy the `-wal` file with the main file. Local development: `scripts/dev_web.py` migrates `.local/web.sqlite3` itself unless `CZ_MTG_DATABASE_URL` is already set (then it skips migration). It looks for the virtualenv at `<repo>/.venv`, so it does not run from a git worktree that has no `.venv` of its own.

## 5. Model versus migration agreement

Tests mostly build schemas with `Base.metadata.create_all`; production uses the migrations. The models declare the migrations' indexes and named unique constraints (`ix_sessions_expires_at`; `uq_email_verification_token_hash` / `uq_password_reset_token_hash` plus a separate non-unique index on `token_hash`; `uq_subscriptions_user_id`, `uq_subscriptions_customer_id`, `uq_subscriptions_subscription_id`; the `search_usage` constraint and index), so the two agree. `tests/test_db.py` `test_alembic_schema_has_no_drift_from_orm_models` enforces it: after `alembic upgrade head` on a temporary SQLite file, `compare_metadata(MigrationContext, Base.metadata)` must return an empty list. `compare_type` is not enabled in `env.py`, so a changed column type alone is not detected.

## 6. Retention and maintenance

`web/maintenance.py`. `run_maintenance(factory, quota)` runs once in the app lifespan at startup and then `maintenance_loop` repeats it every `MAINTENANCE_INTERVAL_S` = 86400 s (sleeps first, so the first loop pass is a day after startup). A failing pass is logged (`maintenance skipped: <ExceptionType>` for a database error inside the pass, `maintenance failed: ...` in the loop) and never stops the loop.

| Data | Deleted when | Constant |
|---|---|---|
| `search_usage` | `day` older than 90 days before today (quota time zone) | `SEARCH_HISTORY_RETENTION_DAYS` |
| `search_usage` with `subject LIKE 'ip:%'` | `day` before yesterday; only when the quota is enabled; separate statement run after the main pass even if it failed | `QuotaService.cleanup_anonymous` |
| `sessions` | `expires_at` in the past (an expired row presented by a request is also deleted and the delete committed in `sessions.load_session`) | |
| `email_verification_tokens`, `password_reset_tokens` | older than 7 days (`created_at`) and either used or expired | `TOKEN_RETENTION_DAYS` |
| `users` (with everything account deletion removes) | `email_verified` false, created more than 7 days ago, and no `oauth_identities` row | `UNVERIFIED_ACCOUNT_RETENTION_DAYS` |
| `feedback`, `billing_events`, `subscriptions` of living users | never | |
| `saved_lists` | only when the user deletes the list or the account | |

The pass is one transaction (`commit` at the end), so a failure rolls back all of it. Account deletion for stale accounts goes through `delete_user_account`: it removes sessions, tokens, OAuth identities, usage rows, saved lists, subscription row and the user, and nulls `user_id` and `email` in `feedback`. It does not cancel a Stripe subscription, which is fine because an unverified account cannot start checkout (`/v1/billing/checkout` answers `403 email_unverified`).

## 7. `scripts/beta_stats.py`

Prints beta numbers (per day: new accounts, verified, via Google, active users, card and list searches signed in and anonymous, anonymous visitors, feedback; totals; top 15 cards; account totals) for the last `--days` (default 14) in the quota time zone (`CZ_MTG_QUOTA_TZ`), as text or `--json`.

- Requires `CZ_MTG_DATABASE_URL` in the environment (exits otherwise). Run from the repository root with `PYTHONPATH=src`, as the OS user that runs the service.
- Reads `users`, `oauth_identities`, `feedback`, `search_usage` with `SELECT` only; `collect_stats` never writes (`tests/test_beta_stats.py` `test_read_only`).
- For a SQLite file it builds its own engine (`_engine_for`) with the URI form `file:<path>?mode=ro&uri=true`, so the file is opened read-only, none of the application connect pragmas (WAL) run, and no `-wal` or `-shm` file is created by the script (`test_cli_leaves_a_sqlite_file_untouched` compares the file hash and the directory listing). Other databases use the application's engine factory; read-only is then only by the script issuing no writes.
- Output has counts and card names only: no e-mail, user id or IP hash (`test_output_has_no_personal_data`).
- Caveats from the schema: anonymous usage rows are pruned after about two days, deleted accounts disappear from every number, and "via Google" means a Google identity created within a minute of the account (`GOOGLE_LINK_WINDOW`).
- It does not read feedback text or any other message content.

## Gotchas

- `create_all` (most tests) and the migrations (production) are two sources of truth; a model change without a migration passes most tests but is caught by `test_alembic_schema_has_no_drift_from_orm_models` (columns, indexes, unique constraints, all tables); only a column type change escapes it (`compare_type` is off).
- Foreign keys are off on SQLite: orphan rows are possible if code deletes a user without `delete_user_account`. A new table with `user_id` must be added to `delete_user_account` and its retention considered in `run_maintenance`.
- `alembic upgrade head` with `CZ_MTG_DATABASE_URL` unset or in-memory is refused by `migrations/env.py` (exit with a message naming the variable). Deploy scripts must therefore load the env file first.
- SQLite file permissions: the migration user and the service user must be able to write the database directory (WAL creates `-wal` and `-shm` files next to the file).
- Naive datetimes come back from SQLite; comparing them with aware ones raises `TypeError`.
- The unique constraints are load-bearing: `search_usage` for charge idempotency, `subscriptions.user_id` (one row per user), `billing_events.id` (duplicate webhook delivery), `oauth_identities` pairs. Code catches `IntegrityError` on these deliberately (`QuotaService.charge`, `billing.store_customer`, `billing.sync_subscription`, the webhook handler).
- `Session.id` default in the model generates a raw token; only `create_session` stores the digest.

## Changing this safely

- Add a column: model, a new migration (3.1), `tests/test_db.py` column expectations (the drift test checks indexes and constraints automatically), every raw-SQL or `sa.insert` test helper that must now supply it (`tests/_web_env.py` `set_subscription`, `tests/test_web_auth_sessions.py` `_insert_user_and_session` use explicit column lists).
- Add a user-owned table: model with `ForeignKey("users.id", ondelete="CASCADE")`, migration, `delete_user_account` entry, retention rule, `tests/test_web_account_security.py` deletion test.
- Change retention: constants at the top of `web/maintenance.py`; update `docs/production.md`, `docs/billing.md`, README ("Retention") and this file; tests in `tests/test_web_beta_hardening.py` (`test_maintenance_purges_old_rows_only`) and `tests/test_web_abuse_limits.py` (`test_maintenance_purges_stale_unverified_accounts`).
- Switch to PostgreSQL: set the URL, review the Boolean defaults (3.1 item 6), the unenforced-FK assumptions (the explicit deletes still work), naive versus aware datetimes (PostgreSQL returns aware values) and run the whole suite plus the migrations against it. Nothing here has been done.
- Change SQLite pragmas: `db/engine.py` listener; test in `tests/test_web_beta_hardening.py`.

## Discrepancies found while writing this document

- `db/models.py` `User.password_hash` comment and migration 0003 refer to OAuth accounts as "PR5/6" (historic wording).
- PostgreSQL is supported but unverified (see 4.3); the migrations use `server_default=text("0")` for booleans, which PostgreSQL may reject (section 3.1 item 6).
