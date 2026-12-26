# Configuration reference (environment variables and the startup guard)

This document lists every environment variable the code under `src/` and `scripts/` reads, grouped by area, with the exact default, how an invalid value is handled, where it is read, and what production requires. It also describes the production startup guard in full. The user-facing table is in `README.md` ("Configuration reference"); this one is derived from the code and adds validation behaviour and the read location.

Source files:
- `src/cz_mtg_compare/web/startup_guard.py` (`is_production`, `check_production_config`)
- `src/cz_mtg_compare/web/app.py` (`create_app`: wiring, base-URL check)
- `src/cz_mtg_compare/web/main.py`, `web/auth_config.py`, `web/oauth_config.py`, `web/rate_limit.py`, `web/hardening.py`, `web/quota.py`, `web/billing.py`, `web/feedback.py`, `web/mailer.py`, `web/email_verification.py`, `web/password_reset.py`
- `src/cz_mtg_compare/db/config.py`
- `src/cz_mtg_compare/http_client.py`, `fx.py`, `scryfall.py`, `aggregator.py`, `optimizer.py`, `credentials.py`, `adapters/__init__.py`, `adapters/cardmarket.py`
- `scripts/dev_web.py`, `scripts/beta_stats.py`, `scripts/stripe_setup.py`, `migrations/env.py`

Verified against commit a039938 and later changes on this branch, on 2026-12-23.

## How values are read

- There is no settings framework, no `.env` loader and no config file: everything is `os.environ`. The MCP server reads its env from the MCP client's `env` block (see [mcp-server.md](mcp-server.md)); the web server from the process environment.
- Most variables are read **once at process start** (settings dataclasses built in `create_app` or at module import: `http_client.HOST_MIN_INTERVAL_S`, `http_client.USER_AGENT`, `web.app.app`). Exceptions read on every use: `optimizer._max_unique_cards`, `optimizer._consolidate_tolerance_pct`, `fx.rate_from_env`, `credentials.credentials_for/has_credentials`, `email_verification.token_ttl/public_base_url`, `password_reset.reset_ttl`, `fx._cache_dir`, `billing.provider_from_env` (at `create_app`). `scryfall._default_cache_dir` is read when a `ScryfallClient` is constructed (once for `default_service` at import, and once more when `adapters/magicstore.py` creates its own client), not per request.
- Three families of validation exist, and the difference matters when you add a variable:
  - **Strict**: invalid value raises `ValueError` (the process fails at startup, or on the first use for the lazy readers).
  - **Lenient**: invalid value silently falls back to the default (`auth_config` session TTL, `email_verification.token_ttl`, `password_reset.reset_ttl`, `fx.rate_from_env`).
  - **Warn**: an invalid or non-positive value is logged and the default used; unset or empty silently gives the default (`optimizer._max_unique_cards`, `_consolidate_tolerance_pct`).
- Limits, timeouts and caps that the code review added or changed (`models.MAX_NAME_LENGTH` = 120, the Scryfall alias and failure-memory TTLs, the FX retry after a failure, the Rishada login retry, the Black Lotus detail cap, the Argon2 parameters, ...) are plain constants, NOT environment variables; they are listed under "Caches, retention and constants that are not configurable".
- Boolean parsing is **not uniform**; each reader has its own accepted spellings (see the table in [Boolean spellings](#boolean-spellings)).
- `tests/conftest.py` sets `CZ_MTG_PUBLIC_BASE_URL=http://localhost:8080` and `CZ_MTG_QUOTA_ENABLED=false`, deletes the Stripe/dev-fake/hash-secret variables and points `CZ_MTG_FX_CACHE` to a tmp dir for every test; tests that need production behaviour override per test with `monkeypatch`.

## Core and search (MCP and web)

| Variable | Type | Default (symbol) | Effect | Read in | Production |
|----------|------|------------------|--------|---------|------------|
| `CZ_MTG_DISABLED_SHOPS` | comma list of shop ids, case-insensitive | empty (`DISABLED_SHOPS_ENV`) | Adapters whose `shop_id` is listed are not instantiated. Unknown ids are ignored. Independent of this variable, eight ids have no adapter in the default list (`magicmadhouse`, `jkentertainment`, `bazaarofmagic`, `spellenwinkel`, `playin`, `magicstore`, `axionnow`, `threeforone`); a request that names a shop without an adapter is accepted and ignored. | `adapters/__init__.py` `_disabled_from_env`, `build_default_adapters` | optional |
| `CZ_MTG_OPTIMIZE_CONCURRENCY` | int >= 1 | `6` (`MAX_CONCURRENT_CARDS`) | Cards the decklist optimizer searches at once. Strict: invalid -> `ValueError`, raised when a `DecklistOptimizer` is constructed (`default_service` does that at import of `service.py`). | `optimizer.py` `_max_concurrent_cards` (called in `DecklistOptimizer.__init__`) | optional |
| `CZ_MTG_MAX_UNIQUE_CARDS` | int >= 1 | `100` (`DEFAULT_MAX_UNIQUE_CARDS`) | Distinct-card cap of one bulk search (`ValueError "decklist has N unique cards, exceeds the M-card search limit."`). Warn: empty/invalid/non-positive -> default. | `optimizer.py` `_max_unique_cards` (also used by `unique_decklist_entries`) | optional |
| `CZ_MTG_CONSOLIDATE_TOLERANCE_PCT` | int >= 1 | `10` (`DEFAULT_CONSOLIDATE_TOLERANCE_PCT`) | Extra percent the `fewest_shops` strategy may pay over the cheapest split. Warn: invalid/non-positive -> default. | `optimizer.py` `_consolidate_tolerance_pct` | optional |
| `CZ_MTG_SHOP_FAILURE_THRESHOLD` | int >= 1 | `3` (`DEFAULT_FAILURE_THRESHOLD`) | Consecutive shop-fault searches that open a shop's circuit breaker. Strict. | `aggregator.py` `_failure_threshold` (called in `Aggregator.__init__`) | optional |
| `CZ_MTG_SHOP_COOLDOWN_S` | float > 0, finite | `900.0` (`DEFAULT_COOLDOWN_S`) | Seconds an open shop is skipped before one trial request. Strict. | `aggregator.py` `_cooldown_s` (called in `Aggregator.__init__`) | optional |
| `CZ_MTG_HOST_MIN_INTERVAL` | `host=seconds,host=seconds` | built-in `{axionnow.com: 0.5, shop.threeforonetrading.com: 0.5, gateway.mtgspot.pl: 0.25, untap.cz: 0.25, magicstore.it: 0.5}` (`_load_host_intervals`) | Minimum seconds between request starts per host; overrides the defaults; leading `www.` ignored; `0` disables pacing for a host. Strict (`ValueError` at import of `http_client`, so it also breaks the web app and MCP server start). | `http_client.py` `_parse_host_intervals`, `HOST_MIN_INTERVAL_S` | optional |
| `CZ_MTG_CONTACT` | string (a URL or an e-mail address) | project homepage from package metadata, else `_FALLBACK_HOMEPAGE` | Contact in the `User-Agent` `CardTutor/<version> (+<contact>)` that EVERY outbound shop and Scryfall request carries (no adapter sends a browser agent any more). Shop operators see it, so give an address they can reach. Ignored (falls back to the homepage) if it contains control characters (CR/LF would break requests). | `http_client.py` `build_user_agent` (at import, `USER_AGENT`) | optional (recommended) |
| `CZ_MTG_SCRYFALL_CACHE` | directory | `~/.cache/cz-mtg-compare/scryfall` | Scryfall on-disk cache dir. An uncreatable directory only disables the disk cache (warning), it does not fail startup. | `scryfall.py` `_default_cache_dir` | writable dir (documented in `docs/production.md`) |
| `CZ_MTG_FX_CACHE` | directory | `~/.cache/cz-mtg-compare/fx` | CNB exchange-rate cache dir (`rates.json`, TTL `CACHE_TTL_SECONDS` 24 h). | `fx.py` `_cache_dir` | writable dir |
| `CZ_MTG_EUR_TO_CZK`, `CZ_MTG_GBP_TO_CZK`, `CZ_MTG_PLN_TO_CZK`, `CZ_MTG_RON_TO_CZK`, `CZ_MTG_DKK_TO_CZK` | float > 0, finite | unset (`fx.ENV_VARS`); static fallbacks `STATIC_DEFAULTS`: EUR 24.5, GBP 28.5, PLN 5.8, RON 4.6, DKK 3.3 | Manual rate; when set it wins over the live CNB rate for that currency. Lenient: invalid/non-positive is treated as unset. | `fx.py` `rate_from_env` and the two rate lookup paths | optional |

Implicit, not read by this code: `httpx.AsyncClient` in `http_client.get_client` keeps httpx's default `trust_env`, so the standard proxy/CA variables (`HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`, ...) apply to all shop and Scryfall requests. Not verified: whether production sets any.

## Adapters and shop credentials

| Variable | Type | Default | Effect | Read in | Production |
|----------|------|---------|--------|---------|------------|
| `CZ_MTG_<SHOP>_USER` and `CZ_MTG_<SHOP>_PASS` (`<SHOP>` = upper-case shop id, any of `ALL_SHOPS`: e.g. `CZ_MTG_NAJADA_USER`) | string or `op://Vault/Item/Field` 1Password reference | unset | Account credentials for login/cart (MCP only). Both unset: shop has no credentials; exactly one set or empty: `CredentialError` on first use; `op://` values resolved with `op read --no-newline` (timeout `_OP_READ_TIMEOUT_S` 10 s) and cached per process. `has_credentials` is a cheap presence check that does not resolve references. | `credentials.py` `credentials_for`, `has_credentials` | **must stay unset** (guard) |
| `CZ_MTG_<SHOP>_PASSWORD` | - | - | **Not read by any code.** The startup guard nevertheless refuses it when set (`startup_guard.py` builds names with suffixes `USER`, `PASS`, `PASSWORD`). | `startup_guard.py` only | must stay unset |
| `MKM_APP_TOKEN`, `MKM_APP_SECRET`, `MKM_ACCESS_TOKEN`, `MKM_ACCESS_TOKEN_SECRET` | string | unset | Cardmarket OAuth1 credentials; **all four** must be truthy or the Cardmarket adapter is not added to the default adapter list. | `adapters/cardmarket.py` `MkmCredentials.from_env`; `adapters/__init__.py` `build_default_adapters` | **must stay unset** (guard) |
| `MKM_API_BASE` | URL | `https://api.cardmarket.com/ws/v2.0/output.json` (`DEFAULT_API_BASE`) | Cardmarket API base (only read together with the credentials). | `adapters/cardmarket.py` | optional |
| `MKM_EUR_TO_CZK` | float > 0 | unset | Cardmarket-only EUR rate override, highest priority for that adapter. Lenient. | `adapters/cardmarket.py` via `fx.rate_from_env` | optional |

## Web server and process

| Variable | Type | Default | Effect | Read in | Production |
|----------|------|---------|--------|---------|------------|
| `CZ_MTG_PUBLIC_BASE_URL` | http(s) URL with host | **no default at runtime** for the web app: unset/blank raises. (`oauth_config.GoogleOAuthSettings.from_env` and `email_verification.public_base_url` fall back to `http://localhost:8080`, `PUBLIC_BASE_URL_ENV`; the fallback is unreachable through `main` and a bare `create_app()`, but reachable when `db_settings` or `auth_settings` is injected, which skips the base-URL check, as the tests do.) | Public origin. Drives: production detection (`is_production`), mail links (`/verify?token=`, `/reset?token=`), the default Google redirect URI, Checkout/Portal return URLs. | `startup_guard.is_production`, `app.create_app` (refuses unset when no `db_settings` and no `auth_settings` injected), `web/main.py` `main` (`SystemExit`), `billing.provider_from_env`, `email_verification.public_base_url`, `oauth_config.py` | **required**, `https://` non-loopback |
| `CZ_MTG_TRUSTED_PROXIES` | comma list of IPs/CIDRs (or `*`) | `127.0.0.1` | Peers allowed to set the client address through `X-Forwarded-For`; passed as `forwarded_allow_ips` to uvicorn. Only `cz-mtg-compare-web` and `scripts/dev_web.py` honour it (uvicorn's own `FORWARDED_ALLOW_IPS` is ignored there). | `web/main.py` `main`; guard in `startup_guard.py` | optional; must match the proxy's address; must not trust every peer |
| `CZ_MTG_MAX_BODY_BYTES` | int >= 1 | `524288` (`DEFAULT_MAX_BODY_BYTES`) | Request body cap, `413` above. Strict. | `web/hardening.py` `max_body_bytes_from_env` (`BodySizeLimitMiddleware`) | optional |
| `CZ_MTG_RATE_SEARCH_PER_MINUTE` | int >= 1 | `60` | `search` and `csrf` buckets. Strict. | `web/rate_limit.py` `RateLimitSettings.from_env` | optional |
| `CZ_MTG_RATE_AUTH_PER_MINUTE` | int >= 1 | `10` | `auth` bucket (including the Google callback and logout). Strict. | same | optional |
| `CZ_MTG_RATE_OPTIMIZE_PER_MINUTE` | int >= 1 | `3` | `optimize` and `check` buckets. Strict. | same | optional |
| `CZ_MTG_RATE_META_PER_MINUTE` | int >= 1 | `120` | `meta` bucket (including `GET /v1/billing/plans` and `/v1/billing/subscription`). Strict. | same | optional |
| `CZ_MTG_RATE_IMAGES_PER_MINUTE` | int >= 1 | `30` | `images` bucket (`POST /v1/cards/images`). Strict. | same | optional |
| `CZ_MTG_RATE_MAX_KEYS` | int >= 1 | `10000` | Max tracked `(bucket, client)` keys. Strict. | same | optional |

Buckets and routes: [http-api.md](http-api.md#rate-limiting).

## Database

| Variable | Type | Default | Effect | Read in | Production |
|----------|------|---------|--------|---------|------------|
| `CZ_MTG_DATABASE_URL` | SQLAlchemy async URL | `sqlite+aiosqlite:///:memory:` (`_DEFAULT_URL`; empty counts as unset) | The web app's database. File SQLite gets `journal_mode=WAL`, `busy_timeout=5000`, `synchronous=NORMAL` on connect (`db/engine.py`); in-memory skips WAL. Also used by Alembic (`migrations/env.py` calls `DatabaseSettings.from_env()`) and `scripts/beta_stats.py` (which exits unless the variable is present in the environment). The MCP server never touches the DB. `migrations/env.py` refuses to run (`SystemExit`) when the variable is unset or points to an in-memory database, so `alembic upgrade head` can no longer "succeed" against a database that vanishes with the process. | `db/config.py` `DatabaseSettings.from_env` | **required**, file DB; in-memory is refused by the guard |
| `CZ_MTG_DATABASE_ECHO` | bool (`1`, `true`, `yes`, case-insensitive) | false | SQLAlchemy engine echo (logs SQL incl. session ids). | `db/config.py` | **must not be true** (guard) |

## Sessions and cookies

All read in `web/auth_config.py` `AuthCookieSettings.from_env`.

| Variable | Type | Default | Effect | Production |
|----------|------|---------|--------|------------|
| `CZ_MTG_COOKIE_SECURE` | bool: `1`/`true`/`yes`/`on` is true, **anything else is false** (`_bool_env`) | `true` | `Secure` flag on both cookies; also decides the `__Host-` prefix (see names). | must not be false (guard) |
| `CZ_MTG_COOKIE_SAMESITE` | `lax`/`strict`/`none` (case-insensitive) | `lax`; an unknown value silently becomes `lax` | `SameSite`. | must not be `none` (guard, which compares the raw env value lowercased) |
| `CZ_MTG_COOKIE_DOMAIN` | string | unset (host-only) | `Domain` attribute; when set, the `__Host-` prefix is not used. | optional |
| `CZ_MTG_SESSION_COOKIE_NAME` | string | `__Host-cz_session` when secure and no domain, else `cz_session` | Session cookie name; explicit value wins. | optional |
| `CZ_MTG_CSRF_COOKIE_NAME` | string | `__Host-cz_csrf` / `cz_csrf` likewise | CSRF cookie name. | optional |
| `CZ_MTG_SESSION_TTL_SECONDS` | int > 0 | `2592000` (30 days) | User session lifetime. Lenient: invalid/non-positive -> default. | optional |
| `CZ_MTG_ANON_SESSION_TTL_SECONDS` | int >= 1 | `7200` (2 h) | Anonymous session lifetime. Strict. | optional |

## Auth and e-mail

| Variable | Type | Default | Effect | Read in | Production |
|----------|------|---------|--------|---------|------------|
| `CZ_MTG_SMTP_HOST` | string | unset | With `CZ_MTG_SMTP_FROM` selects `SmtpMailer`; otherwise `LoggingMailer` (writes mail links to the log at INFO). | `web/mailer.py` `mailer_from_env` | **required** (with `_FROM`; guard) |
| `CZ_MTG_SMTP_FROM` | string | unset | `From` address. | same | **required** |
| `CZ_MTG_SMTP_SECURITY` | `starttls` / `ssl` / `none` | `starttls` | Transport security. Strict: other value -> `ValueError`. | same | optional |
| `CZ_MTG_SMTP_PORT` | int | `587`, or `465` when security is `ssl` | Port. Strict: non-integer -> `ValueError`. | same | optional |
| `CZ_MTG_SMTP_USER` | string | unset | SMTP login user (login only when set). | same | optional |
| `CZ_MTG_SMTP_PASSWORD` | string | unset | SMTP login password. | same | optional |
| `CZ_MTG_MAIL_DAILY_BUDGET` | int >= 1 | `500` (`MailBudget.__init__` default limit) | Verification and reset mails per UTC day per process; spent budget: signup `503`, other mail routes still answer normally but send nothing. Strict. | `web/mailer.py` `MailBudget.from_env` (`create_app`) | optional |
| `CZ_MTG_SIGNUP_PER_IP_PER_DAY` | int >= 1 | `5` | Signups per client-address subject per UTC day (counted before the duplicate check). Strict. | `web/app.py` `create_app` via `quota.positive_int_env` | optional |
| `CZ_MTG_EMAIL_VERIFY_TTL_SECONDS` | int > 0 | `86400` (24 h) | Verification token lifetime. Lenient. | `web/email_verification.py` `token_ttl` | optional |
| `CZ_MTG_PASSWORD_RESET_TTL_SECONDS` | int > 0 | `3600` (1 h) | Reset token lifetime. Lenient. | `web/password_reset.py` `reset_ttl` | optional |

## OAuth (Google)

All read in `web/oauth_config.py` `GoogleOAuthSettings.from_env`. The real client (`AuthlibGoogleOAuthClient`) is built in `create_app` only when both id and secret are truthy; otherwise `/v1/auth/oauth/google/*` answers `503`.

| Variable | Default | Effect | Production |
|----------|---------|--------|------------|
| `CZ_MTG_OAUTH_GOOGLE_CLIENT_ID` | unset | Client id. | optional |
| `CZ_MTG_OAUTH_GOOGLE_CLIENT_SECRET` | unset | Client secret. | optional |
| `CZ_MTG_OAUTH_GOOGLE_REDIRECT_URI` | `{CZ_MTG_PUBLIC_BASE_URL}/v1/auth/oauth/google/callback` (`CALLBACK_PATH`) | Callback URL registered with Google. The post-login redirect target in `app.py` is this URI with the path removed. | optional |

## Quota and plans

All read in `web/quota.py` `QuotaSettings.from_env` unless noted. `positive_int_env` is strict (`ValueError "<name> must be a positive integer"`).

| Variable | Type | Default | Effect | Production |
|----------|------|---------|--------|------------|
| `CZ_MTG_QUOTA_ENABLED` | bool: `0`/`false`/`no`/`off` disable, any other value (including empty) enables | `true` | Master switch (see [http-api.md](http-api.md#quota-and-plans)). | **must not be false** (guard) |
| `CZ_MTG_QUOTA_HASH_SECRET` | string | random per process (`secrets.token_hex(32)`; a warning is logged when the quota is enabled) | HMAC key for client-address subjects. | **required** while quota enabled (guard); identical across restarts/workers |
| `CZ_MTG_QUOTA_TZ` | IANA zone name | `Europe/Prague` | Defines the quota day. Strict: `ValueError "CZ_MTG_QUOTA_TZ must be an IANA time zone name"`. Also read by `scripts/beta_stats.py` (exits with that message). | optional |
| `CZ_MTG_QUOTA_ANON_PER_DAY` | int >= 1 | `2` (`ANONYMOUS.daily_searches`) | Anonymous units per day. | optional |
| `CZ_MTG_QUOTA_FREE_PER_DAY` | int >= 1 | `10` (`FREE.daily_searches`); `100` when `CZ_MTG_BETA_FREE_PREMIUM` is on | Verified free-account units per day. | optional |
| `CZ_MTG_QUOTA_ANON_SHOPS` | comma list of shop ids | `cernyrytir` (`ANONYMOUS_SHOPS`) | Shops anonymous callers may search. Strict: empty list or unknown id -> `ValueError`. | optional |
| `CZ_MTG_QUOTA_FREE_SHOPS` | comma list of shop ids | `cernyrytir,rishada,mtgspot` (`FREE_SHOPS`); all shops (`None`) in beta mode | Shops free accounts may search. Strict, same validation. Presence in the environment (even empty) triggers validation, so `CZ_MTG_QUOTA_FREE_SHOPS=` (empty) fails startup with `must list at least one shop id`; it cannot mean "no shops", unset the variable instead. | optional |
| `CZ_MTG_QUOTA_ANON_ATTEMPTS_PER_DAY` | int >= 1 | `20` | Attempts cap for anonymous subjects. | optional |
| `CZ_MTG_QUOTA_ATTEMPTS_PER_DAY` | int >= 1 | `300` | Attempts cap for logged-in verified users. | optional |
| `CZ_MTG_BETA_FREE_PREMIUM` | bool: `1`/`true`/`yes`/`on` | false | Free tier gets Premium's `daily_searches`, all shops and `bulk_max_cards`; reported as `beta` by `GET /v1/config`. Explicit `CZ_MTG_QUOTA_FREE_*` still win. | optional (open beta) |

Anonymous quota keys are stored as `ip:<hmac>`; the plan constants (`plans.py`) are `ANONYMOUS` 2/day, `FREE` 10/day with `bulk_max_cards` 10, `PREMIUM` 100/day with `bulk_max_cards` 100.

## Billing

| Variable | Type | Default | Effect | Read in | Production |
|----------|------|---------|--------|---------|------------|
| `CZ_MTG_STRIPE_SECRET_KEY` | string | unset | Stripe secret key; with the webhook secret enables `StripeBillingProvider`. Exactly one of the two set: warning, billing disabled. Also read by `scripts/stripe_setup.py` (exits when empty). | `web/billing.py` `provider_from_env` (`STRIPE_SECRET_ENV`) | "must stay unset while payments are off" (`docs/production.md`); not enforced by the guard |
| `CZ_MTG_STRIPE_WEBHOOK_SECRET` | string | unset | Webhook signing secret (`whsec_...`). | same (`STRIPE_WEBHOOK_SECRET_ENV`) | same |
| `CZ_MTG_BILLING_DEV_FAKE` | bool (`1`/`true`/`yes`) | unset | Fake provider (`DevBillingProvider`) for local development. Ignored (warning) when both Stripe vars are set. Refused with `RuntimeError` unless `CZ_MTG_PUBLIC_BASE_URL` is **explicitly** set to a loopback host (`localhost`, `127.0.0.1`, `::1`, `LOOPBACK_HOSTS`). | same (`DEV_FAKE_ENV`) | **must stay unset** (refused for non-loopback anyway; not in the guard's list) |

## Feedback

All read in `web/feedback.py` `FeedbackSettings.from_env`.

| Variable | Type | Default | Effect | Production |
|----------|------|---------|--------|------------|
| `CZ_MTG_FEEDBACK_GITHUB_TOKEN` | string | unset | GitHub token for the issue mirror (never logged). | optional |
| `CZ_MTG_FEEDBACK_GITHUB_REPO` | `owner/repo` (`REPO_PATTERN`) | unset | Repo receiving mirrored issues (label `feedback`). Strict: malformed -> `ValueError "CZ_MTG_FEEDBACK_GITHUB_REPO must look like owner/repo"`. Mirror needs both. | optional |
| `CZ_MTG_FEEDBACK_PER_SENDER_PER_DAY` | int >= 1 | `5` | Feedback messages per sender per UTC day. Strict. | optional |

Hard-coded caps (not env): `MAX_FEEDBACK_PER_DAY` 200, `MAX_ISSUES_PER_DAY` 20 in `feedback.py`.

## Caches, retention and constants that are not configurable

Not environment variables, but often mistaken for them (change in code): `aggregator.PER_SHOP_TIMEOUT_S` 20 s, `CACHE_TTL_S` 600 s, `PARTIAL_CACHE_TTL_S` 60 s, `CACHE_MAX_ENTRIES` 5000, `BREAKER_BURST_WINDOW_S` 5 s; `adapters/base.SOFT_DEADLINE_S` 10 s; `http_client.DEFAULT_TIMEOUT` (10 s, connect 5 s), `PER_HOST_CONCURRENCY` 3, `RETRY_AFTER_DEFAULT_S` 5, `RETRY_AFTER_MAX_S` 30; `fx.REQUEST_TIMEOUT_SECONDS` 5 s; `scryfall.MIN_REQUEST_INTERVAL_S` 0.1, `PRINTS_CACHE_TTL_S` 7 days, `EXACT_CACHE_TTL_S` / `PRINTED_NAMES_CACHE_TTL_S` / `LEGACY_CACHE_TTL_S` 30 days, `EXACT_PRUNE_AFTER_S` 365 days, `MISS_CACHE_TTL_S` 3600, `MISS_CACHE_MAX` 5000, `ALIAS_CACHE_MAX` 5000, `ALIAS_CACHE_TTL_S` 3600, `FAILURE_MEMORY_TTL_S` 300; `fx.FAILURE_RETRY_SECONDS` 3600; `service.SCRYFALL_LOOKUP_TIMEOUT_S` 5, `EDITION_CODES_TIMEOUT_S` 3, `SCRYFALL_BACKOFF_S` 45, `DECKLIST_RESOLVE_TIMEOUT_S` 45; `models.MAX_NAME_LENGTH` 120 (the limit of every card route and of a decklist item name); `adapters/rishada.LOGIN_RETRY_AFTER_S` 600; `adapters/blacklotus.MAX_DETAIL_FETCHES` 8; `adapters/magicstore.SCRYFALL_TIMEOUT_S` 6 and `_SHOP_TIMEOUT` 18 s; `web/passwords.py` Argon2 `TIME_COST` 3, `MEMORY_COST_KIB` 65536, `PARALLELISM` 4, `HASH_LEN` 32, `SALT_LEN` 16; `web/catalog.LONG_TERM_UNAVAILABLE` (`bazaarofmagic`); `maintenance.SEARCH_HISTORY_RETENTION_DAYS` 90, `TOKEN_RETENTION_DAYS` 7, `UNVERIFIED_ACCOUNT_RETENTION_DAYS` 7, `MAINTENANCE_INTERVAL_S` 86400; `sessions.LAST_SEEN_INTERVAL` 60 s; `quota.RUN_SLOT_MAX_AGE_S` 900 s, `MAX_COUNTER_SUBJECTS` 100000; `billing.PERIOD_GRACE` 3 days; `stripe_client.REQUEST_TIMEOUT_S` 20 s; `mailer._SMTP_TIMEOUT_SECONDS` 15 s (a socket timeout of `smtplib`, not a limit of the whole mail send).

## Scripts

| Script | Variables | Behaviour |
|--------|-----------|-----------|
| `scripts/dev_web.py` | sets with `setdefault`: `CZ_MTG_DATABASE_URL` (`sqlite+aiosqlite:///<repo>/.local/web.sqlite3`), `CZ_MTG_COOKIE_SECURE=false`, `CZ_MTG_PUBLIC_BASE_URL=http://127.0.0.1:5173`, `CZ_MTG_FX_CACHE=<repo>/.local/cache`; `CZ_MTG_BILLING_DEV_FAKE=true` unless `CZ_MTG_STRIPE_SECRET_KEY` is set | Runs `alembic upgrade head` unless `CZ_MTG_DATABASE_URL` was already in the environment, then starts `python -m cz_mtg_compare.web.main --host 127.0.0.1 --port 8080`. Needs `.venv`. Loopback development only. |
| `scripts/beta_stats.py` | `CZ_MTG_DATABASE_URL` (required in the environment), `CZ_MTG_QUOTA_TZ` | Read-only product statistics (see `docs/production.md`). |
| `scripts/stripe_setup.py` | `CZ_MTG_STRIPE_SECRET_KEY` (required) | Creates product/prices idempotently (`docs/billing.md`). |

## Boolean spellings

| Variable | True | Notes |
|----------|------|-------|
| `CZ_MTG_COOKIE_SECURE` | `1`, `true`, `yes`, `on` | everything else is **false** (so `CZ_MTG_COOKIE_SECURE=ture` disables Secure); case-insensitive, whitespace stripped |
| `CZ_MTG_QUOTA_ENABLED` | anything except `0`, `false`, `no`, `off` | inverse logic: a typo keeps the quota on |
| `CZ_MTG_BETA_FREE_PREMIUM` | `1`, `true`, `yes`, `on` | |
| `CZ_MTG_BILLING_DEV_FAKE` | `1`, `true`, `yes` | no `on` |
| `CZ_MTG_DATABASE_ECHO` | `1`, `true`, `yes` | no `on`; the guard uses the same set |

## Startup guard

`startup_guard.check_production_config(...)`, called from `create_app` (`web/app.py`) right after the quota settings are built.

**When it applies**: `is_production()` is true when `CZ_MTG_PUBLIC_BASE_URL` is non-empty and its host is not in `billing.LOOPBACK_HOSTS` (`localhost`, `127.0.0.1`, `::1`). A non-empty value that is not an http(s) URL with a host (for example `cardtutor.cz`) raises `RuntimeError "CZ_MTG_PUBLIC_BASE_URL must be an http(s) URL with a host, ..."` instead of counting as development. Unset or loopback: the guard returns immediately.

**What is checked** (all problems are collected and raised together as one `RuntimeError "CZ_MTG_PUBLIC_BASE_URL is a non-loopback host (production) but: <item>; <item>..."`):

| Item in the error | Condition |
|-------------------|-----------|
| `CZ_MTG_DATABASE_URL (unset or in-memory)` | `database_url` is not None (i.e. `db_settings` was **not** injected) and `is_in_memory_database` (SQLite with empty path, `:memory:` or `mode=memory`; `sqlite+aiosqlite://` counts) |
| `CZ_MTG_SMTP_HOST and CZ_MTG_SMTP_FROM (mails would only be logged)` | `mailer` not injected and `mailer_from_env()` returned a `LoggingMailer` |
| `CZ_MTG_QUOTA_HASH_SECRET` | `quota_settings` not injected, quota enabled, and the variable is empty/unset |
| `CZ_MTG_COOKIE_SECURE must not be false` | `auth_settings` not injected and `auth.secure` is false |
| `CZ_MTG_QUOTA_ENABLED must not be false` | `quota_settings` not injected and the quota is disabled |
| `<name> must be unset (public searches would use the operator's shop account)` | any of `CZ_MTG_<SHOP>_USER`, `_PASS`, `_PASSWORD` for every shop in `ALL_SHOPS`, or `MKM_APP_TOKEN`, `MKM_APP_SECRET`, `MKM_ACCESS_TOKEN`, `MKM_ACCESS_TOKEN_SECRET`, has a non-blank value (`MKM_EUR_TO_CZK` and `MKM_API_BASE` are allowed) |
| `CZ_MTG_PUBLIC_BASE_URL must be https` | scheme is `http` |
| `CZ_MTG_TRUSTED_PROXIES must not trust every peer (...)` | any comma item is `*` or a network with prefix length 0 (`0.0.0.0/0`, `::/0`); plain host names are not judged |
| `CZ_MTG_COOKIE_SAMESITE must not be none` | env value, lowercased, is `none` (checked on the raw env, even if `auth_settings` was injected) |
| `CZ_MTG_DATABASE_ECHO must not be true (it logs session ids)` | env value lowercased in `{1, true, yes}` (raw env, even if injected) |

Objects injected into `create_app` (`db_settings`, `auth_settings`, `mailer`, `quota_settings`) are the caller's responsibility and are not checked, except for the raw-env checks marked above. Because the secret check requires `quota.enabled` and the quota-disabled check is separate, `CZ_MTG_QUOTA_ENABLED=false` in production yields only the "must not be false" item.

**Related startup refusals outside the guard**:
- `create_app` raises `RuntimeError` when `CZ_MTG_PUBLIC_BASE_URL` is unset/blank and neither `db_settings` nor `auth_settings` was injected (the module-level `app = create_app()` therefore also refuses, including under `uvicorn cz_mtg_compare.web.app:app`). `web/main.py` `main` exits earlier with the same message.
- `billing.provider_from_env` raises when `CZ_MTG_BILLING_DEV_FAKE` is set without an explicit loopback `CZ_MTG_PUBLIC_BASE_URL`.
- Strict readers (see above) raise `ValueError` on malformed values. Because `web/app.py` calls `create_app()` at import, any such error fails the import of the module.
- The app does **not** validate: that the database is migrated (a missing table surfaces on first use; `maintenance skipped: OperationalError` is logged at startup), that the SMTP server is reachable (`SmtpMailer` never connects at construction), that Stripe or Google credentials are valid.

Production also: no `/docs`, `/redoc`, `/openapi.json`; uvicorn started with `server_header=False`. Operator checklist: [`../production.md`](../production.md).

## Differences from the README configuration table

Compared on 2026-12-11 against `README.md` "Configuration reference" in the working tree at the time of writing:
- Every variable above appears in the README table. README lists six per-shop credential pairs; the code accepts the pair for every shop id (`CZ_MTG_<SHOP>_USER/_PASS`), though only `najada`, `blacklotus`, `tolarie`, `rishada` (login + cart) and `untap` (login) have a login implementation.
- README gives `CZ_MTG_PUBLIC_BASE_URL` the default `http://localhost:8080` in its table; for the web app the variable is mandatory (see above) and that value is only a fallback in two helper functions. Not verified: whether the README row has been reworded since this comparison.
- README's guard text matches the code (all items present); it lists `_PASSWORD` shop variables, which no code reads (the guard refuses them anyway).
- README states `CZ_MTG_COOKIE_SECURE` "Set to `false`" for dev; any value outside `1/true/yes/on` disables it (not only `false`).

## Gotchas

- `CZ_MTG_QUOTA_ENABLED` has inverse parsing (only `0/false/no/off` disable); `CZ_MTG_COOKIE_SECURE` has forward parsing (only `1/true/yes/on` enable). A typo means opposite things.
- `CZ_MTG_OPTIMIZE_CONCURRENCY`, `CZ_MTG_SHOP_FAILURE_THRESHOLD` and `CZ_MTG_SHOP_COOLDOWN_S` are read in the constructors of `DecklistOptimizer` / `Aggregator`, which `service.default_service` builds at import: an invalid value fails startup (as the README says). `CZ_MTG_MAX_UNIQUE_CARDS` and `CZ_MTG_CONSOLIDATE_TOLERANCE_PCT` are read on every call, so changing them needs no restart in tests (`monkeypatch.setenv`) but they are also warn-and-default.
- `CZ_MTG_HOST_MIN_INTERVAL` is parsed at import of `http_client`; an invalid value breaks both entry points.
- `CZ_MTG_QUOTA_FREE_SHOPS=""` fails startup (see the quota table); only an unset variable keeps the default.
- `CZ_MTG_<SHOP>_PASSWORD` is refused by the startup guard but never read by any code; the real variable is `CZ_MTG_<SHOP>_PASS`.
- `CZ_MTG_DISABLED_SHOPS` silently ignores unknown ids; `CZ_MTG_QUOTA_*_SHOPS` raises on unknown ids. `ALL_SHOPS` has 21 ids; the default adapter list has 12 (`magicmadhouse`, `jkentertainment`, `bazaarofmagic`, `spellenwinkel`, `playin`, `magicstore`, `axionnow` and `threeforone` are commented out in `build_default_adapters`, Cardmarket needs credentials), so a plan shop that is not configured simply drops out of the search, and a request naming only such shops answers `no_shops`.
- The startup guard refuses the shop credential variables because the web search endpoints would use the operator's accounts; the MCP server is the intended consumer of those variables.
- Counters configured here (`CZ_MTG_RATE_*`, attempts caps, signup/feedback/mail budgets) are per process; changing worker count changes the effective limits.
- A variable set to the empty string counts as set for `os.environ.get(name)` readers (`positive_int_env` raises on `""`) but as unset for `... or default` readers (`CZ_MTG_DATABASE_URL`, `CZ_MTG_OAUTH_GOOGLE_*`, `CZ_MTG_COOKIE_DOMAIN`, `CZ_MTG_SMTP_USER/PASSWORD`).

## Changing this safely

- **Add a variable**: read it in one place with a name constant (`FOO_ENV`), choose strict vs lenient on purpose, put it in a settings dataclass created in `create_app` when it is web-side, add it to the README table (required by the repo's `CLAUDE.md`), to the right table here, and to `docs/production.md`/`docs/billing.md` when an operator must set it. Tests: next to the area (`tests/test_web_rate_limit.py` `test_environment_validation`, `tests/test_web_quota.py`, `tests/test_web_security_hardening.py` `test_max_body_bytes_env`, `tests/test_web_mailer_smtp.py`, `tests/test_credentials.py`). Remember `tests/conftest.py` autouse fixtures when a default should differ in tests.
- **Add a production requirement**: extend `check_production_config` (new keyword argument computed in `create_app`, a message in `missing`), mirror it in README ("Startup guard") and `docs/production.md`, and add a case to `tests/test_web_beta_hardening.py` / `tests/test_web_security_hardening.py` (`test_guard_*`, which use the `PROD` env dict).
- **Add a shop**: the guard and `QuotaSettings` validation iterate `ALL_SHOPS`, so credentials for the new shop are covered automatically once its id is added to `models.ShopId` and `ALL_SHOPS`.
