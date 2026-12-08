# Production checklist

For the operator of a single-VPS deployment: one `uvicorn` process on
`127.0.0.1` behind a reverse proxy, SQLite file database, payments off.

## Required environment

- `CZ_MTG_PUBLIC_BASE_URL`: the public origin, e.g. `https://cardtutor.example`
  (http(s) with a host; `cardtutor.cz` without a scheme is rejected). A
  non-loopback host switches on the startup guard below. The app (and so the
  `cz-mtg-compare-web` script and `uvicorn cz_mtg_compare.web.app:app`) refuses
  to start when it is unset or blank.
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
while the quota is enabled, or `CZ_MTG_COOKIE_SECURE` is false. It also refuses
any non-empty `CZ_MTG_<SHOP>_USER` / `_PASS` / `_PASSWORD` or Cardmarket credential (`MKM_APP_TOKEN`, `MKM_APP_SECRET`, `MKM_ACCESS_TOKEN`, `MKM_ACCESS_TOKEN_SECRET`),
`CZ_MTG_QUOTA_ENABLED=false`, an `http://` `CZ_MTG_PUBLIC_BASE_URL`,
`CZ_MTG_TRUSTED_PROXIES` trusting every peer (`*`, `0.0.0.0/0`, `::/0`), `CZ_MTG_COOKIE_SAMESITE=none` and
`CZ_MTG_DATABASE_ECHO=true` (it logs session ids). It never fires for loopback
base URLs. In production the app also serves no `/docs`, `/redoc` or
`/openapi.json`, and uvicorn sends no `Server` header.

Request bodies above `CZ_MTG_MAX_BODY_BYTES` (default 524288) get `413`; the
proxy below caps them first. `422` responses carry only `loc`, `msg` and `type`,
never the submitted values.

## Must stay unset in production

- `CZ_MTG_BILLING_DEV_FAKE` (gives paid plans away; refused for non-loopback
  anyway).
- `CZ_MTG_QUOTA_ENABLED=false` (removes quota, shop and bulk limits).
- Every `CZ_MTG_<SHOP>_USER` / `CZ_MTG_<SHOP>_PASS` and every Cardmarket credential (`MKM_APP_TOKEN`, `MKM_APP_SECRET`, `MKM_ACCESS_TOKEN`, `MKM_ACCESS_TOKEN_SECRET`):
  public searches would run under the operator's shop accounts.
- Stripe variables, while payments are off.

## Installing

Install the pinned dependencies first, then the project without resolving
dependencies again:

```bash
pip install -r requirements.lock
pip install --no-deps .[web]
```

`requirements.lock` is a `pip freeze` of the development venv; regenerate it
(see its header) whenever `pyproject.toml` dependencies change.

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

### Caddyfile

A complete Caddy v2 site for a single VPS. It serves the static web files,
proxies **only** `/v1/*` to the backend (so nothing else, such as `/docs`, is
reachable even if enabled), caps request bodies, and sets the security
headers. Copy the web files without the prototype and style sources:

```bash
rsync -a --exclude 'src/proto/' --exclude 'src/styles/' ./ /var/www/cardtutor/
```

```caddyfile
(security_headers) {
	header {
		Strict-Transport-Security "max-age=31536000; includeSubDomains"
		Content-Security-Policy "default-src 'self'; img-src 'self' https://cards.scryfall.io data:; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'"
		X-Frame-Options DENY
		X-Content-Type-Options nosniff
		Referrer-Policy strict-origin-when-cross-origin
		Permissions-Policy "geolocation=(), camera=(), microphone=(), payment=()"
		-Server
	}
}

cardtutor.example {
	root * /var/www/cardtutor

	import security_headers

	# The e-mail links carry a one-time token in the query string: never log it,
	# nor let it reach the log through the Referer of the page's asset requests.
	log {
		output file /var/log/caddy/cardtutor.access.log
		format filter {
			wrap json
			fields {
				request>uri query {
					delete token
				}
				request>headers>Referer delete
			}
		}
	}

	# Optimization progress is NDJSON: no compression, no buffering.
	handle /v1/decklists/optimize/stream {
		request_body {
			max_size 512KB
		}
		reverse_proxy 127.0.0.1:8080 {
			flush_interval -1
		}
	}

	# The only path forwarded to the backend. Dial 127.0.0.1, not localhost.
	handle /v1/* {
		encode zstd gzip
		request_body {
			max_size 512KB
		}
		reverse_proxy 127.0.0.1:8080
	}

	handle {
		# Internal rewrites (not redirects); the query string is kept.
		rewrite /verify /auth.html
		rewrite /reset /auth.html

		@assets path *.html *.js *.css
		header @assets Cache-Control no-cache

		encode zstd gzip
		file_server
	}

	# Unknown paths: 404.html with status 404.
	handle_errors {
		@notfound expression `{http.error.status_code} == 404`
		rewrite @notfound /404.html
		import security_headers
		file_server
	}
}
```

Caddy replaces any client-sent `X-Forwarded-For` for untrusted peers, which is
what the rate limiter relies on. Keep `CZ_MTG_TRUSTED_PROXIES=127.0.0.1` (the
default) with this setup, and run uvicorn bound to `127.0.0.1` only.
