# HTTP API reference

This document is the developer reference for the FastAPI app of `cz-mtg-compare-web`: every route, the middleware stack in front of the routes, who may call what, how requests are rate limited and charged against the daily quota, request and response shapes, every error status and its `detail`/`code`, and the caching headers. For the content of search results (status values, name and edition filtering, autocomplete, prints, NDJSON stream events, decklist check semantics) the authoritative text is [`../web-search-contract.md`](../web-search-contract.md); this file does not repeat it, it adds what that file does not cover (routing, auth, buckets, errors). Billing tiers and Stripe setup are in [`../billing.md`](../billing.md); production deployment is in [`../production.md`](../production.md).

Source files:
- `src/cz_mtg_compare/web/app.py` (`create_app`, auth/card/decklist routes, exception handlers)
- `src/cz_mtg_compare/web/quota.py` (`QuotaService`, `register_quota_routes`: `/v1/quota`, `/v1/account/searches`)
- `src/cz_mtg_compare/web/billing.py` (`register_billing_routes`)
- `src/cz_mtg_compare/web/feedback.py` (`register_feedback_routes`)
- `src/cz_mtg_compare/web/saved_lists.py` (`register_saved_list_routes`)
- `src/cz_mtg_compare/web/schemas.py`, `web/auth_schemas.py`, `models.py`
- `src/cz_mtg_compare/web/middleware.py` (`SessionLoaderMiddleware`, `CSRFMiddleware`)
- `src/cz_mtg_compare/web/rate_limit.py` (`RateLimitMiddleware`, `RateLimitSettings`)
- `src/cz_mtg_compare/web/hardening.py` (`BodySizeLimitMiddleware`, `UnhandledErrorMiddleware`, `SecurityHeadersMiddleware`, `validation_error_handler`)
- `src/cz_mtg_compare/web/client_ip.py`, `web/main.py`, `web/sessions.py`, `web/plans.py`, `web/catalog.py`

Verified against commit a039938 and later changes on this branch, on 2026-12-23.

## Process model

- `cz-mtg-compare-web` (`web/main.py` `main`) starts uvicorn on `cz_mtg_compare.web.app:app` (host default `127.0.0.1`, port `8080`). `web/app.py` builds the module-level `app = create_app()` at import time, so importing the module reads the environment, opens no connection and runs the startup guard (see [configuration.md](configuration.md)).
- `create_app(service, db_settings, auth_settings, mailer, google_oauth_settings, google_oauth_client, rate_limit_settings, quota_settings, billing_provider, clock)` takes every collaborator as an optional argument; tests inject them (`tests/_web_env.py` `Env`). Injected settings objects are never checked by the production guard.
- The DB engine and session factory are created in the lifespan (`app.state.db_engine`, `app.state.session_factory`), not in `create_app`. A maintenance pass runs at startup and then every 24 hours (`web/maintenance.py` `run_maintenance`). On shutdown the lifespan cancels the maintenance loop, disposes the engine and calls `http_client.close_client()` (the shared outbound HTTP client).
- The HTTP API shares `CardCompareService` (`service.py`) with the MCP server; see [mcp-server.md](mcp-server.md) for the differences.
- Responses are JSON unless stated otherwise. All paths are under `/v1`. There is no CORS middleware: the web client and `/v1` are served from one origin (see `docs/production.md`, Reverse proxy).
- OpenAPI: `/docs`, `/redoc`, `/openapi.json` are served in development and disabled (`docs_url=None, redoc_url=None, openapi_url=None`, so they answer the 404 of an unknown path) when `startup_guard.is_production()` is true at `create_app` time, i.e. `CZ_MTG_PUBLIC_BASE_URL` names a non-loopback host. `FastAPI(version="0.7.0")` is hard-coded in `create_app` and matches `pyproject.toml` `version` at this commit.

## Middleware stack

Registered in `create_app` with `app.add_middleware`; Starlette makes the **last added the outermost**. Request order (outside to inside), confirmed from `app.user_middleware`:

| # | Middleware | Module | What it does |
|---|-----------|--------|--------------|
| 1 | `SecurityHeadersMiddleware` | `web/hardening.py` | Adds `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin` (`SECURITY_HEADERS`) to **every** response, including 413/429/403 produced by inner middleware and the 500 of `UnhandledErrorMiddleware`. Adds `Cache-Control: no-store` when the path is in `NO_STORE_EXACT` or starts with one of `NO_STORE_PREFIXES` and the response did not set `Cache-Control` itself. |
| 2 | `UnhandledErrorMiddleware` | `web/hardening.py` | Catches an exception no handler took and answers `500 {"detail": "internal error"}`; the response then passes through `SecurityHeadersMiddleware`, so it carries the security headers. Logs only the exception type (`unhandled exception: <Type>`). Re-raises when the response has already started and re-raises `ClientDisconnect`. |
| 3 | `BodySizeLimitMiddleware` | `web/hardening.py` | `413 {"detail": "request too large"}` when the body exceeds `max_bytes` (env `CZ_MTG_MAX_BODY_BYTES`, default `DEFAULT_MAX_BODY_BYTES` = 524288). Checks the `Content-Length` header first (answered before anything reads the body; an unparsable header counts as 0), and counts bytes of chunked bodies while they stream (`_BodyTooLarge`, an `HTTPException` subclass so FastAPI re-raises it as 413 instead of turning it into 400). Only while no response has started: after `http.response.start` the exception propagates. Response bodies are never capped. |
| 4 | `RateLimitMiddleware` | `web/rate_limit.py` | Per-process sliding window per `(bucket, client address)`; see [Rate limiting](#rate-limiting). Runs before the session is loaded, so a rejected request costs no DB read. |
| 5 | `SessionLoaderMiddleware` | `web/middleware.py` | Reads the session cookie, loads the session row (`sessions.load_session`), sets `scope["state"]["session"]` (a detached `Session` or `None`) and `["user_id"]`. Bumps `last_seen_at` at most once per `LAST_SEEN_INTERVAL` (60 s). A failure to persist that touch is logged and swallowed (the row is re-read by its hash). An expired row is deleted and the delete committed inside `sessions.load_session`, and the request is anonymous. |
| 6 | `CSRFMiddleware` | `web/middleware.py` | Double-submit CSRF check; see [CSRF](#csrf). |
| - | `ExceptionMiddleware` / routes | Starlette/FastAPI | Handlers registered in `create_app` (see [Error format](#error-format)). |

Order consequences:
- A body whose `Content-Length` declares an oversized size is refused before it can consume rate-limit budget (a chunked body is counted while the app reads it, after `RateLimitMiddleware` recorded the hit); a rate-limited request is refused before any session DB read; CSRF can read `request.state.session` because the loader is outside it.
- The calls in `create_app` are in the order CSRF, SessionLoader, RateLimit, BodySizeLimit, UnhandledError, SecurityHeaders; the last added is the outermost, which makes the stack above (the comment above them says the same).
- `UnhandledErrorMiddleware` exists because Starlette's own handler for a bare `Exception` (`ServerErrorMiddleware`) sits outside all user middleware, so its plain-text 500 would carry no security headers.
- `web/main.py` starts uvicorn with `access_log=False`: the reverse proxy logs requests, and an application access line would put query strings into the journal.
- `SessionLoaderMiddleware`, `CSRFMiddleware`, `BodySizeLimitMiddleware`, `UnhandledErrorMiddleware` and `SecurityHeadersMiddleware` are pure ASGI classes, not `BaseHTTPMiddleware`: the latter swallows `http.disconnect`, which `request.is_disconnected()` in the quota gate and the NDJSON stream need, and would buffer streams.
- HSTS, Content-Security-Policy and `Permissions-Policy` are **not** set by the app; the reverse proxy sets them (Caddyfile in `docs/production.md`). uvicorn runs with `server_header=False`.

### No-store routes

`SecurityHeadersMiddleware` (`hardening.py` `NO_STORE_EXACT`, `NO_STORE_PREFIXES`): `Cache-Control: no-store` is added on `/v1/cards/compare`, `/v1/cards/search`, `/v1/quota`, and on every path that starts with `/v1/auth/`, `/v1/account/`, `/v1/decklists/`, `/v1/billing/`, `/v1/feedback`, `/v1/lists` or `/v1/config` (also on their error responses, e.g. a 422, a 404 below those prefixes or the `503 billing not configured`). Paths are compared after stripping a trailing `/`. A route that sets its own `Cache-Control` keeps it. These routes set `no-store` themselves as well: `/v1/quota`, `/v1/account/searches`, `/v1/auth/me` (also its 401), `/v1/billing/subscription` and `/v1/billing/checkout/confirm` (all their responses), and the stream response (`Cache-Control: no-store`, `X-Accel-Buffering: no`). No route sends `ETag`, `Last-Modified` or a positive `max-age`: public reads (`/v1/shops*`, `/v1/cards/lookup`, `/v1/cards/autocomplete`, `/v1/cards/prints`, `/v1/health`) carry no cache header, so caching of them is left to the proxy/browser heuristics. (`/v1/config`, `/v1/billing/plans` and the other billing routes are `no-store` through the prefixes above.)

### Client address

`web/client_ip.py` `client_ip` returns the ASGI client host (`"unknown"` when absent). The app never reads `X-Forwarded-For` itself. In `web/main.py` `main`, uvicorn is started with `proxy_headers=True` and `forwarded_allow_ips=$CZ_MTG_TRUSTED_PROXIES` (default `127.0.0.1`), so uvicorn rewrites `scope["client"]` from `X-Forwarded-For` only when the TCP peer is in that list. Running `uvicorn cz_mtg_compare.web.app:app` directly keeps uvicorn's defaults (and its `FORWARDED_ALLOW_IPS`). The rate limiter and the quota (`QuotaService.ip_subject`) key on `canonical_ip(client address)` (`web/quota.py`): IPv6 collapses to its /64, IPv4-mapped IPv6 to the IPv4, an unparsable value stays as is. Tests: `tests/test_web_client_ip.py`, `tests/test_web_beta_hardening.py` `test_limiter_shares_a_bucket_per_ipv6_slash_64`.

## Rate limiting

`RateLimitMiddleware._classify` maps `(method, path)` (path stripped of trailing `/`) to a bucket; unlisted routes are unlimited. The key is `(bucket, canonical client address)`; the window is 60 s (`now - 60`). The table of buckets holds at most `max_keys` keys (`CZ_MTG_RATE_MAX_KEYS`, default 10000): when full, keys whose newest hit is older than 60 s are dropped, then the least recently used key is evicted, so a new client is never rejected because the table is full. The limiter is per process and in memory (reset on restart, not shared between workers).

A rejected request answers `429 {"detail": "Too many requests"}` with `Retry-After: <seconds>` = `max(1, ceil(oldest hit + 60 - now))`. It has no `code`.

| Bucket | Limit (env, default) | Routes |
|--------|----------------------|--------|
| `search` | `CZ_MTG_RATE_SEARCH_PER_MINUTE`, 60 | `GET /v1/cards/search`, `/v1/cards/compare`, `/v1/cards/lookup`, `/v1/cards/autocomplete`, `/v1/cards/prints` (one shared bucket) |
| `check` | `CZ_MTG_RATE_OPTIMIZE_PER_MINUTE`, 3 | `POST /v1/decklists/check` (own bucket, the optimize limit) |
| `images` | `CZ_MTG_RATE_IMAGES_PER_MINUTE`, 30 | `POST /v1/cards/images` |
| `optimize` | `CZ_MTG_RATE_OPTIMIZE_PER_MINUTE`, 3 | `POST /v1/decklists/optimize` and `POST /v1/decklists/optimize/stream` (one shared bucket) |
| `csrf` | `CZ_MTG_RATE_SEARCH_PER_MINUTE`, 60 | `GET /v1/auth/csrf` (own bucket: the web client fetches a token before every write) |
| `auth` | `CZ_MTG_RATE_AUTH_PER_MINUTE`, 10 | `GET /v1/auth/oauth/google/start` and `/v1/auth/oauth/google/callback`; `POST` of `/v1/auth/login`, `/v1/auth/logout`, `/v1/auth/signup`, `/v1/auth/verify/request`, `/v1/auth/verify/confirm`, `/v1/auth/password/forgot`, `/v1/auth/password/reset`, `/v1/auth/password/change`, `/v1/auth/account/delete`, `/v1/billing/checkout`, `/v1/billing/checkout/confirm`, `/v1/billing/portal`, `/v1/feedback`; `GET /v1/auth/account/export` |
| `meta` | `CZ_MTG_RATE_META_PER_MINUTE`, 120 | `GET` of `/v1/quota`, `/v1/auth/me`, `/v1/auth/whoami`, `/v1/account/searches`, `/v1/config`, `/v1/fx`, `/v1/shops`, `/v1/shops/catalog`, `/v1/shops/capabilities`, `/v1/billing/plans`, `/v1/billing/subscription` (`META_PATHS`); `GET` and `DELETE` of `/v1/lists` and `/v1/lists/{id}` (saved lists, matched separately from `META_PATHS`) |
| `lists` | `CZ_MTG_RATE_LISTS_PER_MINUTE`, 10 | `POST /v1/lists` and `PATCH /v1/lists/{id}` (own bucket: each parses up to 100 000 characters, about 0.4 s) |
| none | - | `/v1/health`, `POST /v1/billing/webhook` (Stripe signs it and retries; a 429 would only delay the retries), `POST /v1/billing/dev/cancel`, and any unlisted path or method |

All limits must be positive integers; `RateLimitSettings.__post_init__` and `from_env` raise `ValueError` otherwise (fails startup). Tests: `tests/test_web_rate_limit.py`, `tests/test_web_security_hardening.py` (`test_meta_bucket_*`), `tests/test_web_beta_hardening.py` (`test_google_start_is_in_the_auth_bucket`, `test_csrf_has_its_own_bucket_with_the_search_limit`).

## CSRF

`CSRFMiddleware._check` (`web/middleware.py`):

1. Skipped for methods in `SAFE_METHODS` (`GET`, `HEAD`, `OPTIONS`) and for the paths in `CSRF_EXEMPT_PATHS`: `/v1/auth/csrf`, `/v1/auth/verify/confirm`, `/v1/auth/password/reset`, `/v1/auth/oauth/google/callback`, `/v1/billing/webhook`. (Each has its own bearer-like proof: token in the body, OAuth `state`, Stripe signature.)
2. Skipped when the request carries **no session cookie** (name from `AuthCookieSettings.session_cookie`): an unsessioned request has nothing to protect. Consequence: an anonymous client that never fetched `/v1/auth/csrf` can POST without a token, and a client that holds a session cookie must always send the header.
3. Otherwise the header `X-CSRF-Token` and the CSRF cookie (`AuthCookieSettings.csrf_cookie`) must both be present (`403 {"detail": "csrf token missing"}`), equal (`403 {"detail": "csrf token mismatch"}`), and, when a session row was loaded, equal to `session.csrf_token` (`403 {"detail": "csrf token does not match session"}`). Comparisons use `hmac.compare_digest` on the encoded bytes, so a non-ASCII token is an ordinary `403`.

Cookies (set by `sessions.attach_cookies`, cleared by `clear_cookies`; flags from `web/auth_config.py` `AuthCookieSettings`): session cookie `HttpOnly`, CSRF cookie readable by JS; both `Path=/`, `Secure`/`SameSite`/`Domain` from env. `Max-Age` is the full session TTL for logged-in sessions, `anon_session_ttl` for anonymous ones. Default names are `__Host-cz_session` / `__Host-cz_csrf` when `secure` is true and no `CZ_MTG_COOKIE_DOMAIN` is set, else `cz_session` / `cz_csrf`. The session cookie value is a random token; the DB stores only its SHA-256 (`sessions.hash_session_id`).

Typical client flow: `GET /v1/auth/csrf` (creates an anonymous session, sets both cookies, returns the token), then send `X-CSRF-Token: <token>` on every write. Login, signup and Google sign-in **rotate** the session: the caller's old session row is deleted and new cookies (with a new CSRF token) are set, so the client must re-read the CSRF cookie afterwards.

## Authentication model

There are no API keys or bearer tokens. A "session" is the cookie above. `request.state.session` is `None` (no/invalid/expired cookie), an anonymous session (`user_id is None`; created by `/v1/auth/csrf` or the OAuth start) or a user session. Access levels used by routes:

| Level | Meaning | How decided |
|-------|---------|-------------|
| anonymous | any caller, with or without cookie | - |
| session | a user session (`session.user_id` set) | route checks `request.state.session`; else `401 {"detail": "authentication required"}` |
| verified | user session whose `User.email_verified` is true | `QuotaService.resolve` -> `Caller.email_verified`; plan `free`/`premium` only for verified users |
| plan | bulk search needs a plan with `bulk_max_cards > 0` | `QuotaService.reserve`/`deny_bulk` |

An unverified account is treated as `anonymous` by the quota (keyed by IP). See [Quota and plans](#quota-and-plans).

## Route catalog

`Auth` column: `any` = no login needed; `login` = session with a user; `verified` = verified e-mail for the full benefit (see each route). `Bucket` = rate-limit bucket (see above). `Charges` = effect on the daily quota.

| Method | Path | Auth | CSRF (when session cookie present) | Bucket | Charges |
|--------|------|------|------------------------------------|--------|---------|
| GET | `/v1/health` | any | n/a | none | no |
| GET | `/v1/config` | any | n/a | meta | no |
| GET | `/v1/fx` | any | n/a | meta | no |
| GET | `/v1/shops/catalog` | any | n/a | meta | no |
| GET | `/v1/shops` | any | n/a | meta | no |
| GET | `/v1/shops/capabilities` | any | n/a | meta | no |
| GET | `/v1/cards/search` | any (plan limits) | n/a | search | 1 card unit if offers, attempt counted |
| GET | `/v1/cards/compare` | any (plan limits) | n/a | search | 1 card unit if offers, attempt counted |
| GET | `/v1/cards/lookup` | any | n/a | search | no |
| GET | `/v1/cards/autocomplete` | any | n/a | search | no |
| GET | `/v1/cards/prints` | any | n/a | search | no |
| POST | `/v1/cards/images` | any | required | images | no |
| POST | `/v1/decklists/check` | login, bulk plan | required | check | never charges, no attempt |
| POST | `/v1/decklists/optimize` | login, bulk plan | required | optimize | 1 unit per distinct list (every successful run, even with no offers), attempt counted |
| POST | `/v1/decklists/optimize/stream` | login, bulk plan | required | optimize | same as optimize |
| GET | `/v1/quota` | any | n/a | meta | no |
| GET | `/v1/account/searches` | login | n/a | meta | no |
| GET | `/v1/billing/plans` | any | n/a | meta | no |
| GET | `/v1/billing/subscription` | login | n/a | meta | no |
| POST | `/v1/billing/checkout` | login, verified | required | auth | no |
| POST | `/v1/billing/checkout/confirm` | login | required | auth | no |
| POST | `/v1/billing/portal` | login | required | auth | no |
| POST | `/v1/billing/webhook` | Stripe signature | exempt | none | no |
| POST | `/v1/billing/dev/cancel` | login (dev provider only) | required | none | no |
| POST | `/v1/feedback` | any | required | auth | no |
| GET | `/v1/lists` | login, verified | n/a | meta | no |
| POST | `/v1/lists` | login, verified | required | lists | no |
| GET | `/v1/lists/{id}` | login, verified | n/a | meta | no |
| PATCH | `/v1/lists/{id}` | login, verified | required | lists | no |
| DELETE | `/v1/lists/{id}` | login, verified | required | meta | no |
| GET | `/v1/auth/csrf` | any | exempt | csrf | no |
| GET | `/v1/auth/whoami` | any | n/a | meta | no |
| GET | `/v1/auth/me` | login | n/a | meta | no |
| POST | `/v1/auth/signup` | any | required | auth | no |
| POST | `/v1/auth/login` | any | required | auth | no |
| POST | `/v1/auth/logout` | any | required | auth | no |
| POST | `/v1/auth/verify/request` | login | required | auth | no |
| POST | `/v1/auth/verify/confirm` | token in body | exempt | auth | no |
| POST | `/v1/auth/password/forgot` | any | required | auth | no |
| POST | `/v1/auth/password/reset` | token in body | exempt | auth | no |
| POST | `/v1/auth/password/change` | login | required | auth | no |
| POST | `/v1/auth/account/delete` | login | required | auth | no |
| GET | `/v1/auth/account/export` | login | n/a (GET) | auth (+ per-user 5/hour) | no |
| GET | `/v1/auth/oauth/google/start` | any | n/a | auth | no |
| GET | `/v1/auth/oauth/google/callback` | `state` in session | exempt | auth | no |

Statuses every route can additionally return: `403` (CSRF, POST only; `cross-site request` on the card search routes and the account export), `413` (body too large), `422` (request validation), `429` (rate limit, plus the route-specific `429`s), `400` (see the `ValueError` handler below). They are not repeated per route.

## Error format

| Where | Body | Notes |
|-------|------|-------|
| Almost every error | `{"detail": "<message>"}` | Machine-readable ones add `code`. |
| `RequestValidationError` (`422`) | `{"detail": [{"loc": [...], "msg": "...", "type": "..."}]}` | `hardening.validation_error_handler`: only `loc`, `msg` and `type`. FastAPI's default `input` (the submitted value, e.g. a password), `ctx` and `url` are dropped on purpose; never echo input in an error. Tested by `tests/test_web_security_hardening.py` `test_422_does_not_echo_password`. |
| Any `ValueError` raised in a handler (`400`) | `{"detail": "<message>"}` | `create_app` `_value_error_handler`: the message is passed through only when the exception is a `DecklistError` (`decklist.py`; message is caller-safe, e.g. `decklist has 1200 cards, exceeds the 1000-card limit`); every other `ValueError`, including pydantic `ValidationError` (a `ValueError` subclass), becomes `{"detail": "invalid request"}`. |
| `AccountFeatureNotSupported` | `409 {"detail": "...", "shop": "<id>", "feature": "<name>"}` | Handler `_capability_handler` exists, but no HTTP route calls the account features (login/cart are reachable only through the MCP tools), so it is never triggered over HTTP. Kept deliberately; not dead-code-deleted. |
| Unknown path / wrong method | `404 {"detail": "Not Found"}` / `405 {"detail": "Method Not Allowed"}` | Starlette defaults. |
| Unhandled exception | `500 {"detail": "internal error"}` | `hardening.UnhandledErrorMiddleware` (inside `SecurityHeadersMiddleware`, so the security headers are present); only the exception type is logged. After the response has started the exception propagates instead. |

Status code summary across the API:

| Status | Meaning in this API |
|--------|---------------------|
| `400` | Decklist parse/cap error (`DecklistError` text), `invalid request`, bad token (`invalid or expired token`, `invalid checkout session`, `invalid signature`), wrong current password (`invalid current password`) |
| `401` | `authentication required`; `invalid email or password` on login |
| `402` | Plan or quota denial; body has `code` (`plan_required`, `bulk_too_large`, `quota_exceeded`) and a `quota` object |
| `403` | CSRF failure (`csrf token missing` / `mismatch` / `does not match session`), `cross-site request` (`/v1/cards/search`, `/v1/cards/compare`, `/v1/auth/account/export`), `email not verified` (`code: email_unverified`) on checkout |
| `404` | Unknown path |
| `409` | `email already registered`, `password not set`, `subscription already active` (`already_subscribed`), `no billing account` (`no_customer`) |
| `413` | `request too large` |
| `422` | Request validation (shape above), including a card name or `q` over 120 characters on every card route |
| `429` | Rate limit (`Too many requests`), `too many signups`, `too many searches today` (`attempts_exceeded`), `a list search is already running` (`optimize_running`), `too many list searches are running` (no `code`), the login throttle (`Too many requests`), `too many feedback messages today`, `feedback temporarily unavailable`; all carry `Retry-After` except `feedback temporarily unavailable` |
| `500` | Webhook processing failure (`webhook processing failed`, Stripe retries); `internal error` for an unhandled exception |
| `502` | Upstream failure with a generic body: `Autocomplete unavailable`, `Prints unavailable`, `Lookup unavailable`, `billing provider error`, `could not cancel subscription` (`/v1/decklists/check` never answers 502) |
| `503` | `search temporarily unavailable` (quota store down), `billing not configured`, `google oauth not configured`, `signup temporarily unavailable` (mail budget spent) |

## Public and meta routes

### `GET /v1/health`
Reads one row of `users` (`select(User.id).limit(1)`; not `SELECT 1`, which SQLite answers without reading the file) through `app.state.session_factory` inside `asyncio.timeout(HEALTH_DB_TIMEOUT_S)` (2.0 s). `200 {"status": "ok"}` on success; any failure or timeout gives `503 {"status": "unavailable"}` with no error detail (the exception type is logged as `health check failed: <Type>`). It detects an unreachable database, a missing schema (an empty database file) and a corrupt file; it does not detect a full disk or a read-only file system (a read passes). A missing session factory (an app whose lifespan has not run, e.g. a `TestClient` used without `with`) is a failure too, so tests that expect 200 enter the client as a context manager. Unlimited, no auth, no cache header. Use it as the liveness and database probe; the deploy scripts (`deploy/bin/remote-install.sh`, `restore.sh`) call it with `curl -f`, so a 503 counts as not healthy and triggers their retry and rollback, exactly like a refused connection.

### `GET /v1/fx`
`200 {"eur_czk": 24.31}`: CZK per 1 EUR for the website's currency switch (`fx.published_rate_to_czk`: env override, else the cached or live CNB rate, a stale CNB rate included). `null` when only the static default of `fx.STATIC_DEFAULTS` is left; the site then keeps showing CZK. Never an error.

### `?lang=` (e-mails and return pages)
`POST /v1/auth/signup`, `/v1/auth/verify/request`, `/v1/auth/password/forgot`, `/v1/billing/checkout`, `/v1/billing/portal` and `GET /v1/auth/oauth/google/start` accept an optional `?lang=cs|en`. It picks the language of the mail and the version of the website a link or redirect leads to (`web/lang.py`). Anything but `en`, a missing value included, means Czech; it is never a validation error. Nothing is stored on the account: every mail is triggered from a page that knows its language.

### `GET /v1/config`
Public feature flags, never secrets (`app.py` `public_config`):

```json
{
  "beta": false,
  "auth": {"email_password": true, "google": false},
  "feedback": {"enabled": true},
  "billing": {"enabled": false, "provider": null},
  "search": {"free": true, "quota_enabled": false, "max_name_length": 120}
}
```

`beta` = `QuotaSettings.beta_free_premium` (`CZ_MTG_BETA_FREE_PREMIUM`); `auth.google` = a Google OAuth client is configured; `billing.provider` = `"stripe"`, `"dev"` or `null` (the provider's `name`); `search.free` = `not quota.enabled`; `search.max_name_length` = `MAX_NAME_LENGTH` (120). `email_password` and `feedback.enabled` are constants.

### `GET /v1/shops/catalog`
List of `ShopCatalogEntry` (`web/catalog.py`): one per id in `ALL_SHOPS` (21 ids), whether or not the adapter is enabled:

```json
{"shop": "cernyrytir", "label": "Černý rytíř", "country": "CZ", "currency": "CZK", "home_url": "https://cernyrytir.cz", "enabled": true, "notice": null}
```

`enabled` = the shop id is in `svc.aggregator.shop_ids` (adapter instantiated; false for shops removed by `CZ_MTG_DISABLED_SHOPS`, for Cardmarket without credentials and for the shops that are not in the default adapter list). `notice` is `"long_term_unavailable"` for a shop in `catalog.LONG_TERM_UNAVAILABLE` (currently `bazaarofmagic`) while it is not enabled, else `null`; the web shows such a shop greyed out with a tooltip, other disabled shops stay hidden. Enabling the shop (operator) removes the notice. A shop id with no row in `_SHOP_METADATA` is listed with `label = id`, `country = "EU"`, `currency = "EUR"`, `home_url = ""`. Static metadata, not a health signal.

### `GET /v1/shops`
`list[ShopStatus]` from `svc.list_shops()` = `Aggregator.status()`, only for enabled adapters, in adapter order:

```json
{"shop": "najada", "ok": true, "last_error": null, "last_offer_count": 12}
```

The state is the last call of this process (shared by all callers), `last_error` is the exception class name only (no message; `tests/test_web_beta_hardening.py` `test_shops_endpoint_hides_exception_text`). Per-request truth lives in the `shops[]` array of `/v1/cards/compare`.

### `GET /v1/shops/capabilities`
`list[dict]` from `svc.shop_account_capabilities()` with the key `credentials_configured` removed (whether the operator configured shop credentials is not public):

```json
{"shop": "najada", "supports_login": true, "supports_cart": true, "supports_watchlist": false}
```

No HTTP route performs login or cart actions; this is informational. Test: `tests/test_web_security_hardening.py` `test_capabilities_hide_credentials_configured`.

## Card routes

Shared query parameters of `/v1/cards/search` and `/v1/cards/compare`: `name` (required), `edition` (optional), `in_stock_only` (bool, default `true`), `include_non_playable` (bool, default `false`), `shops` and `exclude_shops` (repeated query parameter, values are `ShopId`; an unknown id is `422`). `ShopId` is the `Literal` in `models.py`; the effective set of 21 ids is `ALL_SHOPS`. A shop id that names a disabled (not enabled) shop is accepted and ignored; when nothing is left the result status is `no_shops`.

`models.MAX_NAME_LENGTH` (120) is the single source of the name limit: `/v1/cards/search`, `/compare`, `/lookup`, `/prints` (parameter `name`) and `/autocomplete` (parameter `q`) all use it, and anything longer is `422`. On the four `name` routes (`app.py` `CardName`) whitespace runs become one space and control characters are `422` (`models.clean_name`).

`/v1/cards/search` and `/v1/cards/compare` refuse a request that carries `Sec-Fetch-Site` other than `same-origin` or `none` with `403 {"detail": "cross-site request"}` (`app.py` `_refuse_cross_site`) before any lookup, quota use or shop request. A request without the header (non-browser client, older browser) passes.

| Route | `name` | `edition` | Response |
|-------|--------|-----------|----------|
| `GET /v1/cards/search` | 1-120 chars (`Query(min_length=1, max_length=MAX_NAME_LENGTH)`) | max 120 | `list[Offer]` |
| `GET /v1/cards/compare` | 1-120 chars | max 120 | `CompareResponse` |

Both pass through `CardCompareService.compare_card` (`service.py`); `search` returns only `result.offers` and treats `shops=[]` as "all shops" (`shops or None`), `compare` distinguishes. The query string cannot express an empty list (`?shops=` is a `422`), so the explicit-empty case matters to library callers only.

### `GET /v1/cards/search`
Legacy flat list, sorted by price by the aggregator:

```json
[{"shop": "najada", "card_name": "Lightning Bolt", "edition": "Magic 2011", "set_code": null,
  "condition": "NM", "language": "EN", "foil": false, "price_czk": 18.0, "price_native": null,
  "currency": "CZK", "stock_qty": 4, "stock_exact": true, "url": "https://...", "shop_ref": null,
  "fetched_at": "2026-12-11T10:00:00Z"}]
```

(`Offer` in `models.py`; `condition` is `NM|EX|GD|LP|PL|HP|?`; `price_czk` is rounded to 2 decimals.) No `quota` field: the quota state is only visible through `/v1/quota`. Errors: `403 cross-site request`; `422` (also for a name or edition over 120 characters); `402`/`429`/`503` from the quota gate (below).

### `GET /v1/cards/compare`
`CompareResponse` = `SearchResult` + `quota`:

```json
{
  "query": {"name": "Lightning Bolt", "edition": null, "in_stock_only": true, "include_non_playable": false},
  "requested_name": "lightnig bolt",
  "status": "success",
  "offers": [],
  "shops": [{"shop": "najada", "status": "success", "offer_count": 0, "duration_ms": 18, "error": null}],
  "duration_ms": 20,
  "quota": {"plan": "free", "authenticated": true, "email_verified": true, "limit": 10, "used": 2,
            "remaining": 8, "resets_at": "2026-12-01T23:00:00Z", "shops": ["cernyrytir", "rishada", "mtgspot"], "charged": true}
}
```

`status` is `success|partial|no_results|failed|no_shops`; per-shop `error.code` is `timeout|adapter_error|unavailable` (`models.py` `SearchError`; `unavailable` = circuit breaker). `query.name` is the name sent to shops (the Scryfall-confirmed one when the typed name resolved), `requested_name` the typed one; `query.edition` is always `null` because edition filtering happens after the shop search (`service.compare_card`). `quota` is `null` when the quota is disabled. Full semantics: [`../web-search-contract.md`](../web-search-contract.md).

### `GET /v1/cards/lookup`
Query `name` (1-120, `MAX_NAME_LENGTH`), `exact` (bool, default `false`). Returns `CardInfo` (`scryfall.py`: `name`, `oracle_id`, `set_code`, `set_name`, `collector_number`, `rarity`, `mana_cost`, `type_line`, `oracle_text`, `image_url`, `scryfall_uri`, `layout`, `printed_names`) or JSON `null` when Scryfall has no match (404 from Scryfall). Not quota-charged. While the service is in its Scryfall back-off (`svc.scryfall_backing_off()`) the route answers from the disk cache (`scryfall.exact_cached`) when the typed name is cached and otherwise `502 {"detail": "Lookup unavailable"}`, without calling Scryfall; an `httpx.HTTPError`, `ValueError` or `TimeoutError` from the lookup also gives `502 {"detail": "Lookup unavailable"}` and starts the back-off (`svc.start_scryfall_backoff()`, `SCRYFALL_BACKOFF_S` 45 s).

### `GET /v1/cards/autocomplete`
Query `q`, 2-120 chars (`AUTOCOMPLETE_MIN_LENGTH`, `MAX_NAME_LENGTH`; otherwise `422`). The route strips `q`; if fewer than 2 characters remain it answers `{"suggestions": []}` without calling Scryfall. `200 {"suggestions": ["Lightning Bolt", ...]}` with at most `AUTOCOMPLETE_LIMIT` (10) names; any `httpx.HTTPError` or `ValueError` from Scryfall gives `502 {"detail": "Autocomplete unavailable"}`. Not cached server-side (`ScryfallClient.autocomplete`).

### `GET /v1/cards/prints`
Query `name` (1-120). Strips the name; blank gives `{"prints": []}` without a Scryfall call. `200 {"prints": [CardPrint, ...]}` (`set_code`, `set_name`, `collector_number`, `released_at`, `image_url`, `thumb_url`; newest first, one per set). `httpx.HTTPError`, `ValueError` or `TimeoutError` gives `502 {"detail": "Prints unavailable"}`. A non-empty result is cached on disk for `PRINTS_CACHE_TTL_S` (7 days) by `ScryfallClient`; an empty result (unknown card) is remembered in memory only, never on disk.

### `POST /v1/cards/images`
Body `{"names": [...]}`: 1 to `MAX_IMAGE_NAMES` (100) strings of 1-120 characters after stripping (`web/schemas.py` `CardImagesRequest`, otherwise `422`); case-insensitive duplicates are collapsed. `200 {"images": [{"name", "card", "image_url"}]}` in request order; names without a game card (`is_game_card`) and image are left out. Looks names up with `scryfall.exact_many` (disk cache, then the collection endpoint; no per-name, fuzzy or autocomplete requests) within `IMAGES_TIMEOUT_S` (8 s). In the Scryfall back-off it reads `scryfall.exact_cached` only; a failure or timeout starts the back-off and still answers `200` from the cache. No login, no quota, no database writes; no `Cache-Control` of its own, like `lookup` and `prints`.

## Quota and plans

Authoritative rules: [`../billing.md`](../billing.md). Code: `web/quota.py` `QuotaService`, `web/plans.py`. What a route author needs to know:

- **Plans** (`plans.py`): `anonymous` (2 units/day, shops `cernyrytir`, `bulk_max_cards` 0), `free` (10, `cernyrytir`/`rishada`/`mtgspot`, bulk cap 10), `premium` (100, all shops (`shops=None`), bulk cap 100). Free-tier numbers can be overridden by env, and `CZ_MTG_BETA_FREE_PREMIUM` lifts `free` to Premium numbers (`QuotaSettings.from_env`, `QuotaSettings.effective`). `Plan.daily_decklists` is deprecated and unused.
- **Who is whom** (`QuotaService.resolve`): a session whose user has a verified e-mail is a `user:<id>` subject with plan `free`, or the paid plan from `billing.entitled_plan` (status `active|trialing|past_due` and `now < current_period_end + PERIOD_GRACE` (3 days)). Everyone else, including a logged-in user with an unverified e-mail, is the subject `ip:<hmac of canonical IP>` with plan `anonymous`; then `authenticated` is `true` and `email_verified` `false` if the session has a user. The quota day is the calendar day in `CZ_MTG_QUOTA_TZ`.
- **One unit** = one distinct card (`kind="card"`, key `quota.card_key(canonical name)`: front face of the normalised name, max `MAX_KEY_LENGTH` 160) or one distinct decklist (`kind="decklist"`, key = SHA-256 of the sorted `"<qty> <normalised name>"` lines). Both draw on the same `daily_searches`. A repeat of an already charged key the same day is free (`Reservation.exists`). `search_usage` has a unique constraint on subject/day/kind/key; a parallel duplicate insert becomes a free repeat (`IntegrityError` branch of `charge`).
- **Flow** (`reserve` -> run -> `charge`; `gate` wraps all three for the non-stream routes): `reserve` resolves the caller and reads the used count (no DB writes), then denies in this order: `401` (decklist kind and not logged in) -> `402 plan_required` (plan has `bulk_max_cards == 0`, decklist kind) -> `402 bulk_too_large` (distinct cards > plan cap) -> `402 plan_required` for a fully locked `shops` list (`shop_locked` is reported as `plan_required`) -> `402 quota_exceeded` (used >= limit and not a repeat) -> `429 attempts_exceeded` (only when `attempt=True`). Then the search runs with `effective_shops` (requested shops intersected with the plan's; locked ones silently dropped; `None` = all). `charge` inserts the `SearchUsage` row only if the result is chargeable (card search: at least one offer; decklist: always), the client is still connected (`request.is_disconnected()`), and it is not a repeat; if `used > limit` after the insert (race) the row is deleted and `402 quota_exceeded` is returned. A quota store failure is `503 {"detail": "search temporarily unavailable"}` (fails closed; a charge that fails is refunded best effort via `_refund`).
- **Denial body** (`QuotaService._denied`):

  ```json
  {"detail": "daily search limit reached", "code": "quota_exceeded",
   "quota": {"plan": "anonymous", "authenticated": false, "email_verified": null, "limit": 2, "used": 2,
             "remaining": 0, "resets_at": "2026-12-01T23:00:00Z", "shops": ["cernyrytir"]}}
  ```

  `detail` per code: `plan_required` -> `plan required`, `quota_exceeded` -> `daily search limit reached`, `bulk_too_large` -> `bulk search too large for this plan` (body also has `max_cards`). Note: `_DETAILS["shop_locked"]` is `shop not available on this plan` but the `code` is rewritten to `plan_required`, so the body is `{"detail": "shop not available on this plan", "code": "plan_required", "quota": {...}}`.
- **Attempts cap** (in-memory `DailyCounter`, per process): `reserve(..., attempt=True)` counts one attempt per subject and quota day, charged or not, before any shop is queried. Cap = `CZ_MTG_QUOTA_ATTEMPTS_PER_DAY` (default 300) for verified users, `CZ_MTG_QUOTA_ANON_ATTEMPTS_PER_DAY` (default 20) for IP subjects. Over it: `429 {"detail": "too many searches today", "code": "attempts_exceeded"}` with `Retry-After` until the quota day resets. A `402` denial is decided first and does not count an attempt. `/v1/decklists/check` never counts.
- **One running bulk search per subject** (`RunningGuard`, per process): a second concurrent `optimize` or `optimize/stream` gets `429 {"detail": "a list search is already running", "code": "optimize_running"}` with `Retry-After: 5`; the attempt counted by `reserve` is given back (`DailyCounter.unhit`). A slot not released after `RUN_SLOT_MAX_AGE_S` (900 s) counts as free.
- **Running list searches in total:** at most `MAX_RUNNING_BULK` (3) per process. A caller without a search of their own over that cap gets `429 {"detail": "too many list searches are running"}` with `Retry-After: 15` and no `code`; the attempt is given back.
- **Quota disabled** (`CZ_MTG_QUOTA_ENABLED=false`): the card routes call the service directly (`quota: null`, no DB access); for bulk routes `QuotaService.deny_bulk` still applies: anonymous `401`, unverified `402 plan_required`, nothing is counted, no plan card cap, no attempts cap, no running guard. The production guard refuses this setting.
- The name for a card quota key is resolved **before** the gate (`app.py` `_resolve_for_quota`, `svc.resolve_card`), from the Scryfall cache alone when the caller has no unit or attempt left (`QuotaService.may_lookup`), so an over-limit caller causes no Scryfall request and a free repeat still works; the resolved card is handed to the service so it is resolved once.

### `GET /v1/quota`
`200` with `Cache-Control: no-store`. Quota enabled:

```json
{"plan": "free", "authenticated": true, "email_verified": true, "limit": 10, "used": 2, "remaining": 8,
 "resets_at": "2026-12-01T23:00:00Z", "shops": ["cernyrytir", "rishada", "mtgspot"],
 "decklists": {"limit": 10, "used": 2, "remaining": 8, "max_cards": 10}}
```

`used` counts card and decklist units together; `decklists.limit/used/remaining` mirror the same counter (legacy shape) and are all `0` for a plan with no bulk (`max_cards: 0`). Quota disabled: the caller's real `plan`, `authenticated`, `email_verified` and `resets_at` (formatted `%Y-%m-%dT%H:%M:%SZ`), with `limit`, `remaining`, `shops` `null`, `used` 0 and `decklists: {"limit": null, "used": 0, "remaining": null, "max_cards": null}`. Errors: `503 search temporarily unavailable` (with `no-store`).

### `GET /v1/account/searches`
Query `limit` (default 50, `ge=1, le=200`, else `422`). `401 {"detail": "authentication required"}` without a user session. With the quota disabled: `{"searches": []}`. Otherwise the caller's `SearchUsage` rows, newest first:

```json
{"searches": [{"name": "Lightning Bolt", "kind": "card", "searched_at": "2026-12-11T10:00:00Z"},
              {"name": "Seznam: 12 karet, 60 kusů", "kind": "decklist", "searched_at": "2026-12-10T18:30:00Z"}]}
```

Bulk labels come from `app.py` `_decklist_label` (Czech plurals; distinct cards, then total pieces). Rows older than 90 days are deleted by maintenance (`maintenance.SEARCH_HISTORY_RETENTION_DAYS`). Only rows with `user_id` are listed (verified-user subjects); anonymous IP rows have none.

## Decklist routes

Request body (`web/schemas.py`): `OptimizeDecklistRequest` for optimize and stream, `DecklistCheckRequest` (only `decklist`) for check.

| Field | Type | Default | Limit |
|-------|------|---------|-------|
| `decklist` | string | required | 1 to `MAX_DECKLIST_LENGTH` (100000) characters, else `422` |
| `in_stock_only` | bool | `true` | |
| `include_non_playable` | bool | `false` | |
| `shops` | `list[ShopId]` or null | null | `[]` means all shops for the optimizer (`empty_means_all=True`) |
| `exclude_shops` | `list[ShopId]` or null | null | |
| `strategy` | `"cheapest"` or `"fewest_shops"` | `"cheapest"` | |
| `min_condition` | `NM|EX|GD|LP|PL|HP` or null | null | worse and unknown conditions are ignored |

Parser limits (`decklist.py`): total cards `MAX_TOTAL_CARDS` 1000 (`DecklistError "decklist has N cards, exceeds the 1000-card limit"`), lines longer than `MAX_LINE_LENGTH` 300 after whitespace collapse are reported as `line N: line too long`, and an entry whose name is longer than `MAX_NAME_LENGTH` (120) is reported as `line N: name too long`. These are parse errors of that item only (`unparsed` for check, `parser_errors` for optimize); they never fail the whole list. Distinct cards: `CZ_MTG_MAX_UNIQUE_CARDS` (default 100; message `decklist has N unique cards, exceeds the M-card search limit.`) plus the plan's `bulk_max_cards`. All three bulk routes answer the list-independent denials (`401`, `402 plan_required`, `503`) via `QuotaService.bulk_precheck` **before** the list is parsed.

### `POST /v1/decklists/check`
Verify card names against Scryfall; never charges. Flow (`app.py` `check_decklist`): `bulk_precheck` -> `_unique_entries` (parse and the `CZ_MTG_MAX_UNIQUE_CARDS` cap: `400` on `DecklistError`) -> with quota enabled `reserve(kind="decklist", key=<list key>)` (so `402 quota_exceeded` unless the same list was already searched today; no `cards=` so `bulk_too_large` is not checked; no attempt counted), with quota disabled `deny_bulk` -> name lookups under `CHECK_TIMEOUT_S` (45 s overall; skipped entirely while the service is in its Scryfall back-off). Response `DecklistCheckResponse`:

```json
{"entries": [{"name": "soulring", "count": 5, "status": "suggestion", "card": "Sol Ring", "confident": true}],
 "unparsed": ["line 3: could not parse '(not a card)'"]}
```

`status` is `ok|suggestion|unknown`; `confident` is `null` unless `status` is `suggestion`. Limits in `app.py`: `CHECK_FALLBACK_BUDGET` 25 per-name Scryfall lookups (further misses pass as `ok` with `card` = typed name, unverified), `CHECK_SUGGESTION_BUDGET` 20 Scryfall requests for suggestions, `CHECK_CONFIDENT_RATIO` 0.85 (`_is_confident_suggestion`: legend shorthand `Name,` prefix or similarity >= 0.85). Budget exhausted or `SuggestionUnavailable` gives `ok` unverified, never `unknown`. The route never answers `502`: a Scryfall failure (`httpx.HTTPError`, `ValueError`, `TimeoutError`, including the 45 s timeout) or the back-off makes every name not yet verified `ok` with `card` = the typed name, and a failure starts the service back-off (`svc.start_scryfall_backoff()`). Over-long names are parse errors in `unparsed` (`line N: name too long`) and never reach Scryfall. Full semantics: `../web-search-contract.md`.

### `POST /v1/decklists/optimize`
Runs the optimizer inline in the handler and returns `DecklistOptimization` (`optimizer.py`): `total_cards`, `unique_cards`, `parser_errors`, `strategy`, `picks[]` (`name`, `quantity`, `section`, `allocations[]`, `missing_quantity`, `chosen`, `chosen_total_czk`, `alternatives`, `missing`), `cheapest_split_total_czk`, `cheapest_split_missing`, `consolidated_total_czk` (null in `cheapest` mode), `shopping_plan[]` (groups with `lines[]`), `per_shop_bundles[]`, `shop_status[]`. With the quota enabled it does **not** return a `quota` object (only the stream's `result` event does). Flow: `bulk_precheck` -> `_unique_entries` (parse and unique-card cap, `400` on `DecklistError`; before the quota gate, so a refusal spends no attempt and takes no run slot, like check and stream) -> (quota enabled) `_decklist_quota_key` -> `quota.gate(kind="decklist", chargeable=always, exclusive=True, cards=<distinct count>, empty_means_all=True)`; (quota disabled) run directly. Inside the run, `ValueError` other than `DecklistError`/`ValidationError` is converted to `DecklistError` so cap messages reach the caller. A `DecklistError` is `400 {"detail": "<message>"}`.

Not charged when the run raises. The charge happens after the run; the quota row label is `_decklist_label`.

### `POST /v1/decklists/optimize/stream`
Same body, auth, buckets and quota rules, answered as `application/x-ndjson` (`Cache-Control: no-store`, `X-Accel-Buffering: no`). Pre-run denials are ordinary JSON responses with the usual status (`400`, `401`, `402`, `422`, `429`, `503`) because they are decided before the `StreamingResponse` is built. The pre-run order is the same as on the non-stream route: `bulk_precheck` -> `_unique_entries` (parse **and** `CZ_MTG_MAX_UNIQUE_CARDS` cap, `400`) -> `reserve(..., attempt=True, cards=unique)` (`402`/`429 attempts_exceeded`) -> `acquire_run` (`429 optimize_running`) -> stream. In both routes the unique-cards `400` wins over `402 bulk_too_large`.

Events, one JSON object per line (compact separators, `ensure_ascii=False`):

```json
{"event":"start","total":2,"cards":["Lightning Bolt","Counterspell"]}
{"event":"card","done":1,"total":2,"name":"Lightning Bolt","offers":7}
{"event":"result","data":{"...DecklistOptimization..."},"quota":{"...CompareQuota..."},"charged":true}
```

or, instead of `result`, `{"event":"error","detail":"search failed"}` (optimizer failed; nothing charged), `{"event":"error","code":"quota_exceeded","quota":{...}}` (charge denied with 402 by a parallel request), `{"event":"error","detail":"search temporarily unavailable"}` (quota store failure). `quota` is `null` and `charged` `false` when the quota is disabled. Charging happens just before `result` inside `anyio.CancelScope(shield=True)`; if the client is gone by then the usage row is refunded and nothing is sent; any exception/cancel after the charge refunds it as well. In `finally` the run slot is released and the in-flight search task is cancelled when the client disconnects. The response class is `_SlotReleasingStreamingResponse` (`app.py`): it also releases the run slot when the ASGI call ends without `events()` ever starting (client gone before the first byte), where that `finally` would never run; before this fix such a slot stayed held for `RUN_SLOT_MAX_AGE_S` (900 s). `card` events arrive in completion order. See the contract file for details; tests: `tests/test_web_decklist_stream.py`.

## Billing routes

Code: `web/billing.py` `register_billing_routes`; provider protocol `web/billing_provider.py`; Stripe client `web/stripe_client.py` (`STRIPE_API_BASE`, `STRIPE_API_VERSION`, `REQUEST_TIMEOUT_S` 20 s). The provider is chosen once in `provider_from_env` (see [configuration.md](configuration.md), Billing). With no provider (`billing_enabled=false`) `checkout`, `checkout/confirm`, `portal` and `webhook` answer `503 {"detail": "billing not configured"}`; `plans` and `subscription` still work; `dev/cancel` is registered only when the provider is a `DevBillingProvider`.

| Route | Request | Success | Errors |
|-------|---------|---------|--------|
| `GET /v1/billing/plans` | - | `{"billing_enabled": bool, "tiers": [Tier]}` | - |
| `GET /v1/billing/subscription` | - | `SubscriptionBody` (with `no-store`) | `401` |
| `POST /v1/billing/checkout` | `{"plan": "premium"}` (`CheckoutRequest`, `Literal["premium"]`) | `200 {"url": "<Stripe Checkout URL>"}` | `401`; `403 {"code": "email_unverified"}`; `409 {"code": "already_subscribed"}`; `502 billing provider error`; `503`; `422` for another plan |
| `POST /v1/billing/checkout/confirm` | `{"session_id": "..."}` (must match `^[A-Za-z0-9_]{1,255}$`) | `SubscriptionBody` (`no-store`) | `401`; `400 invalid checkout session` (bad id, other user's session, not found); `502`; `503` |
| `POST /v1/billing/portal` | no body | `200 {"url": "<portal URL>"}` | `401`; `409 {"code": "no_customer"}`; `502`; `503` |
| `POST /v1/billing/webhook` | raw Stripe payload, `Stripe-Signature` header | `200 {"received": true}`; `{"received": true, "duplicate": true}`; `{"received": true, "ignored": true}` | `400 invalid signature`; `500 webhook processing failed` (provider/DB error, Stripe retries); `503` |
| `POST /v1/billing/dev/cancel` | no body | `SubscriptionBody` | `401`; `502` |

`Tier` (from `PLANS` with `QuotaSettings.effective` applied):

```json
{"id": "free", "name": "S účtem", "daily_searches": 10, "daily_decklists": 10, "bulk_max_cards": 10,
 "shops": ["cernyrytir", "rishada", "mtgspot"], "cart": false, "ads": "short", "price_cents": 0,
 "currency": "USD", "interval": null, "purchasable": false}
```

`shops` is `null` for all shops; `interval` is `"month"` for paid tiers; `purchasable` = paid and billing enabled; `daily_decklists` is deprecated (`daily_searches` when the plan allows bulk, else 0).

`SubscriptionBody` (`billing.subscription_body`): `{"plan": "free"|"premium", "status": "<stripe status>"|"none", "current_period_end": "2026-12-31T00:00:00Z"|null, "cancel_at_period_end": bool, "manageable": bool}`; `plan` is the **entitled** plan (`entitled_plan`), not the stored one; `manageable` = billing enabled and the row has a Stripe customer.

Webhook handling (`billing.resolve_event`, `apply_action`, `sync_subscription`): the payload only identifies the subscription; the state is re-fetched from the provider, so duplicates and reordering converge. Events handled: `checkout.session.completed`, `customer.subscription.created|updated|deleted`, `invoice.paid`, `invoice.payment_failed`, `customer.deleted`; any other type or one without a subscription id is `ignored`. Idempotency: `billing_events` row per Stripe event id (`type` truncated to 80 chars); a unique-violation on commit is a `duplicate`. A subscription whose user no longer exists is cancelled at the provider only when it carries our `metadata.user_id` and one of our plans (see `docs/billing.md`). The endpoint is CSRF-exempt and not rate limited; the signature (provider `parse_webhook`, 5 minute tolerance per `docs/billing.md`) is the proof, so the route must read the **raw** bytes (`request.body()`).

Checkout return URLs: `{public_base_url()}/account.html?billing=success&session_id={CHECKOUT_SESSION_ID}` and `{public_base_url()}/pricing.html?billing=cancelled`; portal return `{public_base_url()}/account.html`. `public_base_url()` is `email_verification.public_base_url` (`CZ_MTG_PUBLIC_BASE_URL`, trailing `/` stripped; `create_app` refuses to start when the variable is unset unless `db_settings` or `auth_settings` are injected, so the `http://localhost:8080` fallback in the helper is reachable only in tests). Tests: `tests/test_web_billing.py`, `tests/test_stripe_client.py`.

## Saved lists routes

`web/saved_lists.py` `register_saved_list_routes(app, clock=)`. Table `saved_lists` (`data-model.md` 2.9a). Every route: `401 {"detail": "authentication required"}` without a signed-in session, `403 {"detail": "email not verified", "code": "email_unverified"}` for an unverified user (FastAPI validates the body first, so a malformed body answers `422` even to an unverified caller). The CSRF middleware covers `POST`, `PATCH` and `DELETE` (only safe methods and `CSRF_EXEMPT_PATHS` skip it). Ids are UUID4 text.

- `GET /v1/lists` -> `{"lists": [{id, name, cards, pieces, updated_at}], "max_lists": 20}`, newest `updated_at` first.
- `POST /v1/lists` `{name, text}` -> `201 {id, name, text, cards, pieces, created_at, updated_at}`; `409 {"detail": "list_limit"}` at `MAX_SAVED_LISTS` (20) per user.
- `GET /v1/lists/{id}` -> the same full item.
- `PATCH /v1/lists/{id}` `{name?, text?}` (at least one, else `422`) -> full item with `updated_at` bumped.
- `DELETE /v1/lists/{id}` -> `204`.

A missing id and another user's id both answer `404 {"detail": "not found"}`. Validation (`422`, the sanitized body of `hardening.validation_error_handler`: a `detail` list of `loc`, `msg`, `type`): `name` stripped, 1 to 80 characters, no C0 control characters or DEL and no bidi controls (U+202A to U+202E, U+2066 to U+2069); `text` 1 to `MAX_DECKLIST_LENGTH` and no NUL. After that, `text` goes through `parse_decklist` (in `asyncio.to_thread`): no parsed card -> `422 {"detail": "no_cards"}`; a total over the parser's `MAX_TOTAL_CARDS` (`DecklistError`) -> `422 {"detail": "too_many_cards"}`; more distinct cards than the bulk search accepts (`optimizer._max_unique_cards()`, `CZ_MTG_MAX_UNIQUE_CARDS`, default 100) -> `422 {"detail": "too_many_unique_cards"}` (plan caps below that stay a search-time matter). `cards` = distinct names compared case-insensitively, `pieces` = summed quantity (the bulk search's merge rule); both are computed once when the text is written (`POST`, and `PATCH` when `text` changes) and stored in `saved_lists.cards` / `pieces`; reads never parse. The text is kept exactly as sent. Parser line errors do not block saving. Write flow (`POST`, `PATCH`): a short session verifies the caller (and, for `POST`, answers `409` early when 20 lists exist), it is closed, the text is parsed with no connection held, then under a per-user `asyncio.Lock` (a `WeakValueDictionary`, valid because production runs exactly one web process, like the other in-memory limits) a new session re-loads the `Session` row (must exist with the same `user_id`; a Google take-over deletes the squatter's sessions) and the user (must exist and be verified), otherwise `401`/`403`, re-counts (`409`), writes and commits. A `PATCH` whose list was deleted meanwhile (or `StaleDataError` at commit) answers `404`. Responses are `no-store` through the `/v1/lists` prefix. Tests: `tests/test_web_saved_lists.py`.

## Feedback route

`POST /v1/feedback` (`web/feedback.py` `register_feedback_routes`, `status_code=201`). Body `FeedbackRequest`:

| Field | Type | Limit |
|-------|------|-------|
| `category` | `"bug"|"idea"|"shop"|"other"` | required |
| `message` | string | stripped, 10 to 4000 characters (else `422`) |
| `email` | `EmailStr` or null | max 254; blank string becomes null |
| `page` | string or null | max 300; blank becomes null |
| `website` | string or null | max 1000; honeypot |

Order of checks: honeypot (non-blank `website` returns `201 {"ok": true}` and stores nothing, no counter) -> per-sender cap (`FeedbackSettings.per_sender_per_day`, env `CZ_MTG_FEEDBACK_PER_SENDER_PER_DAY`, default 5, in-memory per UTC day; sender = `user:<id>` or the HMAC subject of the client address) -> `429 {"detail": "too many feedback messages today"}` with `Retry-After` until UTC midnight -> global cap: `MAX_FEEDBACK_PER_DAY` (200) rows created since UTC midnight, else `429 {"detail": "feedback temporarily unavailable"}` (no `Retry-After`). Success: `201 {"ok": true}`; the row is stored in `feedback` (no IP, no user agent). When `CZ_MTG_FEEDBACK_GITHUB_TOKEN` and `CZ_MTG_FEEDBACK_GITHUB_REPO` are both set **and** fewer than `MAX_ISSUES_PER_DAY` (20) rows exist today (`today` is the row count before this insert), a background task opens a GitHub issue (`build_issue`: title `[category] <first 60 chars>`, label `feedback`, message in a fenced code block, no e-mail or user id) and stores its URL; failure is logged by exception class and never fails the request. Test: `tests/test_web_feedback.py`.

## Auth routes

Schemas: `web/auth_schemas.py`. Constants: `PASSWORD_MIN_LENGTH` 8, `PASSWORD_MAX_LENGTH` 1024. `EmailStr` validation failures are `422`. E-mails are lowercased before storage and lookup. Argon2 work runs in a thread pool behind `_PASSWORD_WORK = asyncio.Semaphore(2)` (`_hash_work`), at most two hash/verify operations at once.

| Route | Body | Success | Errors |
|-------|------|---------|--------|
| `GET /v1/auth/csrf` | - | `200 {"csrf_token": "..."}`; creates an anonymous session if there is none; sets both cookies | `429` |
| `GET /v1/auth/whoami` | - | `{"authenticated": bool, "user_id": str|null}` | - |
| `GET /v1/auth/me` | - | `AccountProfile` (`no-store`): `user_id`, `email`, `email_verified`, `has_password`, `google_linked`, `created_at` | `401` (also with `no-store`) |
| `POST /v1/auth/signup` | `{email, password}` | `201 AuthenticatedUser {user_id, email, email_verified}` + cookies; verification mail sent after commit | `409 email already registered`; `429 too many signups` (+`Retry-After` to UTC midnight); `503 signup temporarily unavailable` (mail budget spent); `422` |
| `POST /v1/auth/login` | `{email, password(1..1024)}` | `200 AuthenticatedUser` + fresh cookies | `401 invalid email or password` (same for unknown e-mail, wrong password and a password-less (Google-only) account); `429 Too many requests` + `Retry-After` from the per-e-mail throttle: after 10 wrong passwords for one e-mail within 15 minutes, each client address gets one attempt per 15 minutes for that e-mail; a successful login clears the count |
| `POST /v1/auth/logout` | - | `204`, cookies cleared | never fails on a missing session; bucket `auth` |
| `POST /v1/auth/verify/request` | - | `202 {"sent": true}`; `202 {"sent": false}` when already verified | `401` |
| `POST /v1/auth/verify/confirm` | `{token(1..512)}` | `200 AuthenticatedUser` | `400 invalid or expired token` (one message for unknown, used and expired tokens) |
| `POST /v1/auth/password/forgot` | `{email}` | `202 {"sent": true}` always | `422` |
| `POST /v1/auth/password/reset` | `{token, password(8..1024)}` | `200 {"ok": true}`; does not log in or set cookies | `400 invalid or expired token` |
| `POST /v1/auth/password/change` | `{current_password, new_password(8..1024)}` | `204` | `401`; `409 password not set`; `400 invalid current password` |
| `POST /v1/auth/account/delete` | `{password}` (optional) | `204`, cookies cleared | `401`; `400 invalid current password` (password account with missing/wrong password); `502 could not cancel subscription` |
| `GET /v1/auth/account/export` | - | `200` JSON attachment (shape in `data-model.md` section 2.9) | `401` (no session or anonymous session); `403 cross-site request`; `429 Too many requests` + `Retry-After` beyond 5 exports per user per rolling hour |
| `GET /v1/auth/oauth/google/start` | - | `302` to Google; sets cookies | `503 google oauth not configured` |
| `GET /v1/auth/oauth/google/callback` | query `code`, `state`, `error` | `302` to `<origin of the redirect URI>/`; cookies set | every failure a browser can reach: `303` to `<origin>/auth.html?oauth_error=<reason>` (`cancelled`, `failed`, `link_refused`; table in `auth-and-security.md` section 7.2); `503 google oauth not configured` (JSON, only without Google credentials, where `/start` already refused); a rate-limit `429` is JSON too; bucket `auth` |

Behaviour details worth knowing before changing these routes:

- **Signup**: the order is mail-budget check (`503`), per-IP signup counter hit (`CZ_MTG_SIGNUP_PER_IP_PER_DAY`, default 5 per UTC day, counted **before** the duplicate check so a refused `409` also counts), duplicate check (`409`), user insert, session rotation, token issue, commit, then mail (best effort: a mailer exception is logged by class name, the signup still succeeds). The mail is skipped without error when `AddressMailCap.allow(address)` (5 per rolling 24 h, in memory; no resend cooldown on this path) or `MailBudget.spend()` (`CZ_MTG_MAIL_DAILY_BUDGET`) refuses. The session has full privileges before verification; verification only changes the quota plan (verified -> `free`) and unlocks checkout.
- **Login**: an unknown e-mail or a password-less account still performs one Argon2 verify against `_DUMMY_PASSWORD_HASH` so timing does not reveal registration. A successful login re-hashes when `passwords.needs_rehash`, deletes the caller's old session row and creates a new one in the same transaction.
- **`verify/request`**: throttled calls are indistinguishable from successful ones (`{"sent": true}`, no token, no mail): per user `may_send_verification` (one token per `RESEND_COOLDOWN` 120 s, max `MAX_PER_DAY` 5 per rolling 24 h), the daily mail budget (`MailBudget.available()`, checked **before** the address slot so a refusal never consumes one), and per address `AddressMailCap` (resend cooldown 120 s, 5 per 24 h).
- **`verify/confirm`**: no session needed (the token is the credential); token lifetime `CZ_MTG_EMAIL_VERIFY_TTL_SECONDS` (default 86400), stored as SHA-256 hash only.
- **`password/forgot`**: the handler only schedules a Starlette `BackgroundTask` (`_reset_password_mail_quietly`) and answers `202`; the user lookup, the token checks (`has_recent_token`, `reset_limit_reached`), the mail budget spend, the token issue and commit, and the mail all run after the response, so neither the work nor the response time reveals whether the address exists. The task swallows every error and never logs the address or URL. A user with a live token younger than `password_reset.RESEND_COOLDOWN` (120 s) or with `MAX_PER_DAY` (5) tokens in 24 h, or an exhausted mail budget, gets the same `202` and no mail. Link: `build_reset_url` (`{CZ_MTG_PUBLIC_BASE_URL}/reset?token=...`). Token lifetime `CZ_MTG_PASSWORD_RESET_TTL_SECONDS` (default 3600).
- **`password/reset`**: also marks the e-mail verified, invalidates the user's other reset tokens and deletes **all** their sessions.
- **`password/change`**: deletes all sessions of the user except the current one and invalidates their reset tokens.
- **`account/delete`**: Google-only accounts (no password) need no password. Cancels the live Stripe subscription first (`billing.cancel_before_account_deletion`; a provider failure, or billing not configured while a non-terminal subscription row exists, leaves the account intact with `502`), then `account.delete_user_account` (deletes sessions, tokens, OAuth identities, search usage, saved lists, subscription and the user; feedback rows are kept with `user_id` and `email` cleared). SQLite runs with foreign keys off, so every dependent table is deleted explicitly; add new user-referencing tables to that list.
- **`account/export`** (a request carrying `Sec-Fetch-Site` other than `same-origin` or `none` gets `403 {"detail": "cross-site request"}` before the user budget is counted, because a lax cookie rides along on a cross-site top-level GET; an absent header is allowed; `app.py` `account_export`, content in `web/account_export.py` `build_account_export`; GDPR articles 15 and 20): same auth rule as `/v1/auth/me`. Headers: `Content-Type: application/json`, `Content-Disposition: attachment; filename="cardtutor-export-<YYYY-MM-DD>.json"` (UTC date of `now_fn()`), `Cache-Control: no-store`. Two limits: the per-IP `auth` bucket of `RateLimitMiddleware` (it runs before sessions are loaded, so it cannot know the user) and `rate_limit.UserWindowLimit` (`EXPORTS_PER_HOUR` = 5 per user id, rolling 3600 s, in memory, same 429 body and `Retry-After` rule as the middleware); the user budget is counted after the 401 check and before any database read, so a refused request costs nothing. Tests: `tests/test_web_account_export.py`.
- **OAuth start**: reuses the caller's session or creates an anonymous one, stores a random `state` (`secrets.token_urlsafe(32)`) in `sessions.oauth_state`, extends a reused anonymous session to at least `anon_session_ttl`, and redirects to `google_client.authorization_url`. The browser must come back with the same session cookie.
- **OAuth callback**: refuses (`303` to `/auth.html?oauth_error=<reason>`, no JSON body; `error=access_denied` is `cancelled`, a second Google subject on a password-less account is `link_refused`, everything else `failed`) on `error` param, missing `code`/`state`, a session without `oauth_state`, a state mismatch (`hmac.compare_digest`), a failed code exchange (`OAuthExchangeError`; an ID token without `exp` or `iat` is one), a Google profile with `email_verified` false (never creates, links or logs in), and a verified password-less account that already has a Google identity (a second Google subject is refused, `oauth_google.has_provider_identity`). The stored `state` is cleared **before** it is compared, so a failed attempt burns it. Then: linked identity -> log that user in; else e-mail match: a user with a password (verified or not) or an unverified e-mail is treated as possibly squatted: `email_verified` set, password removed, all sessions, reset and verification tokens and existing OAuth identities of that user deleted, then the Google identity is linked; a verified password-less user just gets the identity; no match -> new verified user without password. The old session row is deleted and a new user session is created; redirect target is `urlsplit(google_settings.redirect_uri)` with the path removed (so it follows `CZ_MTG_OAUTH_GOOGLE_REDIRECT_URI` when that is set, not necessarily `CZ_MTG_PUBLIC_BASE_URL`). Tests: `tests/test_web_oauth_google.py`.
- **Sessions TTL**: `AuthCookieSettings.session_ttl` (default 30 days) for user sessions, `anon_session_ttl` (default 2 h) for anonymous ones; an expired row is deleted (and committed) when presented and by maintenance.

## Gotchas

- Every card route takes names up to `MAX_NAME_LENGTH` (120) and answers `422` above it; keep new routes on that constant.
- Scryfall failures: `lookup`, `autocomplete` and `prints` answer `502` with a fixed `detail`; `/v1/decklists/check` and `/v1/cards/images` fail open (never `502`). A lookup, images or check failure starts the service-wide Scryfall back-off (45 s), after which `lookup` answers `502` immediately.
- A `422` on any route never contains the submitted value; keep it that way when adding validators (do not put user input in a `ValueError` message either: it is replaced by `invalid request` anyway except for `DecklistError`).
- Any new `ValueError` that should reach the client as a message must be a `DecklistError` (or be handled explicitly); otherwise it becomes `400 invalid request`.
- CSRF only fires when a session cookie is present. A new unauthenticated POST route needs no special handling for anonymous curl-like clients, but a browser that has a session cookie must send the header. A new server-to-server or token-bearing POST route must be added to `CSRF_EXEMPT_PATHS` in `web/middleware.py` (and given its own proof).
- Rate-limit buckets are listed by explicit path in `RateLimitMiddleware._classify`; a new route is **unlimited** until added there (and to `META_PATHS` for cheap reads). `HEAD` is not classified at all.
- Rate limiting, the attempts cap, signup and feedback counters, the running guard and the mail budget are all per process and in memory; with several workers each has its own limits.
- `/v1/decklists/check` counts as `check` in the rate limiter but with the optimize limit; it never counts an attempt or a unit.
- `X-Forwarded-For` is trusted only through uvicorn's `forwarded_allow_ips` (`CZ_MTG_TRUSTED_PROXIES`). If the proxy's address is not in that list every visitor shares one IP: one rate-limit bucket and one anonymous quota subject.
- `GET /v1/cards/search` and `/compare` call `svc.resolve_card` (Scryfall) before the quota gate, so denied callers still cost a lookup.
- `last_error` of `/v1/shops` and `ShopStatus` is process-global state, not per request.
- `/v1/auth/oauth/google/callback` is CSRF-exempt (it is in the `auth` rate bucket); its protection is the single-use `state`.
- The unused `AccountFeatureNotSupported` -> `409` handler is never reached over HTTP (account features are MCP-only); do not rely on it as API behaviour.
- The frontend matches some English `detail` strings of this API (error classification, auth error copy, the feedback daily-cap message). Changing a `detail` text needs a change in the web repository too; add a `code` instead where possible.
- `account_delete` answers `502` when a non-terminal subscription row exists and billing is not configured (for example after payments were switched off).
- Signup counts the per-IP attempt before the duplicate-address check (see Auth routes), which limits address probing but also spends an attempt on a typo.
- Bulk lists are charged on every successful run, even when the run found no offers; only single-card searches need at least one offer.

## Changing this safely

- **Add a route**: write it inside `create_app` (or a `register_*_routes(app, ...)` function included from it, as quota/feedback/billing do). Decide: auth (`request.state.session`), CSRF (default on for POST with a session cookie; exempt list in `web/middleware.py`), rate-limit bucket (`web/rate_limit.py` `_classify`/`META_PATHS`), `no-store` (`hardening.NO_STORE_EXACT`/`NO_STORE_PREFIXES` or set the header yourself), quota behaviour (use `quota.gate` for one-shot work, `reserve`/`charge` for streams), and error bodies (`{"detail": ...}`; add `code` for machine-readable cases). Update the table in this document and the README endpoint table. Tests live in `tests/test_web_api.py` (generic), `tests/test_web_compare.py`, `tests/test_web_autocomplete.py`, `tests/test_web_prints.py`, `tests/test_web_quota.py`, `tests/test_web_billing.py`, `tests/test_web_feedback.py`, `tests/test_web_account_security.py`; reuse the `Env` harness in `tests/_web_env.py` (tmp SQLite, mutable clock, `env.user()` returns a logged-in client with the CSRF header preset).
- **Change a rate limit or add a bucket**: `RateLimitSettings` (add the field, `from_env`, validation), `_classify`, `tests/test_web_rate_limit.py`, then [configuration.md](configuration.md) and the README configuration table.
- **Change the quota rules**: `web/quota.py` (`reserve`/`charge`), `web/plans.py`, `docs/billing.md`, `docs/web-search-contract.md`, and the web client contract. Tests: `tests/test_web_quota.py`, `tests/test_web_abuse_limits.py`, `tests/test_web_decklist_stream.py`, `tests/test_web_decklist_check.py`.
- **Change request limits**: body cap `CZ_MTG_MAX_BODY_BYTES` / `hardening.py`; decklist length `schemas.MAX_DECKLIST_LENGTH`; name lengths `app.MAX_NAME_LENGTH` and `models.SearchQuery`. Tests: `tests/test_web_security_hardening.py`, `tests/test_web_beta_hardening.py`.
- **Change auth behaviour**: `web/app.py` routes, `web/auth_schemas.py`, `web/sessions.py`, `web/auth_config.py`. Keep: generic error messages (no enumeration), session rotation on login/signup/OAuth, Argon2 through `_hash_work`. Tests: `tests/test_web_auth_passwords.py`, `tests/test_web_auth_sessions.py`, `tests/test_web_email_verification.py`, `tests/test_web_account_security.py`, `tests/test_web_oauth_google.py`.
- **Add a user-referencing table**: extend `web/account.py` `delete_user_account` and add a migration (`migrations/`, run with `alembic upgrade head`).
