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

Unless `CZ_MTG_STRIPE_SECRET_KEY` is set, the launcher also sets `CZ_MTG_BILLING_DEV_FAKE=true`: a fake billing provider (checkout succeeds instantly, `POST /v1/billing/dev/cancel` ends the fake subscription) so quota tiers can be clicked through locally. The backend refuses the fake unless `CZ_MTG_PUBLIC_BASE_URL` is explicitly set to a loopback host (the launcher sets it; unset is refused). The launcher needs the virtualenv at `<repo>/.venv`, so it does not run from a git worktree that has no `.venv` of its own. Daily search limits are on by default (2 anonymous, 10 verified); set `CZ_MTG_QUOTA_ENABLED=false` to turn them off, or see [`billing.md`](billing.md) for the tiers, Stripe setup and `stripe listen`.

The launcher is for loopback development only. Production should configure its own HTTPS, secure cookies, database and migration workflow.

## Request limits

A process-local sliding window limits each ASGI client host separately: search, compare, lookup, autocomplete and prints share 60 requests per minute; login, signup, email verification, password forgot/reset/change, account deletion, billing checkout/portal, feedback and the account data export (`GET /v1/auth/account/export`, which also allows 5 per user and hour) share 10 (this `auth` bucket also covers logout, the Google sign-in start and callback, and billing checkout confirmation); card images (`POST /v1/cards/images`) allow 30 (`CZ_MTG_RATE_IMAGES_PER_MINUTE`); optimization allows 3 (the list-check route has its own bucket with the same limit, `CZ_MTG_RATE_OPTIMIZE_PER_MINUTE`); a "meta" bucket of 120 covers the cheap reads `GET /v1/quota`, `/v1/auth/me`, `/v1/auth/whoami`, `/v1/account/searches`, `/v1/config`, `/v1/shops`, `/v1/shops/catalog`, `/v1/shops/capabilities`, `/v1/billing/plans` and `/v1/billing/subscription` (`/v1/health` and the Stripe webhook are unlimited). Configure positive integers with `CZ_MTG_RATE_SEARCH_PER_MINUTE`, `CZ_MTG_RATE_AUTH_PER_MINUTE`, `CZ_MTG_RATE_OPTIMIZE_PER_MINUTE`, `CZ_MTG_RATE_META_PER_MINUTE` and `CZ_MTG_RATE_MAX_KEYS` (default 10000). When capacity is full, the least recently used key is evicted, so a new client is never rejected because the table is full. Limits return a generic response and `Retry-After`.

Request bodies larger than `CZ_MTG_MAX_BODY_BYTES` (positive integer, default 524288) are refused with `413 {"detail": "request too large"}` before the handler runs, including chunked bodies that exceed the cap while streaming. Response bodies are not capped. Validation errors (`422`) list only `loc`, `msg` and `type` and never echo the submitted values. An unhandled server error answers `500 {"detail": "internal error"}` with the security headers.

The limiter keys on the ASGI client address. The `cz-mtg-compare-web` entry point (and `scripts/dev_web.py`) lets uvicorn derive that address from `X-Forwarded-For` only when the TCP peer is listed in `CZ_MTG_TRUSTED_PROXIES` (comma-separated IPs or CIDRs, default `127.0.0.1`; use `*` only when the app port is not publicly reachable). uvicorn's own `FORWARDED_ALLOW_IPS` is ignored there. The edge proxy must overwrite, not append to, the client's `X-Forwarded-For` header, otherwise clients choose their own key. Running `uvicorn cz_mtg_compare.web.app:app` directly keeps uvicorn's defaults. These limits are per process, reset on restart, and are neither distributed nor billing credits. Public multi-worker or multi-instance deployments need a shared, durable rate-limiting service and appropriate edge controls.

## Mail delivery

Without SMTP settings the backend logs verification and password-reset links at INFO (dev only). Set `CZ_MTG_SMTP_HOST` and `CZ_MTG_SMTP_FROM` to send real mail with the built-in SMTP mailer; optional `CZ_MTG_SMTP_PORT` (default 587, or 465 when security is `ssl`), `CZ_MTG_SMTP_USER` and `CZ_MTG_SMTP_PASSWORD` (login only when the user is set), and `CZ_MTG_SMTP_SECURITY` = `starttls` (default), `ssl` or `none`. An unknown security value or a non-integer port fails at startup. Links point at `CZ_MTG_PUBLIC_BASE_URL` (`/verify?token=...`, `/reset?token=...`). Password-reset tokens live `CZ_MTG_PASSWORD_RESET_TTL_SECONDS` (default 3600); a user with a live token younger than 120 seconds gets no new mail.
