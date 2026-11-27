# Local web development

With the project's `.venv` and web dependencies installed, run from this directory:

```sh
python scripts/dev_web.py
```

In another terminal start the sibling frontend with:

```sh
cd ../czech-mtg-price-comparator-web
PORT=5173 npm run dev
```

Open http://127.0.0.1:5173. The launcher runs Alembic against the persistent `.local/web.sqlite3`, then binds the backend to `127.0.0.1:8080`. Its local-only defaults set `CZ_MTG_COOKIE_SECURE=false`, `CZ_MTG_PUBLIC_BASE_URL=http://127.0.0.1:5173`, and `CZ_MTG_FX_CACHE=.local/cache`; explicit environment values take precedence. When `CZ_MTG_DATABASE_URL` is already set, the launcher uses it but skips automatic migration to avoid migrating an unexpected database; migrate that database deliberately before starting. The `.local` directory contains local data and is ignored by Git. The `[web]` extra includes the SQLite driver used by the default database.

The launcher is for loopback development only. Production should configure its own HTTPS, secure cookies, database and migration workflow.

## Request limits

A process-local sliding window limits each ASGI client host separately: search, compare, lookup and autocomplete share 60 requests per minute; login, signup and email verification share 10; optimization allows 3. Configure positive integers with `CZ_MTG_RATE_SEARCH_PER_MINUTE`, `CZ_MTG_RATE_AUTH_PER_MINUTE`, `CZ_MTG_RATE_OPTIMIZE_PER_MINUTE`, and `CZ_MTG_RATE_MAX_KEYS` (default 10000). When capacity is full, new keys receive 429 until an existing key expires. Limits return a generic response and `Retry-After`.

The limiter does not read `X-Forwarded-For`. Behind a proxy, configure the ASGI server to accept forwarded client addresses only from trusted proxies; otherwise clients behind a proxy share its address. These limits are per process, reset on restart, and are neither distributed nor billing credits. Public multi-worker or multi-instance deployments need a shared, durable rate-limiting service and appropriate edge controls.
