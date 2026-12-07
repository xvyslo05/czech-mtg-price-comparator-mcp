# Production checklist

For the operator of a single-VPS deployment: one `uvicorn` process on
`127.0.0.1` behind a reverse proxy, SQLite file database, payments off.

## Required environment

- `CZ_MTG_PUBLIC_BASE_URL`: the public origin, e.g. `https://cardtutor.example`
  (http(s) with a host; `cardtutor.cz` without a scheme is rejected). A
  non-loopback host switches on the startup guard below. The
  `cz-mtg-compare-web` script refuses to start when it is unset.
- `CZ_MTG_DATABASE_URL`: a file database, e.g.
  `sqlite+aiosqlite:////var/lib/cardtutor/app.db` (absolute path, writable
  directory). Postgres stays supported but is unverified.
- `CZ_MTG_SMTP_HOST` and `CZ_MTG_SMTP_FROM` (plus `CZ_MTG_SMTP_USER`,
  `CZ_MTG_SMTP_PASSWORD`, `CZ_MTG_SMTP_PORT`, `CZ_MTG_SMTP_SECURITY` as your
  provider needs). Without them verification and reset mails would only be
  logged.
- `CZ_MTG_QUOTA_HASH_SECRET`: long random string, kept stable across restarts.
- `CZ_MTG_COOKIE_SECURE`: leave unset (default `true`) or `true`.
- `CZ_MTG_TRUSTED_PROXIES`: must match the address the proxy connects from
  (see Reverse proxy).
- `CZ_MTG_SCRYFALL_CACHE` and `CZ_MTG_FX_CACHE`: writable directories.
- Optional: `CZ_MTG_CONTACT` (URL or e-mail in the `User-Agent` sent to shops;
  default is the project homepage), `CZ_MTG_BETA_FREE_PREMIUM=true` for the open
  beta, Google OAuth variables.

## Startup guard

When `CZ_MTG_PUBLIC_BASE_URL` is a non-loopback host the app raises
`RuntimeError` at startup, naming every missing item, if the database URL is
unset or in-memory, SMTP is not configured, `CZ_MTG_QUOTA_HASH_SECRET` is unset
while the quota is enabled, or `CZ_MTG_COOKIE_SECURE` is false. It never fires
for loopback or unset base URLs.

## Must stay unset in production

- `CZ_MTG_BILLING_DEV_FAKE` (gives paid plans away; refused for non-loopback
  anyway).
- `CZ_MTG_QUOTA_ENABLED=false` (removes quota, shop and bulk limits).
- Every `CZ_MTG_<SHOP>_USER` / `CZ_MTG_<SHOP>_PASS` and every `MKM_*` variable:
  public searches would run under the operator's shop accounts.
- Stripe variables, while payments are off.

## Running

- Never run `scripts/dev_web.py` in production.
- Start the console script with `--host 127.0.0.1`:
  `cz-mtg-compare-web --host 127.0.0.1 --port 8080`.
- Run `alembic upgrade head` before every start. Start production on a fresh
  database (not a copy of a development one).
- Back up the SQLite file (it runs in WAL mode: use `sqlite3 app.db ".backup ..."`
  or copy the `-wal` file together with it).
- A maintenance pass runs at startup and every 24 hours: search history older
  than 90 days, anonymous quota rows, expired sessions and used or expired
  tokens older than 7 days are deleted.

## Product statistics

`scripts/beta_stats.py` prints beta numbers (new and verified accounts, active
users, card and list searches, top cards, feedback) straight from the database.
Run it as the OS user that runs the service, from the repository root:

```bash
CZ_MTG_DATABASE_URL=sqlite+aiosqlite:////var/lib/cardtutor/app.db \
    PYTHONPATH=src python scripts/beta_stats.py [--days 14] [--json]
```

It opens a SQLite file read-only (no pragmas, no writes, no `-wal` / `-shm`
files created by the script) and prints counts and card names only. Anonymous
usage rows are pruned after about 2 days, so the anonymous columns only cover
those.

## Reverse proxy

- Serve the web files and `/v1` from the same origin. There is no CORS.
- The proxy must dial `127.0.0.1`, not `localhost` (which can resolve to `::1`),
  and `CZ_MTG_TRUSTED_PROXIES` must match that peer address. Otherwise every
  visitor shares one anonymous quota and one rate-limit bucket.
- Rewrite the `/verify` and `/reset` paths used in e-mail links to `/auth.html`
  (keeping the query string).
- Disable response buffering and compression for
  `/v1/decklists/optimize/stream` (NDJSON progress events).
