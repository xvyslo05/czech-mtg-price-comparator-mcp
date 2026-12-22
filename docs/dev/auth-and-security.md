# Authentication, sessions and security controls

How accounts, sessions, CSRF, passwords, e-mail verification, password reset, Google sign-in, account deletion and the abuse and hardening controls of the web API work, and where each rule lives in the code. Quota, plans, billing and feedback are in [`quota-and-plans.md`](quota-and-plans.md); tables and migrations are in [`data-model.md`](data-model.md); how to test all of this is in [`testing.md`](testing.md).

Source files: `src/cz_mtg_compare/web/sessions.py`, `web/auth_config.py`, `web/auth_schemas.py`, `web/middleware.py`, `web/passwords.py`, `web/email_verification.py`, `web/password_reset.py`, `web/mailer.py`, `web/oauth_google.py`, `web/oauth_config.py`, `web/account.py`, `web/rate_limit.py`, `web/client_ip.py`, `web/hardening.py`, `web/startup_guard.py`, `web/main.py`, the auth routes and glue in `web/app.py` (`create_app`), `db/models.py` (`Session`, `User`, token and identity tables).

Verified against commit a039938 and later changes on this branch, on 2026-12-23.

Paths below are relative to `src/cz_mtg_compare/` unless they start with `tests/`, `docs/` or `scripts/`.

## 1. Request pipeline

`web/app.py` `create_app` adds six ASGI middlewares. Starlette makes the last one added the outermost, so a request passes them in this order:

| Order | Middleware | Module | What it does |
|---|---|---|---|
| 1 (outermost) | `SecurityHeadersMiddleware` | `web/hardening.py` | Static security headers on every response, `Cache-Control: no-store` on per-caller routes. |
| 2 | `BodySizeLimitMiddleware` | `web/hardening.py` | `413` above `CZ_MTG_MAX_BODY_BYTES`. |
| 3 | `UnhandledErrorMiddleware` | `web/hardening.py` | An exception no handler took becomes `500 {"detail": "internal error"}` (type logged, never the message); sits inside the headers middleware because Starlette's own 500 handler is outside all user middleware and would skip the security headers. |
| 4 | `RateLimitMiddleware` | `web/rate_limit.py` | Per-IP sliding window, `429` + `Retry-After`. |
| 5 | `SessionLoaderMiddleware` | `web/middleware.py` | Reads the session cookie, loads the row, sets `request.state.session` and `request.state.user_id`. |
| 6 (innermost) | `CSRFMiddleware` | `web/middleware.py` | Double-submit check on state-changing methods when a session cookie is present. |

Consequences: a `413`, `429`, `403` or unhandled-error `500` response also carries the security headers; rate limiting happens before any session DB read; CSRF can read the loaded session. All middlewares are pure ASGI (not `BaseHTTPMiddleware`) on purpose: `BaseHTTPMiddleware` wraps `receive` and swallows `http.disconnect`, which would break `request.is_disconnected()` in the quota gate, and it buffers streaming responses (the NDJSON optimize stream).

Handlers read the caller with `request.state.session` (a detached `Session` row or `None`). The middleware expunges the row, so a handler that wants to change it must reload it (`db.get(Session, session.id)`), as `logout`, `_drop_caller_session` and `oauth_google_start` do.

## 2. Sessions and cookies

### 2.1 Cookies

`web/auth_config.py` `AuthCookieSettings` (a frozen dataclass; `from_env()` is what production uses).

| Cookie | Default name | HttpOnly | Purpose |
|---|---|---|---|
| session | `__Host-cz_session` | yes | Opaque session id (the raw value, never stored). |
| CSRF | `__Host-cz_csrf` | no | The SPA reads it and mirrors it into the `X-CSRF-Token` header. |

- The `__Host-` prefix is added by `AuthCookieSettings.from_env()` only when `secure` is true and `CZ_MTG_COOKIE_DOMAIN` is unset (a `__Host-` cookie must be Secure, `Path=/` and have no `Domain`, otherwise browsers drop it). With `CZ_MTG_COOKIE_SECURE=false` or a cookie domain the names are `cz_session` / `cz_csrf`. `CZ_MTG_SESSION_COOKIE_NAME` and `CZ_MTG_CSRF_COOKIE_NAME` override each name independently. Constructing `AuthCookieSettings(...)` directly (as tests do) never adds the prefix: the dataclass defaults are `cz_session` / `cz_csrf`.
- Attributes set by `web/sessions.py` `attach_cookies`: `Path=/`, `Secure` = `settings.secure` (default true), `SameSite` = `settings.samesite` (default `lax`; `lax`, `strict` or `none`, anything else becomes `lax`), `Domain` = `settings.domain` (default none), `Max-Age` = session TTL (or anonymous TTL, see 2.3). The session cookie is `HttpOnly`; the CSRF cookie is not.
- `clear_cookies` deletes both cookies with the same `secure`, `samesite`, `httponly` and `domain` flags; browsers ignore the deletion of a `__Host-` cookie that is not sent with `Secure` (`tests/test_web_auth_sessions.py` `test_clear_cookies_carries_secure_and_samesite_for_host_cookies`).
- `CZ_MTG_COOKIE_SECURE` is parsed by `_bool_env`: only `1`, `true`, `yes`, `on` (case-insensitive, stripped) are true; any other value, including an empty string, is false.

### 2.2 Session id, storage and lookup

- `sessions.create_session` generates `raw = secrets.token_urlsafe(32)` (43 characters) and stores `Session.id = hash_session_id(raw)` = SHA-256 hex digest (64 characters, fits `String(64)`). The raw value exists only as the transient attribute `session.raw_id` of the returned object and in the cookie. A database dump or backup therefore holds no usable session cookies. Migration `0009` rewrote pre-existing raw ids into digests.
- The `Session.id` column default `_new_session_id` in `db/models.py` is not used by `create_session` (it overwrites `id` with the digest); only code that inserts a `Session` without `create_session` would get a raw token as id. The `csrf_token` column is stored in clear (random `secrets.token_urlsafe(32)` from `_new_csrf_token`).
- `sessions.load_session(db, settings, cookie_value)` hashes the cookie, `db.get(Session, digest)`, returns `None` for a missing row, and for an expired row deletes it, **commits** that delete (the caller's transaction would otherwise roll it back when it exits) and returns `None`, so expired rows do not wait for the daily maintenance.
- `/v1/auth/csrf` and `app.py` `_cookie_value`: an existing session has no raw id any more, so the handler re-sends the cookie value from the request (`request.cookies[auth.session_cookie]`); only freshly created sessions carry `raw_id`.

### 2.3 Lifetimes

| Setting | Env var | Default | Behaviour on bad value |
|---|---|---|---|
| Logged-in session TTL | `CZ_MTG_SESSION_TTL_SECONDS` | 2592000 (30 days, `_DEFAULT_TTL_SECONDS`) | Non-integer or `<= 0` silently falls back to the default. |
| Anonymous (pre-login CSRF) session TTL | `CZ_MTG_ANON_SESSION_TTL_SECONDS` | 7200 (2 hours, `_DEFAULT_ANON_TTL_SECONDS`) | `ValueError` at startup (must be a positive integer). |

- `create_session(db, settings, user_id=None)` uses the anonymous TTL when `user_id is None`, else the session TTL; the cookie `Max-Age` follows (`attach_cookies(..., anonymous=True)` for anonymous sessions).
- The expiry is absolute. `expires_at` is set once at creation; `load_session` never extends it. `GET /v1/auth/csrf` re-sends the cookies (so the browser `Max-Age` restarts) but does not touch `expires_at`. The one exception is `oauth_google_start`, which pushes a reused anonymous session's `expires_at` out to at least `now + anon_session_ttl` so it outlives the Google round trip.
- `last_seen_at`: `sessions.LAST_SEEN_INTERVAL` is 60 seconds; `load_session` writes `last_seen_at` only when the stored value is at least that old (writing on every request would commit a row per call). `SessionLoaderMiddleware` commits right after loading (before `expunge`, otherwise the dirty row would lose the write). If that commit fails (row deleted concurrently, lock timeout) it logs `session touch failed: <ExceptionType>`, rolls back and re-reads the row by hash, so recording `last_seen_at` can never fail a request (`tests/test_web_beta_hardening.py` `test_session_touch_failure_does_not_fail_the_request`, `test_session_touch_failure_rereads_the_row_by_its_hash`, `test_last_seen_is_written_at_most_once_a_minute`).
- Anonymous sessions exist so a pre-login CSRF token has a home. They are created by `GET /v1/auth/csrf` and `GET /v1/auth/oauth/google/start` for cookieless callers. Each such call inserts a row, which is why both routes are rate limited (section 8.1) and why the anonymous TTL is short.

### 2.4 Rotation, logout, revocation

| Event | What happens to sessions | Code |
|---|---|---|
| Signup, login, Google callback | The caller's current session row (if any) is deleted and a fresh session with a new id and new CSRF token is created in the same transaction. A failed login or a duplicate-address signup leaves the caller's session untouched. | `app.py` `_drop_caller_session`, `create_session` |
| Logout (`POST /v1/auth/logout`) | Deletes the current session row, clears both cookies, always `204`, also when there was no session. | `app.py` `logout` |
| Password change | Deletes all sessions of the user except the current one; unused reset tokens are invalidated. | `app.py` `password_change` |
| Password reset | Deletes all sessions of the user. Does not log in. | `app.py` `password_reset` |
| First Google link to an account that had a password or was unverified | Deletes all sessions of that user (see section 7.3). | `app.py` `oauth_google_callback` |
| Account deletion | Deletes all sessions of the user. | `web/account.py` `delete_user_account` |
| Expired session presented | The row is deleted and the delete committed; the request is anonymous. | `sessions.load_session` |
| Maintenance | Deletes `Session` rows with `expires_at < now`, once at startup and every 24 hours. | `web/maintenance.py` `run_maintenance` |

There is no "log out everywhere" endpoint and a plain login does not revoke the user's other sessions.

## 3. CSRF

`web/middleware.py` `CSRFMiddleware` implements a double-submit check, bound to the session row.

**Issuing.** `GET /v1/auth/csrf` (`app.py` `issue_csrf`) returns `{"csrf_token": "<token>"}` and sets both cookies. With no session it first creates an anonymous session; with an existing session it returns that session's `csrf_token`. The SPA calls it before every write (hence its own rate bucket, `csrf`, with the search limit).

**Checking** (`CSRFMiddleware._check`), in this order:

1. Pass when the method is `GET`, `HEAD` or `OPTIONS` (`SAFE_METHODS`) or the path is in `CSRF_EXEMPT_PATHS`.
2. Pass when the request has no session cookie at all (the configured session cookie name is absent from `request.cookies`). Threat model in the class docstring: with no session there is nothing to abuse, the forged request is exactly as unauthenticated as one the attacker could send from their own browser. So `POST /v1/auth/signup`, `login` and `feedback` need no token for a cookieless caller.
3. Otherwise the `X-CSRF-Token` header and the CSRF cookie must both be present and equal (`hmac.compare_digest` on the encoded bytes, so a non-ASCII value is a `403`). Failures are `403 {"detail": "csrf token missing"}` or `{"detail": "csrf token mismatch"}`.
4. When a session row was loaded, the header must also equal `session.csrf_token` (`403 {"detail": "csrf token does not match session"}`). Deleting the session row therefore kills the token immediately, even in a browser that still holds the cookie pair. When the cookie names a session that does not exist (expired or unknown), step 4 is skipped and only the cookie/header equality applies; such a request is anonymous anyway.

**Exempt paths** (`CSRF_EXEMPT_PATHS`, exact string match on `request.url.path`):

| Path | Why exempt |
|---|---|
| `/v1/auth/csrf` | Callers have no token yet. |
| `/v1/auth/verify/confirm` | The emailed token is the bearer proof; the endpoint sets no cookies. |
| `/v1/auth/password/reset` | The emailed token is the bearer proof; the endpoint neither logs in nor sets cookies, so a forged request can only change the forger's own account. |
| `/v1/auth/oauth/google/callback` | A top-level navigation from Google cannot carry the header; the `state` check is the defence. |
| `/v1/billing/webhook` | Stripe calls it server to server; the `Stripe-Signature` HMAC is the proof. |

**No CORS.** There is no `CORSMiddleware` anywhere in `src/` and no CORS header is ever set. The deployment contract is "serve the web files and `/v1` from the same origin" (`docs/production.md`, Reverse proxy), with `SameSite=Lax` cookies and the CSRF header on writes. Cross-origin browser callers are not supported. Not verified: how a cross-origin preflight is answered (the app has no `OPTIONS` handlers; verify with a request from another origin against a running server).

## 4. Passwords

`web/passwords.py` wraps `argon2.PasswordHasher` behind three functions so no other module imports argon2: `hash_password`, `verify_password` (returns `False` for any mismatch or malformed hash, never raises) and `needs_rehash`.

- Algorithm: Argon2id with explicitly pinned parameters (`web/passwords.py`): `TIME_COST = 3`, `MEMORY_COST_KIB = 65536` (64 MiB), `PARALLELISM = 4`, `HASH_LEN = 32`, `SALT_LEN = 16`, passed to `PasswordHasher(...)`. They equal the `argon2-cffi==25.1.0` defaults (`requirements.lock`), pinned so a library upgrade cannot change them silently and so existing hashes stay valid. Changing a constant makes `needs_rehash` true for older hashes.
- Upgrade path: `app.py` `login` calls `needs_rehash(user.password_hash)` after a successful verification and rewrites the hash, so hashes upgrade whenever a pinned constant is raised.
- Off the event loop: every hash and verify call in `app.py` goes through `_hash_work(fn, *args)`: `asyncio.to_thread` guarded by the module-level `_PASSWORD_WORK = asyncio.Semaphore(2)`. Each Argon2 call allocates 64 MiB; the semaphore bounds memory and keeps the default thread pool free for the mailer (`tests/test_web_beta_hardening.py` `test_password_work_runs_at_most_two_at_a_time`). The semaphore is per process and shared by all apps built in that process.
- Constant-ish work for unknown accounts: `_DUMMY_PASSWORD_HASH = hash_password("cz-mtg-compare-dummy-password")` is computed at import time. `login` verifies against it when the email is unknown or the account has no password (Google-only), so those attempts cost the same Argon2 work as a wrong password. Importing `web/app.py` therefore performs one Argon2 hash (`tests/test_web_account_security.py` `test_login_verifies_dummy_hash_for_unknown_email_and_passwordless`).
- Rules (`web/auth_schemas.py`): `PASSWORD_MIN_LENGTH = 8`, `PASSWORD_MAX_LENGTH = 1024` for signup, reset and `new_password`; login and `current_password` only require 1..1024 characters (so a user whose old password was shorter can still log in). Violations are `422`. There is no breach-list check (the comment marks it as a follow-up) and no complexity rule.
- E-mail addresses are `EmailStr` (the `pydantic[email]` extra) and are lowercased before storage and lookup (`payload.email.lower()`), so `Alice@Example.com` and `alice@example.com` are one account.
- Login always answers a wrong email and a wrong password with the same `401 {"detail": "invalid email or password"}`. Login does not require a verified address. There is no account lockout (a known, accepted item, see SEC-15 in section 12); the only brake is the per-IP `auth` rate bucket.

## 5. Auth endpoints

All in `web/app.py` `create_app`; schemas in `web/auth_schemas.py`.

| Endpoint | Success | Errors and notes |
|---|---|---|
| `GET /v1/auth/csrf` | `200 {"csrf_token"}` + cookies | Creates an anonymous session if none. Bucket `csrf`. |
| `GET /v1/auth/whoami` | `200 {"authenticated": bool, "user_id": str or null}` | Never `401`; an anonymous session reads as unauthenticated. Bucket `meta`. |
| `GET /v1/auth/me` | `200 AccountProfile` (`user_id`, `email`, `email_verified`, `has_password`, `google_linked`, `created_at`) | `401 {"detail": "authentication required"}`; `no-store`. Bucket `meta`. |
| `POST /v1/auth/signup` | `201 AuthenticatedUser` + cookies | `409 email already registered`, `429 too many signups` (+`Retry-After`), `503 signup temporarily unavailable` (mail budget). Logs the user in. |
| `POST /v1/auth/login` | `200 AuthenticatedUser` + cookies | `401 invalid email or password`; `429 Too many requests` + `Retry-After` from the per-e-mail throttle (section 8.6). |
| `POST /v1/auth/logout` | `204`, cookies cleared | Never fails. |
| `POST /v1/auth/verify/request` | `202 {"sent": bool}` | `401`. `{"sent": false}` only for an already verified user; throttled calls answer `{"sent": true}` like real ones. |
| `POST /v1/auth/verify/confirm` | `200 AuthenticatedUser` | `400 invalid or expired token`. CSRF-exempt, needs no session, sets no cookies. |
| `GET /v1/auth/oauth/google/start` | `302` to Google + cookies | `503 google oauth not configured`. |
| `GET /v1/auth/oauth/google/callback` | `302` to `<origin>/` + cookies | every failure: `303` to `<origin>/auth.html?oauth_error=<reason>` (section 7.2); `503` (not configured). CSRF-exempt. |
| `POST /v1/auth/password/forgot` | `202 {"sent": true}` always | `422` for a malformed address. |
| `POST /v1/auth/password/reset` | `200 {"ok": true}` | `400 invalid or expired token`, `422` short password (token is kept). CSRF-exempt. |
| `POST /v1/auth/password/change` | `204` | `401`, `409 password not set` (Google-only account), `400 invalid current password`. |
| `POST /v1/auth/account/delete` | `204`, cookies cleared | `401`, `400 invalid current password` (a password account must send it; Google-only accounts need none), `502 could not cancel subscription`. |

Signup order of operations (`signup`): refuse with `503` when the daily mail budget is exhausted (before anything is counted); count the attempt in `signup_counter` (per IP per UTC day, section 8.3; counted **before** the duplicate check, so every attempt counts, which limits probing for registered addresses); check for an existing address (`409`); hash the password; flush the user; drop the caller's session; create the new session; issue the verification token; commit; only then send the mail (so a mail error cannot leave a delivered mail for a user row that does not exist) and only when `mail_cap.allow(email)` (the per-address cap, no resend cooldown on this path) and `mail_budget.spend()` both allow. Mail errors are logged as `verification email delivery failed: <ExceptionType>` and never fail the signup. The new account is usable immediately; e-mail verification is not a login gate, it gates quota tier and billing (see `quota-and-plans.md`).

## 6. E-mail verification and password reset

### 6.1 Tokens

`web/email_verification.py` and `web/password_reset.py` use the same scheme.

- Token: `secrets.token_urlsafe(TOKEN_BYTES)` with `TOKEN_BYTES = 32` (43 URL-safe characters). Only `sha256(token).hexdigest()` is stored (`token_hash`, `String(64)`, unique and indexed), so a database leak yields no live tokens. `password_reset.py` imports `_hash_token` and `TOKEN_BYTES` from `email_verification.py`.
- Single use: `used_at` is set on consumption. Lookup returns `None` for a missing, used or expired token or a deleted user, and the endpoints answer all four identically (`400 invalid or expired token`) so the endpoint cannot be probed.
- Verification `consume_token` marks the row used and sets `user.email_verified = True` (it is not an atomic conditional update; it relies on the transaction). Reset `consume_reset_token` claims the row with a single `UPDATE ... WHERE id = ? AND used_at IS NULL` and checks `rowcount == 1`, so of two concurrent consumers only one wins (`tests/test_web_account_security.py` `test_consume_reset_token_rejects_token_used_between_read_and_update`).
- The plaintext token is only ever in the mail URL: `build_verification_url` = `{CZ_MTG_PUBLIC_BASE_URL}/verify?token=...`, `build_reset_url` = `{CZ_MTG_PUBLIC_BASE_URL}/reset?token=...` (base URL default `http://localhost:8080`, trailing slash stripped). The web server rewrites `/verify` and `/reset` to the auth page (`docs/production.md`); the proxy log must not record the token (same document, Caddyfile).

| Token | TTL env var | Default | Cooldown | Daily cap per user | Other |
|---|---|---|---|---|---|
| Verification | `CZ_MTG_EMAIL_VERIFY_TTL_SECONDS` | 86400 (24 h) | `RESEND_COOLDOWN` = 120 s (`email_verification.py`) | `MAX_PER_DAY` = 5 in a rolling 24 h, every issued token counts | plus `AddressMailCap` per address (6.2) |
| Password reset | `CZ_MTG_PASSWORD_RESET_TTL_SECONDS` | 3600 (1 h) | `RESEND_COOLDOWN` = 120 s (`password_reset.py`, applies when an unused, unexpired token younger than that exists) | `MAX_PER_DAY` = 5 in a rolling 24 h | |

A non-integer or non-positive TTL silently falls back to the default (`token_ttl`, `reset_ttl`); it does not raise.

### 6.2 Send caps

Verification mail (`POST /v1/auth/verify/request`, and the mail sent by signup):

1. `may_send_verification(db, user)`: no token created in the last 120 s and fewer than 5 created in the last 24 h (DB, per user).
2. `AddressMailCap.allow(address, cooldown=120)` (in memory, per process, `app.state.mail_cap`): at most `MAX_PER_DAY` (5) mails per lowercased address per rolling 24 h, and for a resend (`cooldown > 0`) the previous resend must be older than the cooldown (the signup mail does not count as a resend). Keys are HMAC-SHA256 of the lowercased address with a random per-instance key, so no address is stored; up to `max_keys = 10_000` keys, then entries without activity in 24 h are dropped, then the oldest. The check and the record are one synchronous step, so parallel requests cannot both pass (`test_parallel_resends_send_one_mail`). It exists because the DB rules are per user row and are reset when an account is deleted and re-registered (`test_address_cap_survives_account_deletion`). It resets on restart.
3. `MailBudget.spend()` (daily budget, 6.3).

A throttled `verify/request` is indistinguishable from a successful one (`202 {"sent": true}`, no token, no mail). `verify_request` evaluates `may_send_verification` first, then `mail_budget.available()`, then the address cap, and only then `mail_budget.spend()`; the budget is checked before the per-address slot is taken, so a refusal by the budget never consumes an address slot.

Password reset (`POST /v1/auth/password/forgot`): the handler only schedules a Starlette `BackgroundTask` (`app.py` `_reset_password_mail_quietly`) and answers `202 {"sent": true}`. Everything that differs between known and unknown addresses runs in that task after the response: the user lookup, `has_recent_token` and `reset_limit_reached`, `mail_budget.spend()`, `issue_reset_token` plus commit, and the mail itself, so neither the work nor the latency reveals registration. Google-only accounts receive reset mails like any other account (`test_forgot_identical_for_unknown_password_and_google_accounts`); using the link sets a password on them. The task swallows every error and logs only `password reset mail failed: <ExceptionType>` (no address, no URL). The reset path does not use `AddressMailCap`.

### 6.3 Daily mail budget

`web/mailer.py` `MailBudget`: process-wide counter for all verification and reset mails, `limit` from `CZ_MTG_MAIL_DAILY_BUDGET` (default 500; non-integer or `< 1` raises `ValueError` at `create_app`), day boundary in UTC (`clock().astimezone(timezone.utc).date()`), in memory, per worker process, reset on restart. `spend()` is not refunded when delivery later fails. When the budget is exhausted: signup answers `503` (account not created), `verify/request` and `forgot` still answer `202 {"sent": true}` and log `daily mail budget exhausted; ...`.

### 6.4 Effects of confirm and reset

- `verify/confirm` sets `email_verified = true`. Nothing else.
- `password/reset` (after a valid token): new password hash, `email_verified = true` (control of the mailbox is proven), all other unused reset tokens of the user invalidated, all sessions of the user deleted. It does not log the user in and sets no cookies.
- `password/change` (logged in, needs the current password; `409` when the account has no password): new hash, all other sessions deleted, unused reset tokens invalidated.

## 7. Mail delivery and Google sign-in

### 7.1 Mailer

`web/mailer.py`. `Mailer` is a `Protocol` with `send_verification_email(*, to, verification_url, lang)` and `send_password_reset_email(*, to, reset_url, lang)` (`lang` is `"cs"` or `"en"`, from the request's `?lang=`, `web/lang.py`; the texts are `_VERIFICATION_TEXTS` and `_RESET_TEXTS`, the links come from `build_verification_url` and `build_reset_url`); tests pass a recording fake.

| Implementation | Chosen when | Behaviour |
|---|---|---|
| `SmtpMailer` | `mailer_from_env()` finds both `CZ_MTG_SMTP_HOST` and `CZ_MTG_SMTP_FROM` | Plain-text mail through stdlib `smtplib` in a worker thread (`asyncio.to_thread`). The constructor never connects (the module-level `app = create_app()` runs at import). Errors propagate to the caller, which logs the exception type. |
| `LoggingMailer` | otherwise | Logs `to=` and the full URL (with the token) at INFO. Development and CI only; the startup guard refuses it in production (section 11). |

SMTP settings: `CZ_MTG_SMTP_SECURITY` = `starttls` (default), `ssl` or `none` (anything else raises `ValueError` at startup); `CZ_MTG_SMTP_PORT` default 587, or 465 when security is `ssl` (non-integer raises); `CZ_MTG_SMTP_USER` / `CZ_MTG_SMTP_PASSWORD` (login only when the user is set); `_SMTP_TIMEOUT_SECONDS = 15` is passed as the `smtplib` socket timeout (it bounds each blocking socket operation, not the whole send). TLS uses `ssl.create_default_context()` (certificate and hostname verified; the stdlib default for `smtplib` is unverified). `security=none` sends credentials in clear if a user is set and nothing guards against that combination.

Content and header safety: `SmtpMailer._message` builds an `email.message.EmailMessage` and sets `From`, `To`, `Subject` through the mapping API, so a value containing CR or LF raises `ValueError` in the stdlib instead of injecting headers (checked: `EmailMessage()["To"] = "a@b.cz\nBcc: x"` raises). The recipient is a validated `EmailStr` from the user row. Subjects are fixed Czech strings (`Card Tutor – ověření e-mailu`, `Card Tutor – obnovení hesla`); the body is fixed text plus the URL; no user-controlled text is interpolated except the token inside the URL. Neither the body, the URL nor the SMTP password is logged. Without SMTP configured nothing is mailed, the tokens only appear in the log, and a production start is refused.

Other providers (SES, Resend ...) can be passed as `create_app(mailer=...)`; they only have to satisfy the protocol.

### 7.2 Google OAuth flow

**Error contract with the frontend.** A browser that ends a Google sign-in on a failed callback is answered with `303 See Other` and `Location: {origin of CZ_MTG_OAUTH_GOOGLE_REDIRECT_URI}/auth.html?oauth_error=<reason>` (the same origin as the success redirect, `public_base_url` in `create_app`), never a JSON body. The set is fixed; a new reason is a contract change for the frontend.

| `oauth_error` | When |
|---|---|
| `cancelled` | Google sent `error=access_denied` (the user declined or closed the consent screen). |
| `failed` | Every other failure: any other `error=` value, missing `code` or `state`, no session with a stored state (cookie lost, state already used), state mismatch, token exchange or ID token validation failure, Google profile with `email_verified` false, a linked identity whose user is gone. |
| `link_refused` | The Google account cannot be linked: the verified, password-less local account already has a different Google identity. |

Kept as JSON on purpose: `503 google oauth not configured` (no Google credentials: `/start` already refused, so no browser reaches the callback) and the middleware's `429` (answered before the route runs). `tests/test_web_oauth_google.py` pins every reason (`_assert_site`).

Config `web/oauth_config.py` `GoogleOAuthSettings.from_env()`: `CZ_MTG_OAUTH_GOOGLE_CLIENT_ID`, `CZ_MTG_OAUTH_GOOGLE_CLIENT_SECRET` (both needed, `is_configured`), `CZ_MTG_OAUTH_GOOGLE_REDIRECT_URI` (default `{CZ_MTG_PUBLIC_BASE_URL or http://localhost:8080}/v1/auth/oauth/google/callback`, `CALLBACK_PATH`; the `http://localhost:8080` fallback is reachable only when settings are injected, because `create_app` refuses an unset `CZ_MTG_PUBLIC_BASE_URL` otherwise). `create_app` builds `AuthlibGoogleOAuthClient` only when configured (or uses an injected `google_oauth_client`); otherwise the two routes answer `503` and `GET /v1/config` reports `auth.google: false`. The redirect URI must be registered with Google; that registration is not in the repository.

1. `GET /v1/auth/oauth/google/start` (`oauth_google_start`, bucket `auth`; the callback is in the `auth` bucket too): creates an anonymous session (or reuses the caller's; an unknown id recreates), stores `state = secrets.token_urlsafe(32)` (plus the suffix `.en` when called with `?lang=en`, so the callback returns to `/en/`; it is read from the stored state; when none is stored, a repeated callback, the suffix of the query's `state` only picks the language of the error page) in `Session.oauth_state`, extends a reused anonymous session to at least `anon_session_ttl`, commits, then `302` to Google with scope `openid email profile` (`GOOGLE_SCOPE`) and that `state`. No `nonce` and no PKCE parameter is sent (`AuthlibGoogleOAuthClient.authorization_url`). Cookies are re-attached to the redirect.
2. `GET /v1/auth/oauth/google/callback` (`oauth_google_callback`):
   - `303` to the site (reason `cancelled` for `error=access_denied`, otherwise `failed`) when `error` is present, `code` or `state` is missing, or the caller has no session with an `oauth_state` (the session cookie from step 1 must come back; `SameSite=Lax` allows it on this top-level GET, `strict` would break the flow and the guard only forbids `none`).
   - The stored state is cleared and committed first, before `error`, `code`, `state` or the comparison are looked at, so every callback burns it, including `error=` and incomplete ones (replay and brute force protection); the comparison is `hmac.compare_digest`.
   - `exchange_code` posts the code to `GOOGLE_TOKEN_URL`, then validates the `id_token`: signature against Google's JWKS, `RS256` only, `aud` must equal our client id, `iss` must be one of `GOOGLE_ISSUERS`; `exp` and `iat` must be present (`essential` in the `JWTClaimsRegistry` built in `AuthlibGoogleOAuthClient.__init__`, because `joserfc` does not check an absent claim unless it is essential), and expiry and not-before values are validated with leeway 0. Any failure is `OAuthExchangeError`, turned into the generic `failed` redirect. An `IntegrityError` while creating the user, linking the identity or committing (two callbacks racing on `uq_users_email`) is rolled back and also answers `failed` (`_settle` in `create_app`) (Google's error text never reaches the response).
   - JWKS cache (`AuthlibGoogleOAuthClient._validate_id_token`): keys are cached for `JWKS_TTL_SECONDS = 3600` (monotonic clock); a token whose `kid` is not in the cached set triggers one refetch; a fetch failure is `OAuthExchangeError`; the fetch timeout is 10 s (`tests/test_web_security_hardening.py` `test_jwks_cached_for_an_hour_then_refetched`, `test_unknown_kid_refetches_once_per_validation`).
   - A profile with `email_verified` false never creates, links or logs in (`failed` redirect).
3. Linking and account rules, in order (all in one transaction):
   1. An `OAuthIdentity` with `provider="google"` and the same `provider_user_id` (Google's `sub`) exists: log in its user (no e-mail comparison; the identity row is the key).
   2. Else look the user up by the Google e-mail (lowercased):
      - no user: create one with `email_verified=True`, `password_hash=None`;
      - user exists with a password, or not yet verified: take-over cleanup (7.3);
      - user exists, verified, no password: just link, unless that user already holds a Google identity (`oauth_google.has_provider_identity`): then the `link_refused` redirect (a second Google subject must not take the account over; one identity per provider and user).
   3. Insert the `OAuthIdentity` (`email` = snapshot of the Google address).
   4. Rotate the session (delete the old row, create a new one for the user) and `302` to `{origin of the redirect URI}/` with both cookies. The final redirect origin is derived from `CZ_MTG_OAUTH_GOOGLE_REDIRECT_URI` (default derived from `CZ_MTG_PUBLIC_BASE_URL`), not read from `CZ_MTG_PUBLIC_BASE_URL` directly.

### 7.3 Take-over cleanup (SEC-8)

If the Google address already belongs to an account that has a password (verified or not) or is unverified, whoever registered it may not own the mailbox, and a squatter's password must not survive the real owner's Google login. The callback therefore sets `email_verified=True`, sets `password_hash=None`, deletes all sessions of the user, invalidates unused password-reset and verification tokens, and deletes every `OAuthIdentity` of that user, before linking the new identity. Only when the account was unverified (a possible squatter), the previous holder's `search_usage` rows are also deleted and their `feedback` rows detached (`user_id` and `email` set to NULL, like `delete_user_account`), so the real owner does not inherit that history; a verified account already proved the mailbox, so its history is the owner's and stays (`test_verified_password_account_keeps_history_when_google_is_linked`, `test_takeover_detaches_feedback_and_deletes_search_history`). The subscription row is deliberately left: an unverified account cannot check out, and a verified one keeps its billing relationship. Guarded by `tests/test_web_oauth_google.py` `test_callback_link_evicts_pre_registered_password_and_sessions`, `test_callback_link_invalidates_outstanding_tokens`, `test_takeover_removes_foreign_google_identity_and_sessions`, `test_linking_a_verified_account_clears_password_and_sessions`.

A verified, password-less account that already has a Google identity with a different `sub` is refused with the `link_refused` redirect by the `has_provider_identity` check (it would otherwise hit `uq_oauth_identities_provider_user` on insert). The check runs after the take-over cleanup, which already deleted every identity of a squatted account, so it only fires for the verified password-less case.

## 8. Abuse controls

### 8.1 Rate limiter

`web/rate_limit.py` `RateLimitMiddleware`: per process, in memory, sliding window of 60 seconds, one `deque` of timestamps per key. The key is `(category, canonical_ip(client address))` where the address is `scope["client"][0]` (`"unknown"` when absent) and `canonical_ip` (`web/quota.py`) maps IPv6 to its `/64` network, IPv4-mapped IPv6 to the IPv4 address, and leaves unparsable strings as they are, so one IPv6 customer cannot mint unlimited keys. Forwarding headers are never read here (see 8.2).

Buckets (`RateLimitMiddleware._classify`; defaults are `RateLimitSettings` field defaults, env vars are read in `from_env`; every value must be a positive integer or startup raises):

| Bucket | Limit per minute | Env var | Matches (path after stripping trailing `/`) |
|---|---|---|---|
| `search` | 60 | `CZ_MTG_RATE_SEARCH_PER_MINUTE` | `GET /v1/cards/search`, `/compare`, `/lookup`, `/autocomplete`, `/prints` |
| `csrf` | 60 (the search limit, own bucket) | same | `GET /v1/auth/csrf` |
| `check` | 3 (`optimize_per_minute`) | `CZ_MTG_RATE_OPTIMIZE_PER_MINUTE` | `POST /v1/decklists/check` (own bucket) |
| `images` | 30 | `CZ_MTG_RATE_IMAGES_PER_MINUTE` | `POST /v1/cards/images` (own bucket, up to 100 names per request) |
| `optimize` | 3 | same | `POST /v1/decklists/optimize`, `/optimize/stream` (shared) |
| `auth` | 10 | `CZ_MTG_RATE_AUTH_PER_MINUTE` | `GET /v1/auth/oauth/google/start`; `GET /v1/auth/oauth/google/callback`; `POST` `/v1/auth/login`, `/logout`, `/signup`, `/verify/request`, `/verify/confirm`, `/password/forgot`, `/password/reset`, `/password/change`, `/account/delete`, `/v1/billing/checkout`, `/v1/billing/checkout/confirm`, `/v1/billing/portal`, `/v1/feedback`; `GET /v1/auth/account/export` (one shared bucket) |
| `lists` | 10 | `CZ_MTG_RATE_LISTS_PER_MINUTE` | `POST /v1/lists`, `PATCH /v1/lists/{id}`: each parses a text of up to 100 000 characters (about 0.4 s of CPU in a worker thread), so they are throttled harder than the cheap reads |
| `meta` | 120 | `CZ_MTG_RATE_META_PER_MINUTE` | `GET` and `DELETE` of `/v1/lists` and `/v1/lists/{id}` (cheap indexed queries); `GET` of the paths in `META_PATHS`: `/v1/quota`, `/v1/auth/me`, `/v1/auth/whoami`, `/v1/account/searches`, `/v1/config`, `/v1/fx`, `/v1/shops`, `/v1/shops/catalog`, `/v1/shops/capabilities`, `/v1/billing/plans`, `/v1/billing/subscription` |

Not limited: `/v1/health`, `POST /v1/billing/webhook` (Stripe signs it and retries failures), `POST /v1/billing/dev/cancel`, any other path, and any method not listed (a `GET` to a `POST`-only path is not counted; a path no rule names, such as an unknown one, is unclassified and unlimited). The limiter runs before the body is read, so a chunked body is counted by `BodySizeLimitMiddleware` only after the request has already used its rate-limit slot.

- Per-user limit: `rate_limit.UserWindowLimit` (same sliding-window bookkeeping, key is a user id, window in seconds) backs `GET /v1/auth/account/export`: 5 per user per rolling hour (`app.EXPORTS_PER_HOUR`), in memory per process. The middleware cannot do this itself: it runs before the session is loaded and is keyed by address.
- Over the limit: `429 {"detail": "Too many requests"}` with `Retry-After` = `max(1, ceil(oldest + 60 - now))`. The request does not reach the app and is not recorded.
- Table size: `CZ_MTG_RATE_MAX_KEYS` (default 10000). When a new key arrives and the table is full, expired keys (newest timestamp older than 60 s) are removed first, then the least recently used key is evicted (`OrderedDict.popitem(last=False)`; a hit moves the key to the end), so a flood of new keys never locks out a new client (`tests/test_web_rate_limit.py` `test_key_capacity_evicts_least_recently_used_key`).
- Per process: with several workers each has its own counters. Production runs one process (`docs/production.md`); a multi-instance deployment needs a shared limiter, which does not exist.

### 8.2 Client address and trusted proxies

`web/client_ip.py` `client_ip(request)` returns `request.client.host` (or `"unknown"`). The rewrite of that host from `X-Forwarded-For` is done by uvicorn, configured in `web/main.py` `main`: `proxy_headers=True`, `forwarded_allow_ips=os.environ.get("CZ_MTG_TRUSTED_PROXIES", "127.0.0.1")`, `server_header=False`. uvicorn replaces the client address only when the TCP peer is in that list (comma-separated IPs or CIDRs; uvicorn's own `FORWARDED_ALLOW_IPS` is ignored by this entry point, `tests/test_web_client_ip.py` `test_web_entry_point_passes_trusted_proxies`). So the quota, the rate limiter, the signup counter and the feedback counter all see the real client only when the proxy peer address matches. Running `uvicorn cz_mtg_compare.web.app:app` directly uses uvicorn's defaults instead (and does not hide the `Server` header). `scripts/dev_web.py` goes through `main`.

Misconfiguration modes: a proxy that connects from an address not in the list makes all visitors share the proxy's address (one quota subject, one rate bucket); a proxy that appends to instead of overwriting a client-sent `X-Forwarded-For` lets clients choose their own key; `*` or a `/0` network trusts every peer (the production guard refuses it). `docs/production.md` requires the proxy to dial `127.0.0.1` (not `localhost`, which may resolve to `::1`).

### 8.3 Daily counters, in memory

All are `web/quota.py` `DailyCounter` instances (per process, reset on restart; bounded by `MAX_COUNTER_SUBJECTS = 100_000` keys with the oldest dropped first; the whole counter clears when a call arrives with a new day; `unhit` gives one event back).

| Counter | Key | Limit | Env var / constant | Day | Over the limit |
|---|---|---|---|---|---|
| Signups per IP | `quota.ip_subject(request)` (`ip:` + 32 hex chars of HMAC-SHA256 of the canonical IP with `CZ_MTG_QUOTA_HASH_SECRET`) | 5 | `CZ_MTG_SIGNUP_PER_IP_PER_DAY` (`app.py` `signup_per_ip`) | UTC | `429 too many signups`, `Retry-After` to the next UTC midnight. Every attempt counts, including one refused with `409`. |
| Feedback per sender | `user:<id>` or the IP subject | 5 | `CZ_MTG_FEEDBACK_PER_SENDER_PER_DAY` | UTC | `429` (see `quota-and-plans.md`). |
| Search attempts | quota subject | 20 anonymous, 300 accounts | `CZ_MTG_QUOTA_ANON_ATTEMPTS_PER_DAY`, `CZ_MTG_QUOTA_ATTEMPTS_PER_DAY` | quota day | `429 attempts_exceeded` (see `quota-and-plans.md`). |

Other limits listed here for completeness: password reset 5 per account per rolling 24 h and verification mail caps (section 6), mail budget 500 per UTC day (6.3), `RunningGuard` one running bulk search per subject and 3 in total (`quota-and-plans.md`).

### 8.4 Body size and validation errors

`web/hardening.py`:

- `BodySizeLimitMiddleware(max_bytes)`: `max_bytes` from `CZ_MTG_MAX_BODY_BYTES` (`DEFAULT_MAX_BODY_BYTES = 524288`; non-integer or `< 1` raises at startup). `413 {"detail": "request too large"}` immediately when `Content-Length` exceeds it; otherwise a counting wrapper around `receive` raises `_BodyTooLarge` (an `HTTPException`, so FastAPI's body reader re-raises it instead of turning it into a `400`) while a chunked body streams in. If the response has already started the exception propagates. Response bodies are not capped.
- `validation_error_handler` (registered for `RequestValidationError`): `422` with only `loc`, `msg`, `type` per error. FastAPI's default also returns `input` (the submitted value, e.g. a password), `ctx` and `url`.
- `hardening.UnhandledErrorMiddleware`: an exception that no handler took becomes `500 {"detail": "internal error"}` (`ClientDisconnect` is re-raised; after `http.response.start` the exception propagates). It is added inside `SecurityHeadersMiddleware` so the response has the security headers.
- `app.py` `_value_error_handler`: any `ValueError` that reaches the framework becomes `400 {"detail": "invalid request"}`, except `DecklistError` (the parser's user-facing exception, a `ValueError` subclass in `decklist.py`) whose message is returned. pydantic's `ValidationError` is a `ValueError` too, so it is generic. Handlers that want a message shown must raise `DecklistError` (see `app.py` `_unique_entries`, `optimize_decklist`).

### 8.5 Housekeeping of abusable data

`web/maintenance.py` `run_maintenance` (startup, then every `MAINTENANCE_INTERVAL_S` = 86400 s): deletes sessions past `expires_at`, used or expired verification and reset tokens older than `TOKEN_RETENTION_DAYS` = 7, and accounts that are still unverified `UNVERIFIED_ACCOUNT_RETENTION_DAYS` = 7 days after creation and have no `OAuthIdentity` (via `delete_user_account`). The full retention table is in `data-model.md`.

### 8.6 Login throttle

After `LOGIN_FAILURES_PER_ACCOUNT` (10) wrong passwords for one e-mail within `LOGIN_WINDOW_S` (900 s), from anywhere, each client address gets one attempt per window for that e-mail, so the owner is slowed and never locked out (`app.py` `login`, keyed by the lowercased e-mail and `quota.ip_subject`). The refusal is `429 {"detail": "Too many requests"}` with `Retry-After`, decided before any database read or password work. Unknown e-mails behave the same, and a successful login (for that address also its used attempt) or a password reset clears the count. Both windows are `rate_limit.UserWindowLimit` (`full`, `hit`, `forget`), per process and bounded to 10000 keys. It sits on top of the per-address `auth` bucket (8.1).

## 9. Account deletion

`POST /v1/auth/account/delete` (`app.py` `account_delete`) then `web/account.py` `delete_user_account(db, user)`.

Endpoint order: `401` without a user session; for an account with a password, the password is required (`400 invalid current password` if missing or wrong; Google-only accounts skip this); `cancel_before_account_deletion` (`web/billing.py`): when the user has a Stripe subscription id and a non-terminal status, cancel it at the provider immediately (no refund), and if that fails, or billing is not configured while a live-looking subscription row exists, answer `502 {"detail": "could not cancel subscription"}` and keep the account (`tests/test_web_billing.py` `test_account_deletion_aborts_when_cancel_fails`, `test_account_deletion_with_billing_disabled_and_live_subscription`). Then `delete_user_account`, commit, `204`, cookies cleared.

What `delete_user_account` removes, children first, one `DELETE ... WHERE user_id = ?` per table: `Session`, `EmailVerificationToken`, `PasswordResetToken`, `OAuthIdentity`, `SearchUsage`, `SavedList`, `Subscription`; then the `User`. It is explicit because SQLite runs without `PRAGMA foreign_keys` here, so `ondelete="CASCADE"` only fires on Postgres. It flushes but does not commit (the caller owns the transaction).

Kept afterwards:

- `Feedback` rows: the message stays, `user_id` and `email` are set to `NULL` (`UPDATE`, because the `SET NULL` foreign key is not enforced on SQLite either). `tests/test_web_feedback.py` `test_account_deletion_anonymizes_feedback`.
- Anonymous quota rows (`subject` like `ip:...`) are not tied to the account and expire by the maintenance rule.
- The Stripe customer record stays at the provider (kept for accounting; `docs/billing.md`).
- `BillingEvent` rows (the webhook ledger) are never user-linked and are not deleted.
- The in-memory `AddressMailCap` and the daily counters are not cleared, which is the point of the address cap.

The same address can register again afterwards (`tests/test_web_account_security.py` `test_delete_account_removes_all_rows_and_other_sessions`).

## 10. Hardening summary

| Control | Where | Notes |
|---|---|---|
| `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin` | `web/hardening.py` `SECURITY_HEADERS`, `SecurityHeadersMiddleware` | On every HTTP response, including `413`, `429`, `403` and the `500` of `UnhandledErrorMiddleware`. No CSP and no HSTS from the backend: those are set at the proxy (Caddyfile in `docs/production.md`). |
| `Cache-Control: no-store` | same, `NO_STORE_EXACT` (`/v1/cards/compare`, `/v1/cards/search`, `/v1/quota`) and `NO_STORE_PREFIXES` (`/v1/auth/`, `/v1/account/`, `/v1/decklists/`, `/v1/billing/`, `/v1/feedback`, `/v1/config`) | Only when the route set no `Cache-Control` itself (`test_route_set_cache_control_is_kept`). Includes error responses such as the `503 billing not configured`. Not applied to `/v1/cards/lookup`, `/autocomplete`, `/prints`, `/v1/shops*`, `/v1/health`. |
| No `Server` header | `web/main.py` `uvicorn.run(server_header=False)` | Only through the `cz-mtg-compare-web` entry point (and `scripts/dev_web.py`). |
| No API docs in production | `app.py` `create_app`: `docs_url`, `redoc_url`, `openapi_url` set to `None` when `is_production()` | `tests/test_web_security_hardening.py` `test_docs_disabled_in_production_only`. |
| No `input` in `422` | `validation_error_handler` | Section 8.4. |
| Generic `400` for stray `ValueError` | `_value_error_handler` | Section 8.4. |
| Generic `500` for an unhandled exception | `hardening.UnhandledErrorMiddleware` | `{"detail": "internal error"}`, only the exception type is logged, security headers present (section 1). |
| Shop credential flag hidden | `app.py` `shop_capabilities` drops `credentials_configured` | Whether the operator configured shop accounts is not public. |
| Cross-site refusal | `app.py` `_refuse_cross_site` | `403` on `/v1/cards/search`, `/v1/cards/compare` and the account export when `Sec-Fetch-Site` names another site. Not global: the OAuth callback is a cross-site navigation by design. |
| No application access log | `web/main.py` `uvicorn.run(access_log=False)` | Query strings stay out of the journal; the proxy logs requests. |
| Startup guard | `web/startup_guard.py` | Section 11. |
| Secret hygiene | `CZ_MTG_DATABASE_ECHO=true` is refused in production because it logs session ids; `LoggingMailer` is refused in production because it logs tokens. | Failure logs use exception type names, not messages (`log.warning("... %s", type(exc).__name__)`). |

## 11. Startup guard

`web/startup_guard.py`. Production means `CZ_MTG_PUBLIC_BASE_URL` names a non-loopback host (`is_production()`; loopback hosts are `billing.LOOPBACK_HOSTS`: `localhost`, `127.0.0.1`, `::1`). A set value that is not an http(s) URL with a host (for example `cardtutor.example` with no scheme) raises `RuntimeError` instead of counting as development. `create_app` also raises when the variable is unset or blank unless `db_settings` or `auth_settings` are injected (the guard keys off this variable, so a missing value must not silently disable it), and `web/main.py` does the same before starting uvicorn.

`check_production_config(...)` raises one `RuntimeError` naming every problem. It checks only settings read from the environment: injected `db_settings`, `mailer`, `quota_settings`, `auth_settings` objects are the caller's responsibility and are not checked. The list (all must hold in production): database URL set and not in-memory (`is_in_memory_database`: empty path, `:memory:` or `mode=memory`); SMTP configured (not `LoggingMailer`); `CZ_MTG_QUOTA_HASH_SECRET` set while quota is enabled; `CZ_MTG_COOKIE_SECURE` not false; `CZ_MTG_QUOTA_ENABLED` not false; none of `CZ_MTG_<SHOP>_USER` / `_PASS` / `_PASSWORD` (for every id in `models.ALL_SHOPS`) or `MKM_APP_TOKEN`, `MKM_APP_SECRET`, `MKM_ACCESS_TOKEN`, `MKM_ACCESS_TOKEN_SECRET` set (public searches would use the operator's shop accounts); `CZ_MTG_PUBLIC_BASE_URL` is `https`; `CZ_MTG_TRUSTED_PROXIES` has no entry that trusts every peer (`*` or a prefix-length-0 network such as `0.0.0.0/0`, `::/0`); `CZ_MTG_COOKIE_SAMESITE` is not `none`; `CZ_MTG_DATABASE_ECHO` is not true. The operator checklist is `docs/production.md`; this document does not repeat it.

Not enforced by the guard although `docs/production.md` says they must stay unset: the Stripe variables while payments are off. `CZ_MTG_BILLING_DEV_FAKE` is refused separately by `billing.provider_from_env` (section 5.2 of `quota-and-plans.md`).

## 12. Security review findings SEC-1 to SEC-15

The pre-launch security review (round 3 of the exploratory QA) numbered its findings SEC-1 to SEC-15. Where the fix lives and what guards it:

| ID | Finding (short) | Fix in code | Guarding tests |
|---|---|---|---|
| SEC-1 | Cubic backtracking in the decklist line regex; parsing ran before the login check | `decklist.py` `parse_decklist` collapses whitespace, `MAX_LINE_LENGTH` = 300 (longer lines are reported, not matched); `web/schemas.py` `MAX_DECKLIST_LENGTH` = 100000; `web/quota.py` `QuotaService.bulk_precheck` answers `401`/`402` before the list is parsed (called first in `check_decklist`, `optimize_decklist`, `optimize_decklist_stream` in `web/app.py`) | `tests/test_decklist_names_security.py` (`test_whitespace_run_is_fast`, `test_huge_line_is_fast_and_reported`, `test_line_limit_applies_after_collapsing`); `tests/test_web_decklist_check.py` `test_anonymous_denied_before_parsing`; `tests/test_web_beta_hardening.py` `test_overlong_decklist_is_422` |
| SEC-2 | No request body cap; `422` echoed the body including passwords | `hardening.BodySizeLimitMiddleware`, `hardening.validation_error_handler`; proxy `request_body` limit in `docs/production.md` | `tests/test_web_security_hardening.py` `test_body_cap_content_length_rejected_before_reading`, `test_body_cap_chunked_rejected_while_streaming`, `test_app_rejects_oversized_body_with_413_and_headers`, `test_422_does_not_echo_password` |
| SEC-3 | Searches without results and repeats were never charged, so an anonymous caller could hammer the shops | `QuotaService.reserve(attempt=True)` with `DailyCounter` (settings `anon_attempts_per_day`, `attempts_per_day`); `RunningGuard` for one running bulk search | `tests/test_web_abuse_limits.py` (sections SEC-3a, SEC-3b) |
| SEC-4 | Signup and reset mails had no daily or global cap | `mailer.MailBudget`, `email_verification.AddressMailCap`, `app.py` `signup_counter`, `password_reset.MAX_PER_DAY`, `maintenance.run_maintenance` (unverified accounts after 7 days) | `tests/test_web_abuse_limits.py` `test_mail_budget_blocks_signup_and_silences_resets`, `test_signup_per_ip_cap`, `test_signup_cap_holds_for_concurrent_signups_and_counts_duplicates`, `test_password_reset_mails_capped_per_account`, `test_maintenance_purges_stale_unverified_accounts`; `tests/test_web_email_verification.py` `test_address_cap_survives_account_deletion` |
| SEC-5 | No security headers; tokens of `/verify` and `/reset` could reach proxy logs | `hardening.SecurityHeadersMiddleware`; Caddyfile (HSTS, CSP, token and `Referer` removed from logs) in `docs/production.md` | `tests/test_web_security_hardening.py` `test_security_headers_and_cache_control_rules`, `test_route_set_cache_control_is_kept`, `test_full_app_sets_headers_on_health_and_errors`, `test_security_headers_do_not_buffer_streams` |
| SEC-6 | An unresolved name returned a whole family of cards for one unit | `name_match.unresolved_offer_matches` applied in `service.py` for names Scryfall did not resolve | `tests/test_service_edition_filter.py` `test_unresolved_name_filters_offers_to_typed_name`, `test_unresolved_exact_name_still_returns_its_offers` |
| SEC-7 | Anonymous sessions lived 30 days; a full limiter table refused new visitors | `AuthCookieSettings.anon_session_ttl` (2 h), `create_session`; `RateLimitMiddleware` evicts the least recently used key | `tests/test_web_abuse_limits.py` `test_anonymous_session_ttl_and_cookie_max_age`, `test_anon_ttl_env`; `tests/test_web_rate_limit.py` `test_key_capacity_evicts_least_recently_used_key` |
| SEC-8 | A squatted account's password survived the owner's first Google login | `app.py` `oauth_google_callback` take-over branch (section 7.3) | `tests/test_web_oauth_google.py` (four tests listed in 7.3) |
| SEC-9 | Shop-supplied links were fetched without a host check | `http_client.is_same_site` (https only, host equals the allowed host or is a subdomain, leading `www.` ignored); `follow_redirects=False` in `adapters/blacklotus.py` and `adapters/bazaargames.py`; since the review fixes also `aggregator._sanitize_offers`, which drops every offer whose `url` is not https on the adapter's `base_url` host or a subdomain | `tests/test_blacklotus_adapter.py` `test_off_site_href_is_not_fetched_and_offer_keeps_shop_url`; `tests/test_bazaargames_adapter.py` `test_off_site_href_keeps_shop_url_and_is_never_fetched` |
| SEC-10 | Query injection in `/v1/cards/prints`; unknown names cached forever on disk | `scryfall.py` `ScryfallClient.prints` (backslash returns `[]`, a name with `"` is resolved exactly and queried by oracle id, misses stay in memory only) | `tests/test_scryfall_hardening.py` `test_prints_rejects_backslash_without_request`, `test_prints_with_quote_resolves_exactly_then_queries_by_oracle_id`, `test_prints_unknown_card_is_not_written_to_disk_but_remembered` |
| SEC-11 | Startup guard missed shop credentials, disabled quota, `http`, wide proxy trust and more; capabilities exposed credential state | `startup_guard.check_production_config`; `app.py` `shop_capabilities` | `tests/test_web_security_hardening.py` `test_guard_refuses_dangerous_setting`, `test_guard_names_all_new_problems_in_one_error`, `test_create_app_refuses_blank_public_base_url`, `test_capabilities_hide_credentials_configured`; `tests/test_web_beta_hardening.py` (`test_guard_*`) |
| SEC-12 | One IP could exhaust the global daily feedback cap | `feedback.FeedbackSettings.per_sender_per_day` and the sender counter in `register_feedback_routes` | `tests/test_web_abuse_limits.py` `test_feedback_per_sender_cap` |
| SEC-13 | Session ids readable in the database | `sessions.hash_session_id`, `create_session`, `load_session`; migration `0009_hash_session_ids.py`; `__Host-` cookie names in `AuthCookieSettings.from_env` | `tests/test_web_abuse_limits.py` `test_session_id_is_stored_hashed`, `test_host_prefixed_cookie_names_only_for_secure_cookies`, `test_migration_hashes_existing_session_ids`; `tests/test_db.py` `test_migration_0009_hashes_raw_ids_and_is_idempotent` |
| SEC-14 | `ValueError` text of pydantic and internals returned to callers | `_value_error_handler` (only `DecklistError` text is shown) | `tests/test_web_api.py` `test_value_error_becomes_400`; `tests/test_web_decklist_check.py` `test_decklist_error_text_is_shown_other_value_errors_are_generic`; `tests/test_web_beta_hardening.py` `test_card_cap_error_has_no_config_hint`, `test_shops_endpoint_hides_exception_text` |
| SEC-15 | Public `/docs`, `Server` header, no limit on `/v1/quota` and `/v1/auth/me`, JWKS fetched on every login, unpinned dependencies | `create_app` docs switches; `main.py` `server_header=False`; `rate_limit.META_PATHS`; `oauth_google.JWKS_TTL_SECONDS`; `requirements.lock` | `tests/test_web_security_hardening.py` `test_docs_disabled_in_production_only`, `test_web_entry_point_hides_server_header`, `test_meta_bucket_limits_listed_paths_only`, `test_jwks_cached_for_an_hour_then_refetched` |

SEC-15 also named two items the review left open as known trade-offs, still true in the code: there is no login lockout (the per-IP `auth` bucket and the per-e-mail throttle of section 8.6 slow guessing without locking the owner out), and signup answers `409 email already registered`, which discloses whether an address has an account. The web-side part of SEC-5 and SEC-15 (static site files) is in the web repository.

### Review 2026-12-21

Controls of the web API added after this review, all guarded by `tests/test_web_security_review.py` unless noted:

| Control | Code | Tests |
|---|---|---|
| Card search routes refuse requests another site started | `app.py` `_refuse_cross_site` | `test_card_route_refuses_other_sites_without_cost`, `test_card_route_serves_own_site_and_headerless_clients` |
| Per-e-mail login throttle | section 8.6 | `test_login_failures_throttle_per_address_without_lockout`, `test_user_window_limit_full_and_forget` |
| `edition` of `/v1/cards/search` is length capped | `app.py` `search_card` | `test_search_edition_is_length_capped` |
| Running list searches capped per process | `quota.MAX_RUNNING_BULK`, `RunningGuard` | `test_list_searches_are_capped_in_total`, `test_own_running_search_is_reported_when_the_cap_is_reached`, `test_stale_run_slots_free_the_cap` |
| Tokens compared as bytes | `middleware.py`, `app.py` `oauth_google_callback` | `test_non_ascii_csrf_header_is_403`, `test_non_ascii_oauth_state_is_a_failed_sign_in` |
| No uvicorn access log | `web/main.py` | `tests/test_web_client_ip.py` `test_web_entry_point_passes_trusted_proxies` |

## 13. Environment variables of this area

| Variable | Default | Read in |
|---|---|---|
| `CZ_MTG_PUBLIC_BASE_URL` | none (required, see section 11; the `http://localhost:8080` in `email_verification.public_base_url` is a test-only fallback) | `startup_guard.is_production`, `email_verification.public_base_url`, `oauth_config`, `app.py` |
| `CZ_MTG_SESSION_COOKIE_NAME`, `CZ_MTG_CSRF_COOKIE_NAME` | `__Host-cz_session`, `__Host-cz_csrf` (plain names when not secure or with a domain) | `auth_config.AuthCookieSettings.from_env` |
| `CZ_MTG_SESSION_TTL_SECONDS` | 2592000 | same |
| `CZ_MTG_ANON_SESSION_TTL_SECONDS` | 7200 | same |
| `CZ_MTG_COOKIE_SECURE`, `CZ_MTG_COOKIE_DOMAIN`, `CZ_MTG_COOKIE_SAMESITE` | `true`, none, `lax` | same |
| `CZ_MTG_EMAIL_VERIFY_TTL_SECONDS`, `CZ_MTG_PASSWORD_RESET_TTL_SECONDS` | 86400, 3600 | `email_verification.token_ttl`, `password_reset.reset_ttl` |
| `CZ_MTG_SMTP_HOST`, `_FROM`, `_PORT`, `_USER`, `_PASSWORD`, `_SECURITY` | unset; port 587 or 465; security `starttls` | `mailer.mailer_from_env` |
| `CZ_MTG_MAIL_DAILY_BUDGET` | 500 | `mailer.MailBudget.from_env` |
| `CZ_MTG_SIGNUP_PER_IP_PER_DAY` | 5 | `app.py` (via `quota.positive_int_env`) |
| `CZ_MTG_RATE_SEARCH_PER_MINUTE`, `_AUTH_PER_MINUTE`, `_OPTIMIZE_PER_MINUTE`, `_META_PER_MINUTE`, `CZ_MTG_RATE_MAX_KEYS` | 60, 10, 3, 120, 10000 | `rate_limit.RateLimitSettings.from_env` |
| `CZ_MTG_RATE_IMAGES_PER_MINUTE` | 30 | `rate_limit.RateLimitSettings.from_env` |
| `CZ_MTG_TRUSTED_PROXIES` | `127.0.0.1` | `web/main.py` (and checked by the guard) |
| `CZ_MTG_MAX_BODY_BYTES` | 524288 | `hardening.max_body_bytes_from_env` |
| `CZ_MTG_OAUTH_GOOGLE_CLIENT_ID`, `_CLIENT_SECRET`, `_REDIRECT_URI` | unset; redirect derived from the base URL | `oauth_config.GoogleOAuthSettings.from_env` |
| `CZ_MTG_DATABASE_URL`, `CZ_MTG_DATABASE_ECHO` | in-memory SQLite, false | `db/config.py` |

Quota, billing and feedback variables are in `quota-and-plans.md`.

## Gotchas

- Middleware order is a property of the order of the `add_middleware` calls: CSRF, SessionLoader, RateLimit, BodySizeLimit, UnhandledError, SecurityHeaders, the last added being the outermost. The comment above the calls in `app.py` states this. Do not reorder them (for example `UnhandledErrorMiddleware` must stay inside `SecurityHeadersMiddleware`).
- CSRF is skipped for a cookieless request, so `signup`, `login` and `feedback` called without a session need no token. A test that sends a session cookie and forgets the header gets `403`.
- Session expiry is absolute: hitting `/v1/auth/csrf` or any other route never extends a logged-in session, only the browser's cookie `Max-Age` restarts.
- A `TestClient(app)` used without `with` never runs the lifespan, so `app.state.session_factory` does not exist and `SessionLoaderMiddleware` silently treats every request as anonymous. Use `with TestClient(app) as c:` (or the `Env` helper in `tests/_web_env.py`).
- Cookie names differ by construction path: `from_env()` adds `__Host-`, direct construction does not. A test that builds `AuthCookieSettings(secure=False)` reads `cz_session`.
- `CZ_MTG_SESSION_TTL_SECONDS`, `CZ_MTG_EMAIL_VERIFY_TTL_SECONDS` and `CZ_MTG_PASSWORD_RESET_TTL_SECONDS` fall back silently on bad values, while `CZ_MTG_ANON_SESSION_TTL_SECONDS`, the rate-limit variables, `CZ_MTG_MAIL_DAILY_BUDGET` and `CZ_MTG_MAX_BODY_BYTES` raise at startup.
- Every in-memory control (rate limiter, `DailyCounter`s, `AddressMailCap`, `MailBudget`, `RunningGuard`, the password semaphore) is per process and resets on restart. A second worker doubles every limit. The DB-backed ones (token caps, quota usage) are shared.
- `LoggingMailer` writes full verification and reset URLs (live tokens) to the log. Never run it where logs are shared; production refuses to start with it.
- `signup` counts the IP attempt before it checks for an existing address, so a user who types an already registered address burns one of their 5 daily signups. Deliberate: every attempt counts, which limits probing for registered addresses.
- Google-only accounts have `password_hash = NULL`: `login` treats them like unknown addresses (dummy verify), `password/change` answers `409`, but `password/forgot` still mails them and `password/reset` gives them a password.
- `verify/confirm` and `password/reset` are exempt from CSRF and unthrottled by session; their only protection is the unguessable single-use token plus the `auth` bucket (10 per minute per IP).
- The final redirect of the OAuth callback uses the origin of `CZ_MTG_OAUTH_GOOGLE_REDIRECT_URI`. Setting that variable to a host other than the public site sends users there after login.
- `CZ_MTG_<SHOP>_PASSWORD` is refused by the startup guard although no code reads that name (only `_USER` and `_PASS` are read by `credentials_for`); the guard refuses it anyway on purpose.
- The `AccountFeatureNotSupported` -> `409` handler in `app.py` is never triggered over HTTP (account features are MCP-only); it is kept, not removed.
- The frontend matches several English `detail` strings of the auth routes (error copy, field classification). Changing a message here needs the same change in the web repository.
- `SameSite=strict` would break the OAuth callback (the session cookie would not come back on the redirect from Google) and is not rejected by the guard.
- `account_delete` refuses with `502` while a subscription row with a non-terminal status exists and billing is not configured (for example after payments were switched off). Clear or cancel the row first.
- Foreign keys are not enforced on SQLite in this app (no `PRAGMA foreign_keys` in `db/engine.py`; deletes are explicit), so any new table that references `users.id` must be added to `delete_user_account` by hand; the `ondelete` clause alone only works on Postgres.

## Changing this safely

- New auth endpoint: add the route in `web/app.py` `create_app`; decide CSRF (default: enforced when a session cookie is sent; exempt only with a bearer-style proof, add the exact path to `CSRF_EXEMPT_PATHS` with a comment); add its path to `RateLimitMiddleware._classify` in `web/rate_limit.py` (otherwise it is unlimited) and, if its responses are per-caller, to `NO_STORE_PREFIXES` / `NO_STORE_EXACT`; add a request schema to `web/auth_schemas.py`. Tests: `tests/test_web_account_security.py` style (`TestClient` + sync schema) or `tests/_web_env.py` `Env`; add the path to `tests/test_web_rate_limit.py` expectations if you add a bucket.
- Change session or cookie behaviour: `web/sessions.py`, `web/auth_config.py`, `db/models.py` `Session`; every place that builds cookies goes through `attach_cookies` / `clear_cookies`. Tests: `tests/test_web_auth_sessions.py`, `tests/test_web_abuse_limits.py` (SEC-7 and SEC-13 sections), `tests/test_web_beta_hardening.py` (last-seen tests). A change to what `Session.id` holds needs a data migration like `0009` (idempotent) and a no-op or honest downgrade.
- Change Argon2 parameters: edit the constants `TIME_COST`, `MEMORY_COST_KIB`, `PARALLELISM`, `HASH_LEN`, `SALT_LEN` in `web/passwords.py` (they are pinned; a dependency bump no longer changes them); `needs_rehash` upgrades hashes at the next login. Update the docstring and `README.md`. Keep `_PASSWORD_WORK` and the dummy hash in step (the dummy hash is computed with the same hasher at import). Tests: `tests/test_web_auth_passwords.py`, `test_password_work_runs_at_most_two_at_a_time`.
- Add a mail type: extend the `Mailer` protocol and both implementations in `web/mailer.py`, spend from `MailBudget`, decide whether it needs a per-address cap (`AddressMailCap`) and a DB token table (copy `password_reset.py`, add a model and a migration, add the table to `delete_user_account` and `run_maintenance`). Tests: `tests/test_web_mailer_smtp.py`, `tests/test_web_email_verification.py`.
- Add an OAuth provider: implement the `GoogleOAuthClient`-style protocol in a new module next to `web/oauth_google.py`, add settings like `web/oauth_config.py`, and reuse the state/rotation logic in `app.py` (the callback is currently Google-specific, including `provider="google"` literals and the `AccountProfile.google_linked` field). Preserve the take-over cleanup. Tests: `tests/test_web_oauth_google.py` shows the fake client pattern.
- Change a limit: constants live next to their code (`RESEND_COOLDOWN`, `MAX_PER_DAY`, `LAST_SEEN_INTERVAL`, `JWKS_TTL_SECONDS`, `DEFAULT_MAX_BODY_BYTES`, `RateLimitSettings` defaults); update `docs/local-web.md`, `README.md` (the repo rule in `CLAUDE.md` requires README updates for user-facing behaviour or env vars) and this file.
- Add a startup guard item: `web/startup_guard.py` `check_production_config` (append to `missing`), plus a test in `tests/test_web_security_hardening.py` (`test_guard_*`) and the list in `docs/production.md` and `README.md`.

## Discrepancies found while writing this document

- None open. The earlier ones (Argon2 parameters in docstring and README, the middleware-order comment) were fixed in code and docs.
