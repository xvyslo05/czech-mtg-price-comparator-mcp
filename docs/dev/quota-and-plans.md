# Plans, daily quota, billing and feedback

How the three subscription tiers are defined, how a caller's tier is decided, how a search is charged against the daily quota, how Stripe billing and its local fake work, and how feedback is stored and mirrored. User-facing rules and Stripe dashboard setup are already in [`../billing.md`](../billing.md) and the response shapes in [`../web-search-contract.md`](../web-search-contract.md); this document is the developer view of the code behind them.

Source files: `src/cz_mtg_compare/web/plans.py`, `web/quota.py`, `web/billing.py`, `web/billing_provider.py`, `web/stripe_client.py`, `web/feedback.py`, `scripts/stripe_setup.py`, quota and billing wiring in `web/app.py`, `db/models.py` (`SearchUsage`, `Subscription`, `BillingEvent`, `Feedback`).

Verified against commit 349bea0 and later changes on this branch, on 2026-12-22.

Paths are relative to `src/cz_mtg_compare/` unless they start with `tests/`, `docs/` or `scripts/`.

## 1. Plans

`web/plans.py` is the single source for tiers: the backend, `GET /v1/billing/plans` and `scripts/stripe_setup.py` all read it. `Plan` is a frozen dataclass.

| Field | Meaning |
|---|---|
| `id`, `name` | Stable id (`anonymous`, `free`, `premium`) and the Czech display name (`Bez účtu`, `S účtem`, `Premium`). |
| `daily_searches` | Units per quota day (cards and bulk lists share it). |
| `daily_decklists` | Deprecated and unused: bulk searches draw on `daily_searches`. Kept so the plans response keeps the old field. |
| `price_cents`, `currency` | Price; `USD` for all tiers. |
| `lookup_key` | Stripe price lookup key; `None` for the unpaid tiers. `PAID_PLANS` = plans with a lookup key. |
| `shops` | Allowed shop ids; `None` = every shop. |
| `bulk_max_cards` | Max distinct card names per bulk search; 0 = no bulk search. |
| `cart` | Shopping cart, planned; display only. |
| `ads` | `full`, `short` or `none`; planned, nothing depends on it. |

| Plan | `daily_searches` | `shops` | `bulk_max_cards` | `price_cents` | `lookup_key` | `cart` | `ads` |
|---|---|---|---|---|---|---|---|
| `ANONYMOUS` | 2 | `ANONYMOUS_SHOPS` = (`cernyrytir`) | 0 | 0 | none | false | `full` |
| `FREE` | 10 | `FREE_SHOPS` = (`cernyrytir`, `rishada`, `mtgspot`) | 10 | 0 | none | false | `short` |
| `PREMIUM` | 100 | all (`None`) | 100 | 300 | `cardtutor_premium_monthly` | true | `none` |

`PLANS` is the display order; helpers `plan_by_id`, `plan_by_lookup_key` (paid plans only).

### 1.1 Who gets which plan

`QuotaService.resolve(request)` in `web/quota.py` returns a `Caller`:

| Caller | Subject | Plan | `authenticated` | `email_verified` |
|---|---|---|---|---|
| No session, anonymous session, or session whose user no longer exists | `ip:<hmac>` | `ANONYMOUS` | false | `None` |
| Logged in, e-mail not verified | `ip:<hmac>` | `ANONYMOUS` | true | false |
| Logged in, verified, no entitled subscription | `user:<user id>` | `FREE` | true | true |
| Logged in, verified, entitled subscription | `user:<user id>` | the paid plan (`PREMIUM`) | true | true |

Unverified accounts count as anonymous so throwaway accounts do not mint allowances. `Caller.user_id` is set only for the verified (`user:`) case. The plan is passed through `QuotaSettings.effective(plan)` (section 2.1) so env overrides apply; `PREMIUM` is never modified by env.

Entitlement is `billing.entitled_plan(sub, now)` (section 5.1). The beta flag does not create paid callers: with `CZ_MTG_BETA_FREE_PREMIUM=true` the free tier simply takes PREMIUM's limits.

## 2. Quota settings

`QuotaSettings.from_env()` (frozen dataclass `QuotaSettings`). Invalid values raise `ValueError` at `create_app`.

| Env var | Field | Default | Rules |
|---|---|---|---|
| `CZ_MTG_QUOTA_ENABLED` | `enabled` | true | `0`, `false`, `no`, `off` (case-insensitive) disable; everything else enables. |
| `CZ_MTG_QUOTA_TZ` | `tz` | `Europe/Prague` | IANA name, else `ValueError`. Defines the quota day. |
| `CZ_MTG_QUOTA_HASH_SECRET` | `hash_secret` | random per process (`secrets.token_hex(32)`) | When unset and quota enabled, logs a warning: anonymous quotas then reset on restart and differ per worker. Required in production (startup guard). |
| `CZ_MTG_QUOTA_ANON_PER_DAY` | `anon_per_day` | 2 (`ANONYMOUS.daily_searches`) | positive int |
| `CZ_MTG_QUOTA_FREE_PER_DAY` | `free_per_day` | 10, or 100 in beta | positive int; wins over the beta default |
| `CZ_MTG_QUOTA_ANON_SHOPS` | `anon_shops` | `cernyrytir` | comma list; unknown id or empty list raises |
| `CZ_MTG_QUOTA_FREE_SHOPS` | `free_shops` | `FREE_SHOPS`, or all shops (`None`) in beta | same validation; if the variable exists at all (even empty) it is parsed, and an empty value raises (startup fails; "none" is not expressible, by design) |
| `CZ_MTG_BETA_FREE_PREMIUM` | `beta_free_premium` | false | `1`, `true`, `yes`, `on`. Free tier takes `PREMIUM` for `daily_searches`, `shops`, `bulk_max_cards` (`free_bulk_max_cards`); id, name, price, `ads` stay `free`'s. |
| `CZ_MTG_QUOTA_ANON_ATTEMPTS_PER_DAY` | `anon_attempts_per_day` | 20 | positive int |
| `CZ_MTG_QUOTA_ATTEMPTS_PER_DAY` | `attempts_per_day` | 300 | positive int |

`__post_init__` requires the four numeric limits to be at least 1 and shop ids to be in `models.ALL_SHOPS`. `positive_int_env` (in `web/quota.py`) is reused by `web/app.py` and `web/feedback.py`.

### 2.1 `effective(plan)`

`QuotaSettings.effective` returns the plan with env-overridable fields applied: anonymous gets `anon_per_day` and `anon_shops`; free gets `free_per_day`, `free_shops`, `free_bulk_max_cards`; anything else is returned unchanged. `GET /v1/billing/plans` and `QuotaService.resolve` both use it, so the pricing page and enforcement agree.

### 2.2 Quota disabled

`CZ_MTG_QUOTA_ENABLED=false`: `quota.enabled` is false, the search routes skip `gate` and run with the requested shops, `compare` returns `quota: null`, `GET /v1/quota` returns the real `plan`, `authenticated`, `email_verified` and `resets_at` but `limit`, `remaining`, `shops` and `decklists.limit/remaining/max_cards` are `null`, `GET /v1/account/searches` returns `{"searches": []}`. Bulk routes still require login and a verified e-mail (`QuotaService.deny_bulk`: `401`, or `402 plan_required` for an unverified account) but nothing is counted and there is no card cap. The production guard refuses this setting.

## 3. How a search is charged

Unit = one row in `search_usage` (`db/models.py` `SearchUsage`): unique on `(subject, day, kind, key)`.

| Kind | `key` | `label` (history) |
|---|---|---|
| `card` | `quota.card_key(canonical)`: `normalize_name(name)` front face (before ` // `), cut to `MAX_KEY_LENGTH` = 160 | the Scryfall-confirmed name when the typed name resolves, else the typed name; stripped, cut to `MAX_LABEL_LENGTH` = 200 |
| `decklist` | `app.py` `_decklist_quota_key`: SHA-256 hex of the sorted lines `"<quantity> <normalized name>"` | `Seznam: N karet, M kusů` with Czech plurals (`_decklist_label`) |

The decklist key includes quantities: the same cards with different quantities are a different list and cost another unit, while changing strategy, shops or stock flags is free. `kind` is `String(16)`.

Rules (`web/quota.py` `QuotaService`):

- A repeat of the same card (same `key`) on the same quota day is free, whatever edition, stock toggle or shops were used.
- A single-card search is charged only when it returned at least one offer (`app.py` passes `chargeable=lambda offers: len(offers) > 0` for `/v1/cards/search` and `lambda result: len(result.offers) > 0` for `/compare`). A bulk list is charged on every successful run, even when no card had an offer (`lambda _result: True`; accepted behaviour). `no_results` of a card, failed shops and exceptions from the service charge nothing (exceptions propagate out of `gate` before `charge`).
- A client that disconnected before the charge is not charged (`QuotaService._disconnected` via `request.is_disconnected()`, best effort).
- All uses share one budget: `_used(db, caller)` counts every `kind` of the subject for the day, `Caller.limit(kind)` ignores `kind` (kept "for compatibility").
- `day` is the calendar date in `settings.tz` of the clock; `resets_at` is the next local midnight converted to UTC (`_resets_at`), so it moves correctly across daylight saving changes (`tests/test_web_quota.py` `test_day_rollover_and_resets_at_across_dst`).
- Anonymous identity: `HMAC-SHA256(CZ_MTG_QUOTA_HASH_SECRET, canonical_ip(client_ip(request)))`, hex, first 32 characters, prefixed `ip:` (`QuotaService._subject_for_ip`, exposed as `ip_subject` and reused for signup and feedback caps). The raw address is never stored. `canonical_ip` groups IPv6 by `/64` and maps IPv4-mapped IPv6 to IPv4.
- No DB session is held open while shops are searched: `reserve` reads, the search runs, `charge` writes.

### 3.1 The three steps

Before them the card routes resolve the typed name (`app.py` `_resolve_for_quota`), because the quota key is the resolved card. `QuotaService.may_lookup(request)` decides whether that may cost a Scryfall request: only when the subject has a unit and an attempt left today. Otherwise the name is resolved from the cache alone (`resolve_card(..., cached_only=True)`), which is enough to recognise a free repeat; everything else is then refused by `reserve`. It counts nothing.

`reserve(request, kind, key, shops, empty_means_all, cards, attempt)` returns a `Reservation` or a denial `JSONResponse`. Checks in this order:

1. `resolve` the caller (DB read; `SQLAlchemyError` becomes `QuotaUnavailable`, answered `503 {"detail": "search temporarily unavailable"}`: searches fail closed).
2. `kind == "decklist"` and caller not authenticated: `401 {"detail": "authentication required"}`.
3. Read `used` and whether this `(kind, key)` row exists today.
4. `decklist` and `plan.bulk_max_cards == 0`: `402 plan_required`.
5. `decklist` and `cards > plan.bulk_max_cards`: `402 bulk_too_large` (body adds `max_cards`).
6. Shop filter (`effective_shops`) yields no allowed shop from a non-empty request: `402 plan_required` (internal code `shop_locked`, reported as `plan_required`).
7. Not an existing row and `used >= limit`: `402 quota_exceeded`.
8. If `attempt` (set by every call that goes on to query shops): count one attempt in the in-memory `DailyCounter` (cap `attempts_per_day` for `user:` callers, `anon_attempts_per_day` otherwise, so a logged-in but unverified user has the anonymous cap); over the cap: `429 {"detail": "too many searches today", "code": "attempts_exceeded"}` with `Retry-After` = seconds until `resets_at`.

`charge(request, reservation, label, chargeable)`: returns `Gated(charged=False)` for an existing row, a non-chargeable result or a gone client; otherwise inserts the row and commits. A unique-constraint `IntegrityError` (parallel request charged the same card) is a free repeat. After the insert it recounts; if `used > limit` (parallel distinct searches overshot) it deletes its own row and answers `402 quota_exceeded`, so limits are never exceeded and racing requests may both be refused. Any `SQLAlchemyError` triggers `_refund` (best effort delete of the row) and `503`.

`gate(...)` composes `reserve` -> `run(effective_shops)` -> `charge`. With `exclusive=True` it also takes the running-search slot.

`bulk_precheck(request)` answers the denials that do not depend on the list (`401`, `402 plan_required`, `503`) so the list is not parsed for callers who would be refused (SEC-1). It calls `reserve(kind="decklist", key="")`, which writes nothing, and passes on every other outcome, including `quota_exceeded`, because that depends on whether this list was already searched. `POST /v1/decklists/check` uses `reserve` without `attempt` and never `charge`, so it is never charged and does not count as an attempt. The plain `POST /v1/decklists/optimize` enforces the unique-card cap (`_unique_entries`) before `gate`, like check and stream, so a list over `CZ_MTG_MAX_UNIQUE_CARDS` spends no attempt and takes no run slot.

### 3.2 Bulk specifics

- `RunningGuard` (`web/quota.py`): one running bulk search per subject, per process. `acquire` returns a slot token or `None` while another search of that subject holds one younger than `RUN_SLOT_MAX_AGE_S` = 900 s (a lost release cannot lock a subject out forever); `release` only frees the slot with the same token. A refused call answers `429 {"detail": "a list search is already running", "code": "optimize_running"}` with `Retry-After: 5`, and `running_response` gives the counted attempt back (`unhit`) so a client retrying per `Retry-After` does not burn its attempts.
- The process also runs at most `MAX_RUNNING_BULK` = 3 list searches at once. `acquire` first drops slots older than `RUN_SLOT_MAX_AGE_S`, then refuses when the subject holds one or all are taken; `holds(subject)` tells the two apart. A caller refused by the total cap gets `429 {"detail": "too many list searches are running"}` with `Retry-After: 15` and no `code` (the web shows its generic rate-limit text), and the attempt is given back too.
- `/v1/decklists/optimize/stream` (`app.py` `optimize_decklist_stream`) calls `reserve` and `charge` itself around the NDJSON generator: the charge happens after the result is computed inside `anyio.CancelScope(shield=True)`; if the client is gone the row is refunded and no `result` event is sent; a cancelled generator refunds in its `except BaseException` branch; the running slot is released in `finally` and, through `_SlotReleasingStreamingResponse`, also when the response ends before the generator ever started (client gone before the first byte). A denial at that point becomes an `error` event (with `code` and `quota` for a `402`).
- `Caller.limit` and `QuotaStatus` carry no bulk-specific counter; `/v1/quota` builds the legacy `decklists` object from the unified counter (`limit`, `used`, `remaining`, and `max_cards`; zeros when the plan has no bulk).

### 3.3 Denial bodies

| Status | Body | Source |
|---|---|---|
| `401` | `{"detail": "authentication required"}` | bulk without login |
| `402` | `{"detail": "plan required", "code": "plan_required", "quota": {...}}` | `QuotaService._denied`, `_DETAILS` |
| `402` | `{"detail": "daily search limit reached", "code": "quota_exceeded", "quota": {...}}` | same |
| `402` | `{"detail": "shop not available on this plan", "code": "plan_required", "quota": {...}}` | locked shops |
| `402` | `{"detail": "bulk search too large for this plan", "code": "bulk_too_large", "max_cards": N, "quota": {...}}` | same |
| `429` | `{"detail": "too many searches today", "code": "attempts_exceeded"}` + `Retry-After` | attempts cap |
| `429` | `{"detail": "a list search is already running", "code": "optimize_running"}` + `Retry-After: 5` | running guard |
| `429` | `{"detail": "too many list searches are running"}` + `Retry-After: 15` | running guard, total cap |
| `503` | `{"detail": "search temporarily unavailable"}` | store unreachable |

`quota` is `QuotaStatus` (`web/schemas.py`): `plan`, `authenticated`, `email_verified`, `limit`, `used`, `remaining`, `resets_at`, `shops` (`null` = all). `CompareQuota` adds `charged`. Examples are in `docs/web-search-contract.md`.

Shop selection (`QuotaService.effective_shops`): plan `shops is None` passes the request through; no request (or an empty list where `empty_means_all`) means all plan shops; otherwise the intersection, and `locked` when a non-empty request intersects to nothing. Plan shops that are not configured drop out later in the aggregator.

### 3.4 Read endpoints

- `GET /v1/quota` (`register_quota_routes`, `no-store`): `QuotaStatus` plus `decklists`; `503` on store failure. Bucket `meta` (`rate_limit.META_PATHS`).
- `GET /v1/account/searches?limit=50` (1 to 200, login required, `401` otherwise): `{"searches": [{"name": <label>, "kind", "searched_at"}]}`, newest first, ISO UTC with `Z`.

## 4. Retention of usage rows

`web/maintenance.py` `run_maintenance` (startup, then every 24 h): deletes `search_usage` older than `SEARCH_HISTORY_RETENTION_DAYS` = 90 days (by `day`); and, if the quota is enabled, `QuotaService.cleanup_anonymous` deletes rows with `subject LIKE 'ip:%'` and `day` before yesterday. Charging only reads rows of the current quota day, so the purge cannot change a decision (`tests/test_web_beta_hardening.py` `test_purge_does_not_change_todays_charging`). Account deletion removes the user's rows (`web/account.py`).

## 5. Billing

### 5.1 Entitlement

`web/billing.py`:

- `ENTITLED_STATUSES` = `active`, `trialing`, `past_due` (access continues while Stripe retries a failed payment). `TERMINAL_STATUSES` = `canceled`, `incomplete_expired`.
- `entitled_plan_for(status, plan_id, period_end, now)`: the paid plan if the status is entitled, the stored plan id still resolves to a plan with a lookup key (a legacy id such as the former tiers degrades to free), and `now < period_end + PERIOD_GRACE` (`PERIOD_GRACE` = 3 days; failsafe for missed webhooks; no period end means no cut-off). `entitled_plan(sub, now)` is the same for a `Subscription` row; it is the only place that decides.

### 5.2 Provider selection

`billing.provider_from_env(clock)` (called by `create_app` unless `billing_provider` is injected):

| Environment | Result |
|---|---|
| `CZ_MTG_STRIPE_SECRET_KEY` and `CZ_MTG_STRIPE_WEBHOOK_SECRET` both set | `StripeBillingProvider` (a set `CZ_MTG_BILLING_DEV_FAKE` is ignored with a warning) |
| exactly one of them set | warning, `None` (billing off) |
| neither, `CZ_MTG_BILLING_DEV_FAKE` in `1/true/yes` | `DevBillingProvider`, only if `CZ_MTG_PUBLIC_BASE_URL` is explicitly set to a host in `LOOPBACK_HOSTS`; otherwise `RuntimeError` at startup |
| neither, no fake | `None` |

Current status: payments are off in production (no Stripe variables; `docs/production.md`). Not verified: any Stripe live flow (checkout, webhook, portal) against real Stripe in production; the tests use `respx` and fake providers (`tests/test_web_billing.py` `test_stripe_provider_end_to_end_webhook`, `tests/test_stripe_client.py`).

With no provider, `register_billing_routes` still serves `GET /v1/billing/plans` (`purchasable` false, `billing_enabled` false) and `GET /v1/billing/subscription`; checkout, confirm, portal and webhook answer `503 {"detail": "billing not configured"}`. `GET /v1/config` reports `billing.enabled` and `billing.provider` (`stripe`, `dev` or null).

### 5.3 Routes

All in `billing.register_billing_routes`. `/v1/billing/checkout`, `/checkout/confirm`, `/portal` are in the rate `auth` bucket; `GET /v1/billing/plans` and `/subscription` are in the `meta` bucket; the webhook (and `dev/cancel`) are not limited. The webhook is CSRF-exempt. Every path under `/v1/billing/` gets `Cache-Control: no-store` from `SecurityHeadersMiddleware` (`NO_STORE_PREFIXES`), also the `503 billing not configured` answer.

| Route | Behaviour |
|---|---|
| `GET /v1/billing/plans` | Tiers with `QuotaSettings.effective` applied: `id`, `name`, `daily_searches`, `daily_decklists` (deprecated; equals `daily_searches` when the plan has bulk, else 0), `bulk_max_cards`, `shops`, `cart`, `ads`, `price_cents`, `currency`, `interval` (`month` for paid), `purchasable` (paid and billing on); top-level `billing_enabled`. Public. |
| `GET /v1/billing/subscription` | `401` or `{plan: paid id or "free", status, current_period_end, cancel_at_period_end, manageable}` (`subscription_body`), `no-store`. `manageable` = billing on and a stored customer id. |
| `POST /v1/billing/checkout` `{"plan": "premium"}` | `401`; `403 {"code": "email_unverified"}`; `409 {"code": "already_subscribed"}` when entitled; `502 {"detail": "billing provider error"}`; success `{"url"}`. Success URL `{base}/account.html?billing=success&session_id={CHECKOUT_SESSION_ID}`, cancel URL `{base}/pricing.html?billing=cancelled` with `base` = `CZ_MTG_PUBLIC_BASE_URL`, plus `/en` when called with `?lang=en` (the portal return URL likewise). The Stripe customer id is stored (`store_customer`) when new, retried once on a unique-constraint race. |
| `POST /v1/billing/checkout/confirm` `{"session_id"}` | Syncs right after Checkout so the plan is right before the webhook arrives. `session_id` must match `^[A-Za-z0-9_]{1,255}$`; the checkout's user must equal the caller; an unpaid checkout syncs nothing; any mismatch or provider "not found" is `400 invalid checkout session`; other provider errors `502`. Returns the subscription body. |
| `POST /v1/billing/portal` | `409 {"code": "no_customer"}` without a stored customer; else `{"url"}`, return URL `{base}/account.html`. Needs the Customer Portal configured at Stripe, otherwise `502`. |
| `POST /v1/billing/webhook` | See 5.4. |
| `POST /v1/billing/dev/cancel` | Registered only when the provider is a `DevBillingProvider` (not registered otherwise). |

### 5.4 Webhook handling

`StripeBillingProvider.parse_webhook(payload, Stripe-Signature)`: header parts `t=<unix>` and one or more `v1=<hex>`; HMAC-SHA256 of `"<t>." + raw body` with the webhook secret must equal any `v1` (compared as bytes, `hmac.compare_digest`); `abs(now - t) <= WEBHOOK_TOLERANCE_S` (300); body must be a JSON object with string `id`, `type` and `data.object` dict. Any failure is `BillingSignatureError` -> `400 {"detail": "invalid signature"}`, no side effects.

Handler order (`billing.py` `webhook`):

1. Event id already in `billing_events` -> `200 {"received": true, "duplicate": true}`.
2. `resolve_event(provider, event)` (provider calls only, no DB). Handled types: `checkout.session.completed` (subscription id from the session; `client_reference_id` as fallback user, customer id), `customer.subscription.created|updated|deleted`, `invoice.paid`, `invoice.payment_failed` (subscription id from `subscription` or `parent.subscription_details.subscription`), `customer.deleted`. The payload only identifies what changed; the state is always re-read from the Stripe API (`fetch_subscription`), so duplicate and out-of-order events converge. An unknown type or an event without a subscription id returns `200 {"received": true, "ignored": true}` and is not ledgered. A `customer.subscription.deleted` whose subscription is already gone at Stripe becomes a `subscription_gone` action (row set to `canceled`).
3. `apply_action` and the `BillingEvent` insert happen in one transaction. A unique-constraint failure on the event id (parallel delivery) answers `duplicate`. `BillingProviderError` or `SQLAlchemyError` answers `500 {"detail": "webhook processing failed"}` so Stripe retries (the event is not ledgered).

`sync_subscription(db, state, provider, now, fallback_user_id, fallback_customer_id)` writes the owner's `subscriptions` row (flush only; caller commits):

- Owner: `state.user_id` (Stripe metadata `user_id`), else the fallback user, else the row found by customer id.
- Unknown user: if the subscription carries our `metadata.user_id` and one of our plan ids and is not terminal (the user was deleted while checking out), it is cancelled at the provider; anything else (a foreign subscription on a shared Stripe account) is ignored and never cancelled. Logged as `subscription event for unknown user ignored`.
- User already has a different subscription id: if the stored one is entitled and the incoming one is not, the late event is ignored (an old subscription must not clobber the live one); if both are entitled the incoming one wins and a warning asks for a manual refund.
- On an `IntegrityError` at flush (concurrent insert) it rolls back and retries once.
- `customer.deleted` clears `stripe_customer_id`.

`StripeBillingProvider` (`web/stripe_client.py`): plain `httpx` (no SDK), `STRIPE_API_BASE`, `STRIPE_API_VERSION` = `2025-03-31.basil`, `REQUEST_TIMEOUT_S` = 20, a new `AsyncClient` per request, `Idempotency-Key` on every POST (customer creation uses `customer-<user id>`), price id looked up by lookup key and cached only on a hit. `fetch_subscription` reads `current_period_end` from the subscription or, in API `basil`, from the first item; `cancel_at_period_end` is true when that flag or `cancel_at` is set; the plan comes from the item's price `lookup_key`. `cancel_subscription` treats not-found as done, re-raises 5xx and transport errors, and for other 4xx re-reads the subscription and treats a terminal status as done. Errors collapse to `BillingProviderError` with no upstream text; secrets and payloads are never logged.

### 5.5 `past_due`, deletion, double payment

- `past_due` keeps access; the Stripe dashboard retry rules should cancel after the last failed retry (`docs/billing.md`).
- Account deletion cancels the live subscription first and refuses (`502`) when that fails (see `auth-and-security.md` section 9).
- Two parallel checkouts: the later subscription wins, a warning is logged, refunds are manual.

### 5.6 Local fake

`DevBillingProvider` (`web/billing_provider.py`): in-memory checkouts and subscriptions, `create_checkout` "pays" instantly (active, period end +30 days) and returns the success URL with the fake session id; portal URL is the return URL plus `billing=dev-portal`; `parse_webhook` always raises `BillingSignatureError`. `POST /v1/billing/dev/cancel` cancels the fake subscription and syncs. `scripts/dev_web.py` sets `CZ_MTG_BILLING_DEV_FAKE=true` when no Stripe secret key is set. State is lost on restart, while `subscriptions` rows persist in the dev database, so after a restart a dev user can still hold an entitled row that the provider no longer knows (the next sync of it would get "not found").

### 5.7 `scripts/stripe_setup.py`

Creates product `cardtutor` ("Card Tutor") and one monthly price per `PAID_PLANS` entry, idempotent: the product is fetched by id and created on 404; each price is searched by `lookup_keys[]` (active); an existing price is only compared (`price_matches`: amount, currency, `month`) and a difference prints a warning and changes nothing (Stripe prices are immutable; reprice by hand with `transfer_lookup_key`). It prints `live` for keys starting `sk_live_` or `rk_live_`, else `test`. It does not create the webhook endpoint or the Customer Portal configuration (manual steps in `docs/billing.md`). Run: `CZ_MTG_STRIPE_SECRET_KEY=... PYTHONPATH=src python scripts/stripe_setup.py`. Tests: `tests/test_stripe_setup.py` (`price_form`, `price_matches` only; `main` is not tested).

## 6. Feedback

`web/feedback.py` `register_feedback_routes`, called from `create_app` with the quota's `ip_subject` as the anonymous sender key.

`POST /v1/feedback` (`201 {"ok": true}`; bucket `auth`; CSRF applies when a session cookie is sent):

| Field | Rule |
|---|---|
| `category` | `bug`, `idea`, `shop`, `other` |
| `message` | stripped, 10 to 4000 characters (`422` otherwise) |
| `email` | optional `EmailStr`, max 254; blank becomes null |
| `page` | optional, max 300; blank becomes null |
| `website` | honeypot, max 1000; non-blank returns `201 {"ok": true}` and stores and counts nothing (checked before the sender cap) |

Flow: honeypot; sender key `user:<id>` (any session with a user, verified or not) or the IP subject; per-sender cap `FeedbackSettings.per_sender_per_day` (`CZ_MTG_FEEDBACK_PER_SENDER_PER_DAY`, default 5, UTC day, in-memory `DailyCounter`) -> `429 {"detail": "too many feedback messages today"}` with `Retry-After` to the next UTC midnight; global cap `MAX_FEEDBACK_PER_DAY` = 200 rows created since UTC midnight -> `429 {"detail": "feedback temporarily unavailable"}` (no `Retry-After`); insert the `Feedback` row (the optional `email` is the one typed in the form, not the account address; no IP and no user agent are stored); then, if mirroring is enabled and the day's row count before this one is below `MAX_ISSUES_PER_DAY` = 20, schedule `_mirror_to_github` as a Starlette `BackgroundTask`.

Mirror: enabled when both `CZ_MTG_FEEDBACK_GITHUB_TOKEN` and `CZ_MTG_FEEDBACK_GITHUB_REPO` (`owner/repo`, `REPO_PATTERN`; a malformed value raises at startup) are set. `build_issue` makes title `[category] <first 60 characters of the message with whitespace collapsed>` (`TITLE_MESSAGE_CHARS`), body = message inside a code fence longer than any backtick run in it (so `@mentions` and markdown do not fire), `Page:` in inline code, `Logged in: yes|no`, `Feedback id: <uuid>`, label `feedback`. The e-mail and user id are never put in the issue. It posts to `GITHUB_API/repos/<repo>/issues` with the shared `http_client.get_client()` and stores `html_url` (cut to 300) in `github_issue_url`. Any failure is logged as `feedback github mirror failed: <ExceptionType>` and never affects the response; the database row is the source of truth. Use a fine-grained token limited to one private repository with only "Issues: read and write".

Account deletion keeps the row and nulls `user_id` and `email`. Rows are never purged by maintenance.

## Gotchas

- A request that is charged once is cheap to repeat: the usage unique constraint is the idempotency mechanism. Do not change `card_key` or the decklist key derivation without a migration plan; yesterday's rows use the old keys only for history, but today's repeat detection would break at the deploy.
- `Caller.limit(kind)` ignores `kind`. Adding a separate bulk budget means changing `_used`, `reserve`, `/v1/quota` and the plans response together.
- `resolve` runs a DB query per gated request; `reserve` runs two more reads. Quota logic that needs another read belongs in those blocks, not in the handler.
- The attempts counters and `RunningGuard` are per process. `RunningGuard` frees a slot after 900 s (`RUN_SLOT_MAX_AGE_S`) even if the search is still running, so a very slow list can overlap with a second one of the same subject. It exists so a lost release cannot lock a subject out forever.
- The attempts cap is the `user:` cap (300) only for verified users; a logged-in unverified account is an IP subject and gets the anonymous cap (20).
- A logged-in unverified user is not `user_id`-bearing, so they share the anonymous IP bucket and the anonymous attempts cap, and a user with a session but a deleted account row is simply anonymous.
- Bulk denials are checked before the list is parsed (`bulk_precheck`), but the cap check `bulk_too_large` needs the parsed unique-card count, so it runs after parsing.
- `GET /v1/billing/plans` is public and reports the beta-adjusted free tier; the web client displays what it returns.
- `billing_events` stores only ids of handled events; ignored types are re-evaluated on every delivery.
- A stored plan id that no longer exists in `plans.py` silently degrades the user to free (`entitled_plan_for` returns `None`). Removing or renaming a plan id therefore downgrades its subscribers without any migration. Deliberate: `entitled_plan_for` returns `None`.
- `CZ_MTG_QUOTA_FREE_SHOPS` set to an empty string fails startup (an empty list is refused; unset the variable instead).
- `account_delete` (`/v1/auth/account/delete`) answers `502` when a non-terminal subscription row exists and billing is not configured (for example after payments were switched off), because the subscription cannot be cancelled at a provider.
- `AccountFeatureNotSupported` (409) is not part of the quota or billing flow; it exists only for the MCP account tools and is never raised over HTTP.
- `price_cents` and `currency` in `plans.py` feed both the plans response and `stripe_setup.py`, but changing them does not change the Stripe price (immutable).

## Changing this safely

- New tier or changed tier numbers: edit `web/plans.py` (add to `PLANS`; paid ones need `lookup_key`), update `QuotaSettings.effective` if env overrides should apply, `web/billing.py` `CheckoutRequest.plan` (a `Literal`), `docs/billing.md`, `README.md`. Tests: `tests/test_web_quota.py`, `tests/test_web_billing.py` (`test_plans_public_and_never_calls_provider`), `tests/test_stripe_setup.py`. Run `scripts/stripe_setup.py` for the new price.
- New quota rule: put the check in `QuotaService.reserve` at the right position in the order of section 3.1 (denials earlier in the list win), add a code to `_DETAILS` if it is a `402`, and extend the web client contract in `docs/web-search-contract.md`. Tests: `tests/test_web_quota.py`, `tests/test_web_abuse_limits.py`.
- New charged endpoint: mirror `search_card` in `web/app.py`: resolve the key, call `quota.gate(...)` with a `chargeable` predicate, return `gated if isinstance(gated, JSONResponse) else gated.result`; add its path to `rate_limit._classify` and `hardening.NO_STORE_*` as needed.
- New Stripe event type: add to `billing.resolve_event` (map it to a subscription id) and subscribe the endpoint at Stripe; test in `tests/test_web_billing.py` `test_webhook_event_types`.
- New billing provider: implement the `BillingProvider` protocol (`web/billing_provider.py`), select it in `provider_from_env` or inject through `create_app(billing_provider=...)`; keep the generic-error rule.
- Feedback: new category means `FeedbackRequest.category` (and the `String(16)` column fits up to 16 characters); caps are module constants; tests in `tests/test_web_feedback.py`, `tests/test_web_abuse_limits.py`.
- Env var added or changed: update `docs/billing.md`, `README.md` configuration reference, and the table in section 2.

## Discrepancies found while writing this document

- None open. The earlier discrepancies (contract history label, `docs/billing.md` "one unit per distinct card list", the `DevBillingProvider` docstring) were fixed in the docs and the code comments.
