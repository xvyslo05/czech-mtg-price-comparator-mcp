# Architecture

This document describes how the backend is put together: the two entry points, the module map, the main request flows, the concurrency model, every piece of process-memory state, the caches, the outbound traffic and the error handling philosophy. The card search pipeline step by step is in [`search-pipeline.md`](search-pipeline.md).

Source files: `src/cz_mtg_compare/server.py`, `__main__.py`, `service.py`, `aggregator.py`, `http_client.py`, `cache.py`, `scryfall.py`, `fx.py`, `models.py`, `credentials.py`, `adapters/__init__.py`, `adapters/base.py`, `web/main.py`, `web/app.py` (lifespan and search routes only), `web/maintenance.py`.

Verified against commit 349bea0 and later changes on this branch, on 2026-12-22.

## Two entry points, one engine

| | MCP server | Web backend |
|---|---|---|
| Console script (`pyproject.toml`) | `cz-mtg-compare-mcp` = `cz_mtg_compare.server:main`; also `python -m cz_mtg_compare` (`__main__.py` calls the same `main`) | `cz-mtg-compare-web` = `cz_mtg_compare.web.main:main` |
| Transport | stdio, `mcp.server.fastmcp.FastMCP("cz-mtg-compare")` (`server.py` `mcp`) | FastAPI app served by uvicorn (`web/app.py` `create_app`, module-level `app = create_app()`) |
| Service object | `service.py` `default_service` | the same `default_service` (`create_app(service=None)` uses it) |
| Auth, quota, DB | none | sessions, CSRF, quota, billing, feedback, DB (SQLAlchemy) |
| Account features (login, cart, watchlist) | yes (`shop_login`, `add_to_cart`, `view_cart`, `clear_cart`, `add_to_watchlist`, `shop_account_capabilities`) | no: `/v1/shops/capabilities` only reports flags; there are no cart or login routes (see the module docstring of `web/app.py`) |
| Shutdown | `server.py` `main` calls `asyncio.run(close_client())` in `finally` (a `RuntimeError` is swallowed) | the lifespan shutdown calls `await http_client.close_client()` after `engine.dispose()` |

MCP tools (`server.py`): `search_card`, `list_shops`, `lookup_card`, `optimize_decklist`, `shop_account_capabilities`, `shop_login`, `add_to_cart`, `view_cart`, `clear_cart`, `add_to_watchlist`. Each is a thin forwarder to `default_service`.

What both share: `service.py` `CardCompareService` and everything under it (`aggregator.py`, `optimizer.py`, `adapters/`, `scryfall.py`, `http_client.py`, `fx.py`, `cache.py`, `normalize.py`, `name_match.py`, `filters.py`, `editions.py`, `models.py`). `service.py` has no MCP or HTTP imports by design (its module docstring says so); keep it that way so a third transport stays possible.

What is web-only: everything under `web/` and `db/`, plus `migrations/` (Alembic). The web layer adds the quota gate around the service call, the per-IP rate limiter, sessions, billing and mail. A change to search behaviour belongs in `service.py` or below and shows up in both transports.

`web/main.py` `main` refuses to start without `CZ_MTG_PUBLIC_BASE_URL` (`SystemExit`), then runs `uvicorn.run("cz_mtg_compare.web.app:app", ..., proxy_headers=True, forwarded_allow_ips=CZ_MTG_TRUSTED_PROXIES or "127.0.0.1", server_header=False)`. Defaults: host `127.0.0.1`, port `8080`. `create_app` repeats the `CZ_MTG_PUBLIC_BASE_URL` check (when neither `db_settings` nor `auth_settings` is injected) because the app can also be started as `uvicorn cz_mtg_compare.web.app:app` directly. Operating notes: [`../production.md`](../production.md).

## Module map

Package `src/cz_mtg_compare/`.

| Module | Responsibility | Key symbols | Depends on |
|---|---|---|---|
| `__init__.py` | `__version__` from package metadata (`"0+unknown"` from a bare source tree) | `__version__` | stdlib |
| `__main__.py` | `python -m cz_mtg_compare` runs `server.main` | | `server` |
| `server.py` | MCP entry point and tool definitions | `mcp`, `main`, the tool functions | `service`, `http_client.close_client`, `models`, `optimizer`, `scryfall` |
| `service.py` | Transport-agnostic facade: name resolution via Scryfall, central name and edition filters, bulk name resolution for decklists, account-feature gating | `CardCompareService` (`compare_card`, `search_card`, `resolve_card`, `suggest_game_card`, `optimize_decklist`, ...), `default_service`, `is_game_card`, `shop_listed_name`, `require_capability` | `aggregator`, `optimizer`, `scryfall`, `name_match`, `editions`, `credentials`, `adapters.base` |
| `aggregator.py` | Fan-out of one query over the adapters, per-(shop, query) result cache, offer sanitizing (`_sanitize_offers`), circuit breaker, per-shop timeout, per-shop status | `Aggregator` (`search`, `search_with_status`), `_Breaker`, `_sanitize_offers`, `PER_SHOP_TIMEOUT_S`, `CACHE_TTL_S` | `adapters`, `cache`, `filters`, `http_client` (`is_same_site`, `describe_error`), `models` |
| `adapters/__init__.py` | Registry of default adapters, `CZ_MTG_DISABLED_SHOPS`, Cardmarket gating | `build_default_adapters`, `DISABLED_SHOPS_ENV` | all adapters |
| `adapters/base.py` | Adapter ABC, soft deadline, partial marker, account-feature defaults | `ShopAdapter`, `Deadline`, `SOFT_DEADLINE_S`, `PartialMarker`, `partial_marker`, `AccountFeatureNotSupported` | `models` |
| `adapters/<shop>.py` | One adapter per shop (own ticket: adapters doc) | `<Shop>Adapter.search` | `http_client`, `normalize`, `fx`, `models` |
| `optimizer.py` | Decklist optimizer (own ticket: optimizer doc) | `DecklistOptimizer`, `DecklistOptimization`, `unique_decklist_entries` | `aggregator`, `decklist`, `name_match`, `filters` |
| `decklist.py` | Decklist text parser (own ticket) | `parse_decklist`, `DecklistError` | |
| `cache.py` | In-memory TTL cache | `TTLCache` (`get`, `set`, `get_or_compute`) | stdlib |
| `http_client.py` | Shared `httpx.AsyncClient`, User-Agent, per-host concurrency, pacing, 429 pauses | `get_client`, `close_client`, `host_slot`, `pause_host`, `pause_recorded`, `HostPaused`, `PAUSE_WAIT_MAX_S`, `describe_error`, `build_user_agent`, `is_same_site` (https and same-site check for offer links), `HOST_MIN_INTERVAL_S` | `httpx` |
| `scryfall.py` | Throttled Scryfall client with on-disk JSON cache | `ScryfallClient`, `CardInfo`, `CardPrint` | `http_client` |
| `normalize.py` | Parsers shared by adapters: prices, stock, condition, language, edition, card-name suffixes | `parse_price_czk`, `parse_stock_qty`, `normalize_condition`, `normalize_language`, `normalize_edition`, `strip_card_suffixes` | `models` |
| `name_match.py` | Strict card-name matching (pure functions) | `normalize_name`, `offer_matches`, `unresolved_offer_matches`, `strip_decorations` | stdlib |
| `filters.py` | Non-playable and tournament-illegal offer filters | `filter_playable`, `is_non_playable`, `is_tournament_illegal` | `models` |
| `editions.py` | Edition matching across shop wordings | `edition_matches`, `edition_tokens` | stdlib |
| `fx.py` | CZK conversion: CNB daily rates, env overrides, static fallbacks | `rate_to_czk`, `rate_to_czk_nolive`, `published_rate_to_czk` (`GET /v1/fx`), `STATIC_DEFAULTS`, `ENV_VARS` | `http_client` |
| `models.py` | Pydantic data model | `Offer`, `SearchQuery`, `SearchResult`, `ShopSearchResult`, `SearchError`, `ShopStatus`, `Condition`, `ShopId`, `ALL_SHOPS` | `normalize` (lazy import inside validators) |
| `credentials.py` | Per-shop login credentials for account features, optional 1Password (`op://`) references | `credentials_for`, `has_credentials`, `CredentialError` | stdlib |
| `db/` | Async SQLAlchemy engine and ORM models (web only) | `create_engine_from_settings`, `session_factory_from_engine` | |
| `web/` | FastAPI surface (one line each below) | `create_app`, `app` | everything above |

`web/` modules, one line each: `app.py` routes, error handlers, middleware wiring, lifespan, auth routes; `main.py` console script; `lang.py` language of mails and return pages (`?lang=`); `auth_config.py` cookie settings; `auth_schemas.py` / `schemas.py` request and response schemas; `sessions.py` / `middleware.py` session cookies, session loading, CSRF; `passwords.py` argon2 hashing; `email_verification.py` / `password_reset.py` token lifecycles; `oauth_config.py` / `oauth_google.py` Google sign-in; `mailer.py` SMTP mail and `MailBudget`; `quota.py` daily search quota and the reserve/run/charge flow; `plans.py` subscription tiers; `billing.py` / `billing_provider.py` / `stripe_client.py` billing; `feedback.py` feedback storage and GitHub mirror; `rate_limit.py` per-process sliding-window limiter; `hardening.py` body size cap, security headers, the 500 middleware (`UnhandledErrorMiddleware`), validation error handler; `client_ip.py` client address; `catalog.py` static shop metadata for `/v1/shops/catalog`; `account.py` account erasure; `startup_guard.py` production config checks; `maintenance.py` periodic cleanup.

Shop ids: `models.py` `ShopId` (Literal) and `ALL_SHOPS` list 21 ids. `build_default_adapters` instantiates 12 of them unconditionally plus `cardmarket` when its credentials exist. Eight ids have adapter code but are commented out of the default list (comments in `build_default_adapters`): `magicmadhouse` (Cloudflare blocks the TLS fingerprint), `jkentertainment` (the shop dropped MTG singles), `bazaarofmagic` (with the honest User-Agent Cloudflare answers 429 after the first request), `spellenwinkel` (no Magic singles; same 429 finding), `playin` (the shop's terms of sale restrict automated access), `magicstore` (HTTP 403 to every request from the production server, since 2026-12-21), `axionnow` and `threeforone` (HTTP 429 on product pages from the first request, since 2026-12-26). `bazaarofmagic` and `spellenwinkel` are both served by `BazaarGamesAdapter`. `web/catalog.py` marks `bazaarofmagic`, `magicstore`, `axionnow` and `threeforone` with the notice `long_term_unavailable` while they are not enabled (catalog details: adapters doc). `Offer.shop` is typed `ShopId`, so a new adapter needs its id added to `ShopId` and `ALL_SHOPS`, and should get a row in `web/catalog.py` `_SHOP_METADATA` (see Changing this safely).

## Request flows

### One card search (HTTP, `GET /v1/cards/compare`; `/v1/cards/search` is the same minus diagnostics)

```
client
  |  middleware, outermost first: SecurityHeaders -> UnhandledError -> BodySizeLimit
  |                               -> RateLimit -> SessionLoader -> CSRF -> route
  v
web/app.py compare_card
  |  quota.enabled == False -> run(shops) directly
  |  quota.enabled == True  -> svc.resolve_card(name)   (Scryfall exact, then fuzzy; 5 s total)
  |                            quota.gate(): reserve -> run(effective shops) -> charge
  v
CardCompareService.compare_card(name, card=<resolved or _UNSET>)
  |  1. resolve_card if card not passed in
  |  2. pick query_name (typed, or Scryfall-confirmed shop-listed name) and extra_names
  |  3. start in background: _name_targets(card)   (printed names, Scryfall)
  |                          _edition_codes(card)  (printings, only if edition given)
  v
Aggregator.search_with_status(SearchQuery, shops, exclude_shops, extra_names)
  |  select adapters; none left -> status "no_shops"
  |  asyncio.gather over adapters -> _search_shop(adapter, [query, *extra queries])
  |      breaker: cache-only? skip? trial? wait for trial?  (see Circuit breaker)
  |      per sub-query: TTLCache.get_or_compute(key, fetch)
  |          fetch = asyncio.wait_for(adapter.search(query), PER_SHOP_TIMEOUT_S)
  |              adapter -> get_client() + host_slot(host) -> shop HTTP -> parse -> Offer list
  |      _sanitize_offers (price > 0, https link on the shop's host), then
  |      filter_playable (unless include_non_playable), build ShopSearchResult
  |      merge sub-queries (dedupe), record breaker outcome
  |  sort offers by (price_czk, shop); overall status success/partial/no_results/failed
  v
back in compare_card: await name targets / edition codes (failures fail open)
  |  filter offers by name (resolved: offer_matches; unresolved: unresolved_offer_matches)
  |  filter offers by edition (edition_matches), recompute per-shop counts and status
  |  result.requested_name = typed name
  v
route: CompareResponse(**result, quota=...)   charge only if offers were found (chargeable)
       (`GET /v1/cards/compare` and `/search` reject a name over `MAX_NAME_LENGTH` = 120 with 422 before this)
```

MCP `search_card` takes the same path from `CardCompareService.search_card`, which calls `compare_card` and returns `result.offers`.

### Decklist optimization stream (outline only; details in the optimizer doc)

```
POST /v1/decklists/optimize/stream  (web/app.py optimize_decklist_stream)
  |  bulk_precheck -> unique_decklist_entries (unique-card cap, total-card cap -> 400)
  |  quota enabled: quota.reserve(kind="decklist") + acquire_run (one running bulk search per subject),
  |                 a denial is a plain JSON response; quota disabled: quota.deny_bulk (login required)
  |  StreamingResponse(events(), application/x-ndjson)
  v
events(): task = svc.optimize_decklist(..., on_progress=queue.put_nowait)
  |  yield {"event":"start","total":N,"cards":[names]}
  |  CardCompareService._resolve_decklist_names: one Scryfall collection call + exact fallbacks
  |  DecklistOptimizer.optimize: one aggregator.search_with_status per unique card,
  |      at most MAX_CONCURRENT_CARDS (6, CZ_MTG_OPTIMIZE_CONCURRENCY) cards at once
  |  every finished card -> yield {"event":"card","done","total","name","offers"}
  |  failure -> {"event":"error","detail":"search failed"}   (the plain endpoint checks the unique-card cap before the quota gate too)
  |  success -> quota.charge (shielded from cancel) -> yield {"event":"result","data",...,"charged"}
  v
finally: release run slot; cancel the optimizer task if the client went away
         (`_SlotReleasingStreamingResponse` also releases the slot when the client leaves before `events()` starts)
```

### Startup and shutdown

```
process start
  import cz_mtg_compare.web.app
    import service.py        -> default_service = CardCompareService()
                                 Aggregator() -> build_default_adapters()   (reads CZ_MTG_DISABLED_SHOPS, MKM_* env)
                                 DecklistOptimizer(aggregator), ScryfallClient() (tries to create the cache dir; an OSError only disables the disk cache)
    http_client import       -> USER_AGENT computed, HOST_MIN_INTERVAL_S parsed (invalid env fails here)
    app = create_app()       -> settings from env, check_production_config, middleware, routes
uvicorn lifespan startup (_lifespan in create_app)
    engine = create_engine_from_settings; app.state.session_factory
    await run_maintenance(...)                      # once, awaited before serving
    maintenance = create_task(maintenance_loop())   # sleeps MAINTENANCE_INTERVAL_S (24 h) first, then run_maintenance, forever
serving
lifespan shutdown
    maintenance.cancel(); await gather; await engine.dispose()
    await http_client.close_client()
```

`web/maintenance.py` `run_maintenance` deletes `SearchUsage` rows older than `SEARCH_HISTORY_RETENTION_DAYS` (90) before the current quota day, expired sessions, used or expired verification and reset tokens older than `TOKEN_RETENTION_DAYS` (7), unverified accounts without a Google identity older than `UNVERIFIED_ACCOUNT_RETENTION_DAYS` (7, via `delete_user_account`), calls `quota.cleanup_anonymous` when the quota is enabled, and then `scryfall.prune_cache()` (a thread; any exception is logged, never raised). The startup pass is called with `prune=False` (a large cache must not eat into the deploy health window), so the prune runs only in the daily loop. A `SQLAlchemyError` inside the first block is logged and swallowed (`"maintenance skipped"`); `maintenance_loop` swallows any exception per pass. The first call in the lifespan is not wrapped: a non-SQLAlchemy exception (or an error in `cleanup_anonymous`) there aborts startup.

## Concurrency model

Everything is asyncio on one event loop. Blocking work is pushed to threads explicitly: SMTP sending (`asyncio.to_thread` in `web/mailer.py`), argon2 hashing (`web/app.py` `_hash_work`, at most `_PASSWORD_WORK` = 2 at a time), and the `fewest_shops` subset search in the optimizer. The 1Password CLI call in `credentials.py` is a blocking `subprocess.run` (timeout `_OP_READ_TIMEOUT_S` = 10 s); it runs on the first use of a reference, normally for an account feature. The adapters that log in (`rishada`, `blacklotus`, `najada`, `tolarie`, `untap`) call `credentials_for` through `asyncio.to_thread`, so it never blocks the event loop. One search-path exception to "credentials are for account features": `adapters/rishada.py` `search` logs in first when `has_credentials("rishada")` is true; a failed login is remembered for `LOGIN_RETRY_AFTER_S` = 600 s (`_login_retry_at`), during which the search runs anonymously instead of retrying the login every time.

### Shared HTTP client (`http_client.py`)

- `get_client()` lazily creates one `httpx.AsyncClient` (guarded by `_client_lock`) with the `USER_AGENT`, `Accept-Language: cs-CZ,cs;q=0.9,en;q=0.8`, `follow_redirects=True`, `max_redirects=MAX_REDIRECTS` (5), `http2=True`, timeout `DEFAULT_TIMEOUT` = `httpx.Timeout(10.0, connect=5.0)`, a request event hook and a response event hook (below). Every adapter, Scryfall, the CNB FX fetch and the GitHub feedback mirror use it. Stripe (`web/stripe_client.py`) and the Google OAuth JWKS fetch (`web/oauth_google.py`) build their own short-lived `httpx.AsyncClient` instead.
- The client is bound to the event loop it was created on. The tests close it after every test (`tests/conftest.py` `_reset_http_client`); in production there is one loop.
- Per-adapter timeout overrides: only `adapters/magicstore.py` passes its own `timeout` (`_SHOP_TIMEOUT` = `httpx.Timeout(18.0, connect=5.0)`). The same adapter bounds its own Scryfall name lookup with `SCRYFALL_TIMEOUT_S` (6.0) and falls back to the typed name. `ScryfallClient.popular_containing` passes `POPULAR_TIMEOUT_S` (8.0). `fx._fetch_cnb` passes `REQUEST_TIMEOUT_SECONDS` (5.0) and also wraps the whole fetch in `asyncio.timeout(5.0)`.

Safety rules of the shared client (no adapter has to do anything):

- **https and same site.** `_on_request` runs for every hop of a redirect chain and sees the URL httpx really sends. It remembers the first host in `request.extensions` and requires every hop to be https on the same site: the same host, or one a subdomain of the other, a leading `www.` ignored (`is_same_site` in either direction, so a subdomain may redirect to its parent). Anything else raises `UnsafeResponse` before the request is sent and logs a warning `blocked request to <host> (started at <host>)`. A first request over plain http is refused too. With `follow_redirects=False` a 3xx is returned untouched.
- **Size cap.** `_on_response` reads the decoded body and stores it on the response (so `.text` and `.json()` work as usual); above `MAX_RESPONSE_BYTES` (8 MiB) it raises `UnsafeResponse`. Redirect bodies are capped too. The check runs per received chunk, so one decompressed chunk can briefly be larger than the cap. Every response of this client is therefore read in full; `client.stream` does not stream.
- **`UnsafeResponse`** is an `httpx.HTTPError` but not an `httpx.TransportError` or status error, so a shop search reports `adapter_error` and it never counts toward a breaker.
- **Log level.** `http_client` sets the `httpx` logger to `WARNING`: httpx would otherwise log every outgoing URL, searched names included, at INFO.

### Per-host concurrency, pacing and 429 pauses

`host_slot(host)` is an async context manager that adapters (and Scryfall, FX) wrap around each request. It:

1. normalizes the host (`normalize_host`: lowercase, leading `www.` dropped), so `blacklotus.cz` and `www.blacklotus.cz` share one slot;
2. takes the host's `asyncio.Semaphore(PER_HOST_CONCURRENCY)`; `PER_HOST_CONCURRENCY = 3`;
3. calls `_pace(key)`: waits (under a per-host lock, so waiters queue one interval apart) until both the Retry-After pause (`_pause_until`) and the next allowed start (`_next_start`) have passed, then reserves `now + interval` as the next start. While more than `PAUSE_WAIT_MAX_S` = 5.0 s of a 429 pause is left it raises `HostPaused` instead (nothing is sent).

The slot is held for the whole body of the `async with`, so keep only the request itself inside it.

Pacing: `HOST_MIN_INTERVAL_S` is the minimum seconds between two request STARTS per host. Defaults (`_load_host_intervals`): `axionnow.com` 0.5, `shop.threeforonetrading.com` 0.5, `gateway.mtgspot.pl` 0.25, `untap.cz` 0.25, `magicstore.it` 0.5 (the shop's search pages are about 1 MB); any other host has no pacing. `CZ_MTG_HOST_MIN_INTERVAL` (`host=seconds,host=seconds`) overrides entries; an entry with `0` switches pacing off for that host; a malformed value raises `ValueError` at import time. Keys must be bare hosts (no scheme, no `www.`): `tests/test_http_pacing.py` checks that every literal `host_slot("...")` key in `adapters/` is a bare host and that every default paced host matches an adapter key.

429 handling: the shared client's `_on_response` hook calls `pause_host(host, _retry_after_s(Retry-After header))` for any 429 on any request through the shared client. `_retry_after_s`: header as seconds or HTTP-date; missing or unparseable gives `RETRY_AFTER_DEFAULT_S` = 5.0; capped at `RETRY_AFTER_MAX_S` = 30.0; a date in the past gives 0. `pause_host` also stamps `_pause_recorded_at`; `pause_recorded(host)` is true for `_PAUSE_RECORD_TTL_S` = 120.0 s afterwards (no caller in the package today). The pause only affects requests not yet sent. A pause of at most 5.0 s is waited out; a longer remainder raises `HostPaused` (an `httpx.HTTPError`, not a `TransportError`), also for a request already waiting inside `_pace` when it wakes and re-reads `_pause_until`. The pacing interval queue is never cut by this. Each 429 logs one WARNING with the host, the raw `Retry-After` (truncated) and the applied pause, never the path or query. `describe_error` formats an exception for logs (class name; plus status and host for an HTTP status error).

### Timeouts, soft deadline

| Layer | Value | Symbol | Effect |
|---|---|---|---|
| Per HTTP request (shared client) | 10 s, connect 5 s | `http_client.DEFAULT_TIMEOUT` | `httpx` timeout exception, shop counted as `adapter_error` (a `ReadTimeout` with the message `READ_TIMEOUT_MESSAGE`) |
| Soft deadline of one adapter search | 10.0 s | `adapters/base.py` `SOFT_DEADLINE_S` | adapters stop starting further pages/detail fetches and return what they have; marks the result partial |
| Hard per-shop timeout | 20.0 s | `aggregator.py` `PER_SHOP_TIMEOUT_S` | `asyncio.wait_for` around `adapter.search`; reported as `error.code == "timeout"` |
| One Scryfall request | 4 s from the moment it is sent | `scryfall.py` `REQUEST_TIMEOUT` (not `popular_containing`) | a failed lookup; starts the Scryfall backoff |
| Scryfall throttle queue | 3 s | `scryfall.py` `QUEUE_WAIT_MAX_S` | `ScryfallBusy`, nothing is sent, no backoff |
| Scryfall name resolution | 5.0 s for exact+fuzzy together, queueing included | `service.py` `SCRYFALL_LOOKUP_TIMEOUT_S` | fails open for this caller only; no backoff |

`Deadline` (`adapters/base.py`) is created at the start of an adapter's `search`; `passed()` and `gather()` mark the current `PartialMarker` (a `ContextVar`, `partial_marker`) so the aggregator can see that the result is incomplete even though, on Python 3.11 (`requires-python >= 3.11`), `wait_for` runs the adapter in a task with a copied context (later versions run it in the calling task; the marker is a shared mutable object so both work). Adapters that use `Deadline()`: `axionnow`, `bazaargames`, `blacklotus`, `cernyrytir`, `magicmadhouse`, `magicstore`, `manaleak`, `threeforone`, `untap` (`bazaargames`, `magicmadhouse` and `blacklotus` use it to stop their detail enrichment: `Deadline.gather` cancels what is still running when the budget is spent and the offers keep their listing data; `blacklotus` additionally caps detail fetches at `MAX_DETAIL_FETCHES` = 8). A partial result is cached for `PARTIAL_CACHE_TTL_S` = 60 s instead of `CACHE_TTL_S`. An adapter that fetched nothing in time raises `TimeoutError` (example: `threeforone`), which surfaces as `timeout`, not as "no offers".

### Circuit breaker (`aggregator.py` `_Breaker`)

One `_Breaker` per shop per `Aggregator` instance (fields `failures`, `last_counted_at`, `opened_at`, `trial_in_flight`, `trial_event`).

States:

- closed: `opened_at is None`; every search passes.
- open: `opened_at` set and `now - opened_at < cooldown`; searches are skipped (reported as `unavailable`).
- half-open: cooldown over; exactly one request is admitted as the trial (`trial_in_flight = True`, a fresh `asyncio.Event` in `trial_event`). `_admit` returns `pass`, `trial`, `wait` or `skip`.
- waiting: a non-cached request that finds the trial in flight gets `wait` and sleeps in `_wait_for_trial` on that trial's event (each trial has its own, so a newer trial's event is never confused with an older one). Ending a trial (`release_trial`: success, failure, neutral, cancellation) and closing the breaker set the event. If the breaker closes (late success) while a trial is still in flight, the old event is set to wake the current waiters and the running trial gets a fresh `asyncio.Event` in `trial_event`, so later waiters wait for the trial's real end. `_wait_for_trial` cannot starve the event loop: if after a wake `_admit` still says `wait` on the very event it just waited on (unreachable while every trial in flight has an unset event), it yields (`await asyncio.sleep(0)`) before looping. The waiter then asks `_admit` again: closed -> goes to the shop normally; trial failed (reopened, cooldown running) -> skipped as `unavailable` (`duration_ms` 0, adapter not called); neutral or cancelled trial (still open, cooldown over, nobody in flight) -> one waiter becomes the new trial and the rest keep waiting. A waiter gives up after `TRIAL_WAIT_S` (= `PER_SHOP_TIMEOUT_S`, 20 s, measured in total on the event loop clock, not the injectable one) and is skipped as `unavailable`. Cache-only (slow-shop) and fully cached requests never wait. Why: the optimizer runs six cards at once; with skip-while-trial the first card became the trial and the other cards of the list came back `unavailable` instantly.

Thresholds (`Aggregator.__init__` arguments override the env): `DEFAULT_FAILURE_THRESHOLD` = 3 (`CZ_MTG_SHOP_FAILURE_THRESHOLD`, positive integer), `DEFAULT_COOLDOWN_S` = 900.0 (`CZ_MTG_SHOP_COOLDOWN_S`, positive finite number), `BREAKER_BURST_WINDOW_S` = 5.0. Invalid env values raise `ValueError` when the `Aggregator` is constructed (at import time for `default_service`).

What counts (one logical shop search = one breaker outcome, `_search_shop`):

- Each sub-query (typed name plus `extra_names`) is classified in `_search_one_with_status`: `cached` (served from the cache), `success`, `fault`, or `neutral`. Folding: any `success` wins, else any `fault`, else `neutral`. A search whose sub-queries were all cached does not touch the breaker at all (it is not even admitted: cached offers are served while the breaker is open).
- `fault` = `_is_shop_fault(exc)`: walking the `__cause__`/`__context__` chain, the first `httpx.TransportError` (connect/read timeouts, protocol errors) is a fault; the first `httpx.HTTPStatusError` is a fault only for status >= 500 or 429. Parse errors, other 4xx and anything else are neutral. The outer `asyncio.TimeoutError` of `wait_for` is neutral (it can reflect our own load). A real 429 counts, pause or not (`_is_paused_429` is no longer called); `HostPaused` (nothing was sent) is neutral.
- Confirmed-name rule: `search_with_status(..., count_faults=False)` turns a `fault` outcome into `neutral`; successes count as always (a failing half-open trial keeps the breaker open for only `UNCONFIRMED_TRIAL_COOLDOWN_S`, 60 s, instead of the full cooldown). `compare_card` passes `True` only when the name sent to the shops equals, ignoring case and accents, the resolved card's name or shop-listed name (`service._is_confirmed_name`); the optimizer passes `True` for resolved entries (and when it runs without a resolver). `Aggregator.search` keeps the default `True`. While Scryfall is unavailable few names are confirmed, so breakers rarely open and searches wait for the shop timeouts.
- `neutral` neither counts nor resets the failure counter. `success` resets everything (`failures = 0`, `last_counted_at = None`, closes the breaker).
- Late success (`_record`): a non-trial request admitted before the breaker opened that ends with `success` while it is open closes it and wakes the waiters (requests that were in flight when a short outage ended would otherwise leave the breaker open for the whole cooldown). Late `fault` and `neutral` results are still ignored while open. A trial still in flight keeps its flag (and gets a fresh event, see the waiting bullet) and records normally when it ends.
- Local outage rule (`_search_shop`): `Aggregator._last_answer_at` holds when any shop last gave an HTTP answer (injectable `self._time`): set when a fetched sub-query succeeds and when one fails with an `httpx.HTTPStatusError` in its chain (a response arrived, whatever the status). A shop search whose folded outcome is `fault` is recorded as `neutral` instead (one INFO log line, shop id only) when every fault among its fetched sub-queries is a transport fault (`_is_transport_fault`: `httpx.TransportError` in the chain, not an HTTP status; the sub-query outcome is `transport_fault`), the `search_with_status` call selected two or more shops (`several_shops`), and no shop answered since this request was sent (`_last_answer_at is None or _last_answer_at < sent_at`, `sent_at` taken just before the sub-queries are fetched, after any waiting). Reason: when our own network cannot connect (a DNS resolver hang, for example) every shop looks down at once; that says nothing about the shops. HTTP 5xx/429 faults always count, and a single-shop search keeps counting transport errors. The comparison is strict, so a shop that answered in the same instant counts as an answer. The decision is taken only after every shop of the same `search_with_status` call has finished fetching: that call creates one `_Round` (`pending` = number of shops, `fetched` event) when it selects several shops, and every `_search_shop` calls `round.done()` exactly once on every exit path (cache-only or skip return, after its sub-queries, exception or cancellation; always before it waits), and also before it waits for another search's half-open trial: that trial may itself be waiting for its own round, and two searches would otherwise wait on each other until `TRIAL_WAIT_S`; the price is that such a shop's later answer does not count for this round (the lenient side: the fault is then treated as local). A shop that would be downgraded awaits `round.fetched` (bounded by `TRIAL_WAIT_S + PER_SHOP_TIMEOUT_S + 1`; on timeout it decides with what is known) and then re-checks `_last_answer_at < sent_at`: still no answer -> neutral; an answer arrived meanwhile -> the fault is recorded as usual. Without the round a shop that fails fast (connection refused, NXDOMAIN) was judged before its healthy siblings answered and never opened its breaker. A trial cancelled while it waits on the round is released without recording. The search's latency is unchanged: it waits for all shops anyway.
- Burst rule (`_record`): a fault that arrives less than `BREAKER_BURST_WINDOW_S` after the previously counted fault (and while closed) is ignored. One wave of concurrent searches (for example a 100-card decklist) therefore counts once. The window is anchored on the last COUNTED fault, not sliding.
- Opening: when `failures >= threshold`, or when a trial fails, `opened_at = now` (a warning `shop <id> unavailable: circuit open` is logged on the closed-to-open transition only).
- A late fault or neutral result from a request admitted before the breaker opened is ignored (`_record` returns when `opened_at` is set and the call is not the trial); a late success closes the breaker (see the Late success bullet).
- If the trial is cancelled (`BaseException` in `_search_shop`) the trial flag is released without recording.
- A neutral trial (for example a parse error or a 4xx) releases the trial flag but leaves `opened_at` unchanged: the cooldown has already elapsed, so the very next request is admitted as another trial. Only a success closes the breaker and only a fault restarts the cooldown.
- Multi-name searches (`extra_names`): one outcome for the whole shop search, taken from what is reported. If the merged result is an `error` (every sub-query failed, or one failed and the others found no offers) the outcome is `fault` when any fetched sub-query was a fault, else `neutral`, never `success`; otherwise any fetched `success` wins as above.

How a skipped shop is reported: `ShopSearchResult(status="error", offer_count=0, duration_ms=0, error=SearchError(code="unavailable", message="Shop temporarily unavailable"))`, and `Aggregator._last_status` gets `last_error = "Unavailable: Shop temporarily unavailable"`, which `GET /v1/shops` shows. Shops skipped by the breaker are excluded from the overall status computation (`queried` list in `search_with_status`), so a skipped shop does not turn `success` into `partial`; if every selected shop is skipped the overall status is `failed` (zero failures equals zero queried shops). The optimizer folds `unavailable` into its `shop_status` (`"unavailable"` if any card saw it for that shop).

## Process-memory state (deployment must run exactly one process)

State that lives only in the Python process. With more than one worker or replica each process has its own copy: caches miss, breakers open independently, per-process limits multiply, and in-memory counters disagree. `docs/production.md` states the deployment rule (one uvicorn process); the table shows what breaks otherwise.

| State | Where | Cap | Lifetime | With more than one process |
|---|---|---|---|---|
| Per-(shop, query) offer cache | `aggregator.py` `Aggregator._cache` (`TTLCache`) | `CACHE_MAX_ENTRIES` = 5000 and `CACHE_MAX_OFFERS` = 100000 offers | `CACHE_TTL_S` = 600 s; 60 s for partial results | duplicate shop traffic, inconsistent results between requests |
| Circuit breakers | `aggregator.py` `Aggregator._breakers` | one per shop | until process exit; reset by a success | each process opens its own breaker, so the failing traffic to a shop is multiplied by the number of processes |
| Last status per shop (`/v1/shops`) | `Aggregator._last_status` | one per shop | until overwritten | `/v1/shops` shows whichever process answers |
| Shared HTTP client, per-host semaphores, locks, pacing and pause tables | `http_client.py` `_client`, `_host_semaphores`, `_host_locks`, `_next_start`, `_pause_until`, `_pause_recorded_at` | one entry per host contacted | process | per-host concurrency (3), pacing and 429 pauses apply per process, so politeness limits to shops are multiplied |
| Scryfall request throttle | `scryfall.py` `ScryfallClient._next_request_at` | | lifetime of the client | the 10 requests/second self-limit (`MIN_REQUEST_INTERVAL_S` = 0.1) is per client instance and so per process |
| Scryfall miss cache and failure memory | `ScryfallClient._misses`, keyed `(mode, lowercased name)`; modes include `exact`, `fuzzy`, `prints`, `printed-names` (404) and `printed-names-failed` (a failed printed-names lookup) | `MISS_CACHE_MAX` = 5000 (shared by all modes; expired removed, then oldest insertion) | `MISS_CACHE_TTL_S` = 3600 s; failure memory `FAILURE_MEMORY_TTL_S` = 300 s (while it lasts `printed_names` answers an empty set without a request) | harmless duplication |
| Scryfall alias map (typo to canonical name) | `ScryfallClient._aliases`, written by a fuzzy `resolve` hit | `ALIAS_CACHE_MAX` = 5000 (expired removed, then oldest insertion) | `ALIAS_CACHE_TTL_S` = 3600 s | harmless duplication; the card itself is on disk under the canonical name |
| Scryfall failure backoff | `service.py` `CardCompareService._scryfall_down_until` | 1 float | `SCRYFALL_BACKOFF_S` = 45 s after a failure | per process |
| FX rates in memory | `fx.py` `_memory_rates`, `_memory_cached_at`, `_cache_locks` | one dict | `CACHE_TTL_SECONDS` = 24 h; after a failed CNB fetch only `FAILURE_RETRY_SECONDS` = 1 h | each process refetches CNB; the disk file is shared and re-read |
| FX rates captured by adapters at construction | each adapter's `_<ccy>_to_czk` set from `fx.rate_to_czk_nolive` | | process (set once in `__init__`) | see Gotchas |
| Extra Scryfall client of `magicstore` | `adapters/magicstore.py` `_scryfall_client` creates its own `ScryfallClient()` on first use when none is injected | one | process | it has its own `_throttle` lock, miss cache and alias map, so the 0.1 s self-throttle is per client, not per process (the `api.scryfall.com` `host_slot` limit of 3 is still shared); it does not look at the service's Scryfall backoff, its lookup is bounded by `SCRYFALL_TIMEOUT_S` = 6 s |
| 1Password secret cache | `credentials.py` `_resolved_secrets` | one per distinct reference | process | per process |
| Adapter login sessions and tokens | adapter instances: `_authenticated`/`_auth_lock` (`blacklotus`, `rishada`, `tolarie`, `untap`), `_auth_token` (`najada`), `_static_token` (`untap`), `_action_id` (`playin`, refreshed from the shop) | one per adapter | process | each process logs in separately |
| Rishada login retry | `adapters/rishada.py` `RishadaAdapter._login_retry_at` | 1 float | `LOGIN_RETRY_AFTER_S` = 600 s after a failed login in `search` | per process |
| Anonymous quota attempts per IP/user | `web/quota.py` `QuotaService._attempts` (`DailyCounter`) | `MAX_COUNTER_SUBJECTS` = 100 000 (oldest dropped) | resets when the quota day changes and on restart | attempt caps multiply by the number of processes |
| One running bulk search per subject | `QuotaService._running` (`RunningGuard`) | | `RUN_SLOT_MAX_AGE_S` = 900 s | the guard does not see other processes |
| Anonymous quota subject hash secret | `QuotaSettings.hash_secret` (random per process when `CZ_MTG_QUOTA_HASH_SECRET` is unset) | | process | anonymous quotas differ per process and reset on restart (`QuotaSettings.from_env` logs a warning; `check_production_config` refuses to start in production without the secret) |
| Signup counter per IP | `web/app.py` `signup_counter` (`DailyCounter`), limit `CZ_MTG_SIGNUP_PER_IP_PER_DAY` (5) | 100 000 subjects | day, restart | limit multiplies |
| Feedback counter per sender | `web/feedback.py` `register_feedback_routes` `sender_counter` (`DailyCounter`) | 100 000 subjects | day, restart | limit multiplies |
| Per-address mail cap | `web/email_verification.py` `AddressMailCap._sent` | `max_keys` = 10 000 | rolling 24 h, restart | cap multiplies |
| Daily mail budget | `web/mailer.py` `MailBudget` (`CZ_MTG_MAIL_DAILY_BUDGET`, default 500, UTC day) | one counter | restart | budget multiplies |
| Request rate limiter | `web/rate_limit.py` `RateLimitMiddleware._buckets` | `CZ_MTG_RATE_MAX_KEYS` (10 000), LRU eviction | sliding 60 s windows | its module docstring says: per process, use a shared limiter in clusters |
| Google JWKS | `web/oauth_google.py` `AuthlibGoogleOAuthClient._jwks` | one key set | `JWKS_TTL_SECONDS` = 3600 | harmless |
| Stripe price ids | `web/stripe_client.py` `StripeClient._price_ids` | one per plan | process | harmless |
| Dev billing fake | `web/billing_provider.py` `_checkouts`, `_subscriptions` | | process | local development only |
| Argon2 work limiter | `web/app.py` `_PASSWORD_WORK` (`Semaphore(2)`) | 2 concurrent | | per process |

Not process memory (survives restarts and is shared by workers on the same machine): users, sessions, quota usage rows, feedback, billing state (database, `db/models.py`); Scryfall cache files; FX cache file.

## Caches

| Cache | Where | Key | TTL | Size cap and eviction |
|---|---|---|---|---|
| Offer result cache | `aggregator.py` `Aggregator._cache` (`cache.py` `TTLCache`) | string of `shop_id`, lowercased stripped name, lowercased stripped edition (`""` when none), `int(in_stock_only)` and `int(include_non_playable)`, joined by a vertical bar (`Aggregator._cache_key`); one entry per sub-query. `include_non_playable` is in the key because 13 adapters apply `filter_playable` inside their own `search()`, so the cached raw list depends on the flag | `CACHE_TTL_S` = 600 s; `PARTIAL_CACHE_TTL_S` = 60 s when the adapter marked the result partial (`TTLCache.set` never lets a per-entry TTL exceed the cache TTL) | `CACHE_MAX_ENTRIES` = 5000 and an offer budget `CACHE_MAX_OFFERS` = 100000 (`max_weight` with `weigh=len`: the offers of all entries together). `TTLCache.set` evicts from the oldest end: expired entries first, then the oldest while full or over the budget; a single list larger than the budget is not cached. Expired entries are also dropped lazily on `get`. |
| Scryfall disk cache | `scryfall.py`, directory `CZ_MTG_SCRYFALL_CACHE` or `~/.cache/cz-mtg-compare/scryfall` (`_default_cache_dir`) | file `{mode}-{safe-name}-{sha1(name.lower().strip())[:16]}.json` (`_cache_path`, `_key`); modes: `exact`, `fuzzy`, `printed-names`, `prints` | by file mtime: `exact` and `printed-names` 30 days (`EXACT_CACHE_TTL_S`, `PRINTED_NAMES_CACHE_TTL_S`), `prints` 7 days (`PRINTS_CACHE_TTL_S`); `exact_cached` ignores the age; `prune_cache` deletes files in the daily maintenance (`exact` only after `EXACT_PRUNE_AFTER_S` = 365 days) (details in `search-pipeline.md` section 2) | no size cap on hits besides the prune. Not-found results (including an empty `prints` list and a 404 of `printed-names`) are never written to disk (memory miss cache only). A fuzzy hit is written only as `exact-...` under the card's canonical name; the typed text goes into the in-memory alias map, so misspellings do not create files. Legacy `fuzzy-*` files from older versions are still read. The directory is created when `ScryfallClient` is constructed; an `OSError` there only logs a warning and turns the disk cache off; an unreadable, corrupted or non-object JSON file is a miss. `_default_cache_dir` is read when a client is constructed (once for `default_service`, once more for `magicstore`'s own client), not per request. |
| Scryfall miss cache (memory) | `ScryfallClient._misses` | `(mode, name.lower().strip())` | `MISS_CACHE_TTL_S` = 3600 s | `MISS_CACHE_MAX` = 5000: expired removed, then oldest insertion removed |
| FX cache | `fx.py`: memory `_memory_rates`, disk `CZ_MTG_FX_CACHE` or `~/.cache/cz-mtg-compare/fx/rates.json` (`_CACHE_FILENAME`) | currency code | `CACHE_TTL_SECONDS` = 24 h for both; a stale disk file is still used when CNB fails; a failed CNB fetch is remembered in memory for only `FAILURE_RETRY_SECONDS` = 1 h (`_cached_live_rates` calls `_remember(..., age_seconds=CACHE_TTL_SECONDS - FAILURE_RETRY_SECONDS)`), so CNB is retried after an hour | single file |
| Credential cache | `credentials.py` `_resolved_secrets` | the `op://` reference | process lifetime | |

`TTLCache.get_or_compute` has no single-flight: two concurrent identical misses both call the adapter and the second result overwrites the first. Exceptions are never cached (the cache write happens after the awaited function returns). An empty offer list is a valid cached value (`get` returns `None` only for a missing key). The cache stores the adapter's RAW list; `_sanitize_offers` and `filter_playable` build a fresh list on every call (so a caller gets its own list each time) while the `Offer` objects inside stay shared with the cache.

## Outbound traffic

| Target | Used by | Via | Notes |
|---|---|---|---|
| Shop sites and shop APIs | `adapters/*.py` | shared client + `host_slot(host)` | per-host concurrency and pacing as above. Hosts are in each adapter module (`SHOP_BASE`, `API_BASE`, `_HOST` constants); adapter details are in the adapters doc. Every offer link must be `https` on the adapter's `base_url` host or a subdomain (`_sanitize_offers`, `http_client.is_same_site`; `www.` ignored on both sides). |
| Scryfall (`https://api.scryfall.com`, `API_BASE`) | `scryfall.py` | shared client + `host_slot("api.scryfall.com")` + `_throttle` | endpoints: `/cards/named`, `/cards/collection`, `/cards/search`, `/cards/autocomplete` |
| CNB daily rates (`fx.CNB_URL`) | `fx._fetch_cnb` | shared client + `host_slot("www.cnb.cz")` | at most one fetch per 24 h per process (1 h after a failed fetch); the result is validated to contain every currency of `STATIC_DEFAULTS` |
| Cardmarket API (`api.cardmarket.com`) | `adapters/cardmarket.py` | shared client + `host_slot("api.cardmarket.com")`, OAuth1 header | only when the four `MKM_*` credentials are set |
| SMTP server (`CZ_MTG_SMTP_HOST`) | `web/mailer.py` `SmtpMailer` | `smtplib` in a thread, timeout `_SMTP_TIMEOUT_SECONDS` = 15 | not HTTP; the code does not name a provider. Whether the configured server is Resend is a deployment fact. Not verified: check the production environment. Without `CZ_MTG_SMTP_HOST`+`CZ_MTG_SMTP_FROM` a `LoggingMailer` only logs. |
| GitHub API (`https://api.github.com`, `GITHUB_API`) | `web/feedback.py` `_mirror_to_github` | shared client (so it also carries the shared User-Agent), bearer token | best effort, only when `CZ_MTG_FEEDBACK_GITHUB_TOKEN` and `CZ_MTG_FEEDBACK_GITHUB_REPO` are set; failure is logged only |
| Google OAuth (`accounts.google.com`, `oauth2.googleapis.com`, `www.googleapis.com` JWKS) | `web/oauth_google.py` | authlib client; JWKS fetch with its own `httpx.AsyncClient(timeout=10.0)` | only when the Google settings are configured |
| Stripe (`https://api.stripe.com/v1`, `STRIPE_API_BASE`) | `web/stripe_client.py` | own `httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S)`, `REQUEST_TIMEOUT_S` = 20.0 | billing is optional; see [`../billing.md`](../billing.md) |

User-Agent policy (`http_client.py` `build_user_agent`): every request through the shared client carries `CardTutor/<version> (+<contact>)`, with no exception: no adapter sends a browser User-Agent any more (`BROWSER_USER_AGENT` is gone and `magicstore` was rewritten). `tests/test_honest_user_agent.py` fails when an adapter module contains `Mozilla/` or sends another agent. The contact is `CZ_MTG_CONTACT` (a URL or an e-mail address; set it to something shop operators can reach), or else the `Homepage` project URL from the installed package metadata, or else `_FALLBACK_HOMEPAGE`. A contact containing a control character (code point below 32 or 127) is ignored, because CR/LF would break every request. `USER_AGENT` is computed once at import. Stripe uses its own `httpx.AsyncClient` and the Google token exchange uses authlib's `AsyncOAuth2Client`; this code sets no User-Agent on either.

## Error handling philosophy

Principle: one broken shop must never break a search, and no upstream detail may reach the caller.

- Per shop (`Aggregator._search_one_with_status`): any exception from an adapter is converted into a `ShopSearchResult` with `status="error"` and a fixed, safe `SearchError`:

  | `error.code` | `message` | When |
  |---|---|---|
  | `timeout` | `Shop request timed out` | `asyncio.TimeoutError` out of the `wait_for` (20 s) or raised by the adapter (`TimeoutError`) |
  | `adapter_error` | `Shop did not answer in time` | `httpx.ReadTimeout` (`aggregator.READ_TIMEOUT_MESSAGE`; the optimizer recognizes it by the message); a breaker fault |
  | `adapter_error` | `Shop request failed` | any other exception, including other httpx errors and timeouts, HTTP errors and `HostPaused` |
  | `unavailable` | `Shop temporarily unavailable` | the circuit breaker skipped the shop |

  The exception text is never put in the response (it may carry URLs, response snippets or credentials); only `describe_error(exc)` is logged (`adapter <id> failed: <ExceptionName>`, plus status and host for an HTTP status error), and the class name is kept in `ShopStatus.last_error` (the legacy `/v1/shops` and MCP `list_shops` view). `tests/test_search_diagnostics.py` asserts that secrets in the exception text do not leak.
- Overall status (`SearchResult.status`): `no_shops` (no adapter selected), `failed` (every queried shop errored, or all were skipped), `partial` (some queried shops errored), `success` (at least one offer), `no_results` (no errors, no offers). A shop with `status="success"` and zero offers is not an error.
- Fail open around Scryfall: a failed or slow Scryfall lookup never fails the search. `resolve_card` answers from the Scryfall cache or returns `None` (a failed request also starts a 45 s backoff); an unresolved search then runs with the typed name and is filtered by the typed name (details in `search-pipeline.md`). Printed names (the service's `_name_targets` honours the backoff) and edition printings fall back to English names and edition-name matching respectively. `POST /v1/decklists/check` never answers 502: a Scryfall failure, timeout or backoff leaves the unverifiable names `ok` with `card` equal to the typed name, and a failure starts the backoff.
- FX never raises: `rate_to_czk` and `rate_to_czk_nolive` catch everything and fall back to `STATIC_DEFAULTS` (unknown currencies fall back to `1.0`).
- Disk cache problems (unreadable, corrupted, unwritable files) are treated as cache misses; a write failure is logged.
- What does reach the user: input validation errors, quota and auth denials, and a few explicit 502s for Scryfall-only endpoints (`/v1/cards/autocomplete` `Autocomplete unavailable`, `/v1/cards/prints` `Prints unavailable`, `/v1/cards/lookup` `Lookup unavailable`, also while Scryfall is backing off; a lookup failure starts the backoff). Web error handlers (`web/app.py`): `ValueError` becomes `400 {"detail": ...}` where the detail text is the message only for `DecklistError` and `"invalid request"` for every other `ValueError` (pydantic `ValidationError` is a `ValueError`); `AccountFeatureNotSupported` becomes `409` with `shop` and `feature`, but that handler is never reached over HTTP (account features exist only as MCP tools; see Gotchas); request validation errors go through `web/hardening.py` `validation_error_handler`, which never echoes the input.
- Unhandled exceptions: `web/hardening.py` `UnhandledErrorMiddleware` is wired in `create_app` between `SecurityHeadersMiddleware` (outermost) and `BodySizeLimitMiddleware`. An exception no handler took becomes `500 {"detail": "internal error"}` WITH the security headers (Starlette's own `ServerErrorMiddleware` sits outside all user middleware and its 500 would carry none); only `type(exc).__name__` is logged. When the response has already started the exception is re-raised, and `ClientDisconnect` is always re-raised. `NO_STORE_PREFIXES` (`/v1/auth/`, `/v1/account/`, `/v1/decklists/`, `/v1/billing/`, `/v1/feedback`, `/v1/config`) get `Cache-Control: no-store` from the headers middleware when the route sets no policy.
- In the decklist stream, failures after the headers are sent become an `{"event": "error", ...}` line, never an HTTP error status.

## Gotchas

- `default_service` is built at import time of `service.py`: adapters are instantiated, `CZ_MTG_DISABLED_SHOPS` and the `MKM_*` variables are read once, the breaker env variables are validated, and `ScryfallClient()` creates its cache directory. Changing those env vars after import has no effect; tests build their own `Aggregator([...])` or `CardCompareService(...)`.
- Adapters capture a CZK rate at construction through `fx.rate_to_czk_nolive` (env override, else whatever the memory/disk cache holds at that moment, else the static default). In the adapters checked (`magiccorporation`, `arcanainn`, `magicstore`, `cardmarket`) that captured value is used only when a constructor override is given; otherwise `search` awaits the live `fx.rate_to_czk(...)` (cached 24 h). Check the adapter before assuming which one a shop uses.
- The aggregator cache returns the SAME `Offer` objects that were cached. Every call gets a fresh list (`_sanitize_offers` always builds one), but the offers inside are shared with the cache and with other callers; never mutate offers returned by `search_with_status` in place.
- The cache key carries `include_non_playable` (13 adapters apply `filter_playable` inside `search()`, so the cached raw list is flag dependent) and always an edition of `""` from the service (`compare_card` passes `edition=None` to the aggregator and filters centrally).
- `_sanitize_offers` drops an offer whose price is zero or less (debug log) or whose link is not https on the adapter's `base_url` host (warning with the count). A shop that starts linking elsewhere therefore loses all its offers; look for the warning `dropped N offers linking off-site`.
- The breaker is per `Aggregator` instance; a test or script that builds a second `Aggregator` has independent breakers and cache.
- A cached result is served even while a shop's breaker is open, and a successful cache hit never closes it.
- `asyncio.TimeoutError` raised inside an adapter is reported as `timeout` even if it is not the 20 s limit, and it is breaker-neutral; an `httpx.ReadTimeout` is reported as `adapter_error` and IS a breaker fault.
- `models.MAX_NAME_LENGTH` = 120 is the single limit: `/v1/cards/search`, `/compare`, `/lookup`, `/prints` and `/autocomplete` (`q`) all reject a longer name with 422 before the service runs (`SearchQuery.name` has the same limit). The MCP tools have no route validation, so an overlong name there still fails inside `SearchQuery`.
- Both entry points close the shared client on exit (`server.py` `main`, web lifespan shutdown); the client is bound to its event loop, so code that creates a second loop must not reuse `get_client()` across them.
- Not fixed on purpose, current behaviour: `AccountFeatureNotSupported` has a `409` handler in `web/app.py` that no HTTP route can reach (account features are MCP tools only); the web frontend matches some of the backend's English `detail` strings (error classification, auth messages, the feedback daily cap), so changing one of them needs the web repo changed too.
- `Aggregator.search` (list API) treats an explicit empty `shops` list as "all shops"; `search_with_status` treats it as "no shops" (`status="no_shops"`). `CardCompareService.search_card` converts `[]` to `None`; `compare_card` passes it through unchanged.
- `ScryfallClient._throttle` reserves the next start slot (one per `MIN_REQUEST_INTERVAL_S`, 0.1 s) and sleeps until it, so request starts of one client are spaced regardless of concurrency; a slot (or the end of a 429 pause, `http_client.pause_remaining`) more than `QUEUE_WAIT_MAX_S` away raises `ScryfallBusy`. One list queues at most `service.LIST_LOOKUP_CONCURRENCY` (8) per-name lookups at once. `default_service.scryfall` and the lazily created client inside the `magicstore` adapter are two clients with two throttles.
- A failed CNB fetch is remembered for `FAILURE_RETRY_SECONDS` = 1 h: for that hour prices of foreign shops use the stale disk rate (any age) or the static defaults, then CNB is tried again.
- Multi-name searches: a failed part is reported only when nothing else was found. If one name fails and another returns offers, the shop is `success` with the offers of the good part (the failure is invisible and the breaker records success).

## Changing this safely

- Add or change a shop adapter: add the id to `models.py` `ShopId` and `ALL_SHOPS`, add metadata to `web/catalog.py` `_SHOP_METADATA` (a missing row is tolerated: `_metadata` returns placeholders `(shop, "EU", "EUR", "")`), register the adapter in `adapters/__init__.py` `build_default_adapters`, add a host to `HOST_MIN_INTERVAL_S` defaults only if the shop needs pacing, and add it to `tests/test_shop_optout.py` (`UNCONDITIONAL_SHOPS`). A shop that must not be on by default is left out of `candidates` with a dated comment (and, when it is paused for a long time, added to `web/catalog.py` `LONG_TERM_UNAVAILABLE`). `tests/test_honest_user_agent.py` rejects an adapter module that contains `Mozilla/`. `web/startup_guard.py` derives its forbidden credential variables from `ALL_SHOPS`, and `web/quota.py` validates shop ids against `ALL_SHOPS`.
- Change cache TTLs or sizes: constants at the top of `aggregator.py`; tests `tests/test_aggregator_cache_and_timeout.py`, `tests/test_soft_deadline.py` (partial TTL), `tests/test_cache.py`.
- Change breaker behaviour: `aggregator.py` `_admit`, `_record`, `_wait_for_trial`, `_is_shop_fault`, `_is_transport_fault`, `_search_shop`; tests `tests/test_shop_circuit_breaker.py` (it freezes the burst window with an autouse fixture; the burst tests restore it). With the frozen test clock an answer in the same instant already counts (the comparison is strict `<`), so a test where a transport fault must count needs no special clock and no `delay_s` on the failing stub (the decision waits for the whole search); an advancing clock (a real one such as `time.monotonic`, or a stub that bumps the fake clock) is needed only to show that an answer from before `sent_at` does not count.
- Change pacing, concurrency or 429 handling: `http_client.py`; tests `tests/test_http_pacing.py`. The suite resets pacing state in `tests/conftest.py` (`_no_host_pacing`), so a new module-level table in `http_client.py` must be added to that fixture too.
- Change soft deadline behaviour: `adapters/base.py`; tests `tests/test_soft_deadline.py`.
- Add process-memory state: add a row to the table above, bound its size, and check `web/startup_guard.py` and `docs/production.md` assumptions (single process).
- Change what an offer must satisfy to be shown (price, link host): `aggregator.py` `_sanitize_offers` and `http_client.py` `is_same_site`; tests `tests/test_review_core.py`.
- Change error reporting: `models.py` `SearchError.code` is a closed `Literal`; the web client (private repo) and `docs/web-search-contract.md` depend on the codes, so a new code is a contract change.
- Add a startup or shutdown step: `web/app.py` `_lifespan` (web) or `server.py` `main` (MCP); both entry points close the shared HTTP client on shutdown, so a new resource that must outlive requests should be closed there too.
