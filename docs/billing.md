# Search quota and subscriptions

The web API limits how many cards a caller may compare per day and sells larger
allowances as monthly Stripe subscriptions. The MCP server is not affected.

## How searches are counted

- One unit is one **distinct card per day**. Searching the same card again the
  same day is free, whatever the other parameters (edition, in-stock toggle,
  shop selection, reload, shared link). `Delver of Secrets // Insectile
  Aberration` and `Delver of Secrets` are one card (the front face is the key).
- A single-card search is charged only when the caller received offers.
  `no_results`, `failed`, `no_shops`, validation errors and server errors are
  free. A bulk list is charged on every successful run, even when no card had
  an offer.
  A search the client aborted is not charged either, best effort: only when
  the disconnect is visible to the server before the charge is made.
- The quota day is the calendar day in `CZ_MTG_QUOTA_TZ` (default
  `Europe/Prague`); limits reset at local midnight.
- Charging happens after the search, never while a database transaction is
  open. Parallel distinct searches cannot exceed the limit; racing requests may
  both be rejected.
- `POST /v1/decklists/optimize` is the bulk search ("hromadné hledání" in the
  UI). It draws on the same daily allowance as card searches: one bulk
  search costs one unit (one unit per distinct card list, where the list is
  the cards together with their quantities: the same cards with other
  quantities are another list; changing strategy or shops on the same list
  is free), whatever the number of cards. It is `401` without login and `402 plan_required`
  on tiers with no bulk access (`bulk_max_cards` 0). A list with more distinct card names than the
  plan allows is `402 bulk_too_large` (body has `max_cards`), checked after
  parsing and before the daily limit; nothing is searched or charged.
- Each tier has a shop set. The effective shops of a request are
  (requested `shops`, or all configured shops when omitted) intersected with the
  plan's shops, then `exclude_shops`. Locked shops are dropped silently when at
  least one requested shop is allowed. If `shops` is given, non-empty, and none
  is allowed the answer is `402 plan_required` ("shop not available on this
  plan") before any search; nothing is charged. A plan shop that is disabled in
  config simply drops out. This applies to `GET /v1/cards/compare`,
  `GET /v1/cards/search` and `POST /v1/decklists/optimize`.

| Tier | Who | Searches / day (cards + bulk) | Shops | Bulk access | Max cards per bulk | Cart | Price |
|------|-----|-------------------------------|-------|-------------|--------------------|------|-------|
| `anonymous` | no login, or logged in with an unverified email (keyed by IP) | 2 | `cernyrytir` | no | 0 | no | free |
| `free` | logged in, verified email | 10 | `cernyrytir`, `rishada`, `mtgspot` | yes | 10 | no | free |
| `premium` | subscriber | 100 | all | yes | 100 | planned (display only) | 3.00 USD / month |

The anonymous bucket is the client IP, HMAC-hashed with `CZ_MTG_QUOTA_HASH_SECRET`
(IPv6 by its /64, IPv4-mapped IPv6 as IPv4); the raw address is never stored.
Unverified accounts count as anonymous so throwaway accounts do not mint
allowances. A maintenance pass runs at startup and every 24 hours: anonymous
rows older than yesterday are deleted, and user rows are kept as search history
(`GET /v1/account/searches`) for 90 days, then deleted (charging only ever looks
at the current quota day, so the purge cannot change it). The same pass removes
expired sessions and used or expired verification / reset tokens older than 7
days.

Ads after a search are planned (full without an account, shortened with an
account, none on Premium) and are not shown during the beta. The plan field is
`ads` (`full` / `short` / `none`) in `GET /v1/billing/plans`; no behaviour
depends on it.

Open beta: `CZ_MTG_BETA_FREE_PREMIUM=true` gives the `free` tier Premium's
`daily_searches`, all shops and `bulk_max_cards` (the tier keeps its id, name,
price and `ads`); `GET /v1/quota` and `GET /v1/billing/plans` report the raised
values. `CZ_MTG_QUOTA_FREE_PER_DAY` / `CZ_MTG_QUOTA_FREE_SHOPS` still win when
set. Anonymous and unverified callers are unchanged.

`CZ_MTG_QUOTA_ENABLED=false` switches the whole feature off: no database
access in the search path, no shop restriction, no bulk limits, `quota: null`
(`GET /v1/quota` then returns `"shops": null`).

## Configuration

| Variable | Meaning | Default |
|----------|---------|---------|
| `CZ_MTG_QUOTA_ENABLED` | Master switch (`false`/`0`/`no`/`off` disable) | `true` |
| `CZ_MTG_QUOTA_ANON_PER_DAY` | Anonymous units per day: cards plus bulk lists (positive int) | `2` |
| `CZ_MTG_QUOTA_FREE_PER_DAY` | Verified free-account units per day: cards plus bulk lists | `10` |
| `CZ_MTG_QUOTA_ANON_SHOPS` | Comma-separated shop ids open to anonymous callers (unknown id or empty list raises at startup) | `cernyrytir` |
| `CZ_MTG_QUOTA_FREE_SHOPS` | Comma-separated shop ids open to verified free accounts (same validation; a set but empty value fails startup) | `cernyrytir,rishada,mtgspot` |
| `CZ_MTG_BETA_FREE_PREMIUM` | `true` raises the free tier to Premium limits (open beta, see below) | `false` |
| `CZ_MTG_QUOTA_TZ` | IANA time zone that defines the quota day | `Europe/Prague` |
| `CZ_MTG_QUOTA_HASH_SECRET` | Secret for hashing client IPs. **Required in production** (any long random string, identical on every worker); when unset a random per-process secret is used and anonymous quotas reset on restart and differ per worker | random |
| `CZ_MTG_STRIPE_SECRET_KEY` | Stripe secret (or restricted) key | unset |
| `CZ_MTG_STRIPE_WEBHOOK_SECRET` | Signing secret `whsec_...` of the webhook endpoint | unset |
| `CZ_MTG_BILLING_DEV_FAKE` | Fake billing for local development only (see below) | unset |
| `CZ_MTG_PUBLIC_BASE_URL` | Frontend origin used for Checkout/Portal return URLs. Required by the web app (it refuses to start when unset); no default | none |

Billing is enabled when both Stripe variables are set. Exactly one of them
logs a warning and leaves billing disabled. Paid plan prices are constants in
`src/cz_mtg_compare/web/plans.py`; the free limits can be overridden with env.
With billing disabled, every billing route except `GET /v1/billing/plans` and
`GET /v1/billing/subscription` answers `503 {"detail": "billing not configured"}`
(`POST /v1/billing/dev/cancel` is not registered at all unless the dev fake is
the provider). All `/v1/billing/` responses carry `Cache-Control: no-store`;
`plans` and `subscription` share the `meta` rate-limit bucket, checkout,
confirm and portal the `auth` bucket.
Run production with one shared database and `CZ_MTG_QUOTA_HASH_SECRET` set.

## Entitlement

A user has a paid plan while the stored Stripe status is `active`, `trialing`
or `past_due` (access continues while Stripe retries a failed payment), the
plan resolves (a stored plan id that no longer exists, such as the former
`plus` / `pro` / `max`, degrades to the free tier; the row is not changed), and `now < current_period_end + 3 days` (failsafe if webhooks
were missed). `canceled`, `unpaid`, `incomplete`, `incomplete_expired`,
`paused` and `none` mean the free tier. Subscription state is always re-read
from the Stripe API; webhook payloads only identify what changed, so duplicate
and out-of-order events converge on the current state.

## Stripe setup

1. In the Stripe Dashboard (test mode first) copy the secret key into
   `CZ_MTG_STRIPE_SECRET_KEY`.
2. Create the product and prices (idempotent, safe to re-run):
   `CZ_MTG_STRIPE_SECRET_KEY=sk_test_... PYTHONPATH=src python scripts/stripe_setup.py`.
   It creates product `cardtutor` and prices with lookup keys
   `cardtutor_premium_monthly`.
   If an existing price differs from `plans.py` it only warns; Stripe prices
   are immutable, so reprice by creating a new price with
   `transfer_lookup_key=true`.
3. Add a webhook endpoint `{API}/v1/billing/webhook` (the public URL of this
   backend) subscribed to: `checkout.session.completed`,
   `customer.subscription.created`, `customer.subscription.updated`,
   `customer.subscription.deleted`, `invoice.paid`, `invoice.payment_failed`,
   `customer.deleted`. Put its signing secret in `CZ_MTG_STRIPE_WEBHOOK_SECRET`.
   The endpoint is CSRF-exempt and not rate limited; the signature (5 minute
   tolerance) is the proof.
4. Configure the Customer Portal (Settings > Billing > Customer portal; test
   and live separately; without it portal links fail with `502`): allow
   subscription updates and the Card Tutor price,
   cancellation at period end, payment-method updates and invoice history.
   Plan changes and cancellations happen only in the Portal.
5. Dashboard > Settings > Billing > Subscriptions and emails > retry rules:
   use short retries and "cancel the subscription" when all retries fail, since
   `past_due` keeps access.
6. Locally: `stripe listen --forward-to localhost:8080/v1/billing/webhook`;
   the `whsec_...` it prints is the local webhook secret.

Checkout requires a logged-in user with a verified email. After Checkout the
account page calls `POST /v1/billing/checkout/confirm`, so the plan is correct
before the webhook arrives. Deleting an account cancels its live subscription
immediately (no refund; `502` and the account is kept when Stripe cannot be
reached, or when a non-terminal subscription row exists while billing is not
configured); the Stripe Customer is kept for accounting. If a user pays twice
(two parallel checkouts) the later subscription wins and a warning is logged;
refunds are manual. A webhook for a subscription whose user cannot be found is
cancelled only when it carries our `metadata.user_id` (the user row is gone)
and its price is one of our plans; any other subscription on the Stripe account
is ignored and never cancelled.

## Local development without Stripe

`scripts/dev_web.py` sets `CZ_MTG_BILLING_DEV_FAKE=true` when no Stripe key is
set. The fake provider keeps state in memory, "pays" instantly, and exposes
`POST /v1/billing/dev/cancel` (registered only for this provider) to end the fake subscription. It is refused
(`create_app` raises `RuntimeError`) unless `CZ_MTG_PUBLIC_BASE_URL` is
explicitly set to `localhost`, `127.0.0.1` or `::1` (unset is refused), so a copied dev environment cannot hand out
paid plans in production. If real Stripe keys are present the flag is ignored.
`GET /v1/config` reports `billing.provider` as `stripe` or `dev`.
