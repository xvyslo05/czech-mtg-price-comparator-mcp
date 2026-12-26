# Shop adapters

This document covers the shop adapter layer of the backend: the `ShopAdapter` contract, how adapters are registered and exposed in the shop catalog, the shared helpers adapters use (HTTP client, pacing, soft deadline, same-site check, FX, Scryfall), a catalog of all 21 shop ids (12 enabled by default), one section per shop with the details needed to repair it when the shop changes its site, how to add a shop, and how to debug a broken one. How the aggregator, the name filter and the optimizer consume adapter output is covered in [`search-pipeline.md`](search-pipeline.md); this one only states what an adapter must deliver.

Source files:

- `src/cz_mtg_compare/adapters/base.py` (`ShopAdapter`, `Deadline`, `PartialMarker`, `AccountFeatureNotSupported`)
- `src/cz_mtg_compare/adapters/__init__.py` (`build_default_adapters`)
- `src/cz_mtg_compare/adapters/*.py` (one module per shop, `bazaargames.py` serves two shop ids)
- `src/cz_mtg_compare/models.py` (`ShopId`, `ALL_SHOPS`, `SearchQuery`, `Offer`, `Condition`)
- `src/cz_mtg_compare/aggregator.py` (only `_cache_key` and `_sanitize_offers`, the two places that constrain adapter output)
- `src/cz_mtg_compare/web/catalog.py` (`shop_catalog`)
- `src/cz_mtg_compare/http_client.py` (`get_client`, `host_slot`, pacing, `build_user_agent`, `is_same_site`)
- `src/cz_mtg_compare/fx.py` (`rate_to_czk`, `rate_to_czk_nolive`)
- `src/cz_mtg_compare/normalize.py`, `src/cz_mtg_compare/filters.py` (helpers adapters call)
- `src/cz_mtg_compare/credentials.py` (only the parts adapters use)
- `docs/adapter-plans/` (history and recon notes per shop)

Verified against commit 349bea0 and later changes on this branch, on 2026-12-22.

Related documents: [`../adapter-plans/README.md`](../adapter-plans/README.md) (historical recon logs, some outdated, see Gotchas), [`../web-search-contract.md`](../web-search-contract.md) (catalog endpoint, name and edition filtering as seen by API clients), [`../production.md`](../production.md).

## Overview

One adapter class per shop (`BazaarGamesAdapter` serves two shops). An adapter turns one `SearchQuery` into a list of `Offer` objects for one shop. Everything above the adapter (fan-out over shops, 20 s per-shop timeout, circuit breaker, 10 min result cache, central price and link sanitising, exact-name filter, central edition filter, sorting) lives in `aggregator.py` and `service.py`.

```
CardCompareService.search_card  (service.py)
  -> Aggregator.search_with_status  (aggregator.py)
       -> asyncio.wait_for(adapter.search(query), PER_SHOP_TIMEOUT_S = 20.0)   [per shop, cached]
            adapter.search -> get_client() + host_slot(host) -> HTTP -> parse -> list[Offer]
  -> service filters offers by Scryfall name targets and by edition
```

Facts about the call chain that matter when writing an adapter:

- `CardCompareService.search_card` sends `SearchQuery(edition=None, ...)` to the shops, and `optimizer.py` builds its queries without an edition. The edition filter inside each adapter therefore only runs when an adapter or the `Aggregator` is called directly with an edition (tests, scripts); the effective edition filter in production is `editions.edition_matches` in `service.py`. Keep the adapter-side edition filter anyway: the tests and direct callers rely on it.
- `service.py` filters offers by card name (`name_match.offer_matches`): the offer's `card_name` after removing `(...)`/`[...]` groups and a trailing ` - ...` or ` | ...` tail must equal a known name of the card. Adapters therefore should return the plain card name in `card_name` and not append condition/foil/edition text to it (or only as a `(...)` / ` - ...` decoration).
- `Aggregator._cache_key` is `shop_id|name.lower().strip()|edition.lower().strip()|int(in_stock_only)|int(include_non_playable)`. The last part matters because 13 adapter classes (14 shop ids) call `filter_playable` inside `search()` (when `include_non_playable` is False): without it, the list cached by a normal search would be served to a search that asked for Art Series cards. (It was missing until the review fixes; see Gotchas.)
- The aggregator also applies `filters.filter_playable` to every adapter result when `include_non_playable` is False (`_search_one_with_status`). Adapters that call `filter_playable` themselves do it in addition to that.
- `aggregator._sanitize_offers` runs on every adapter result, cached or not, before the playable filter: it drops offers with `price_czk <= 0` (debug log) and offers whose `url` is not an `https` URL on the host of the adapter's `base_url` or a subdomain of it (`http_client.is_same_site`; warning log with the count). Consequences for adapter authors: `base_url` must be the shop's real site host (it is the allow-list for every offer link), and every `Offer.url` must be `https` on that site. A new adapter whose offers link to another domain would lose all offers silently except for that log line.

## The adapter contract (`adapters/base.py`)

```python
class ShopAdapter(ABC):
    shop_id: ShopId          # class attribute, required (BazaarGamesAdapter sets it in __init__)
    base_url: str            # class attribute, required
    supports_login: bool = False
    supports_cart: bool = False
    supports_watchlist: bool = False

    @abstractmethod
    async def search(self, query: SearchQuery) -> list[Offer]
    async def parse(self, html: str, query: SearchQuery) -> list[Offer]   # default: raise NotImplementedError

    async def login(self) -> None
    async def add_to_cart(self, shop_ref: str, count: int = 1) -> dict[str, Any]
    async def view_cart(self) -> dict[str, Any]
    async def clear_cart(self) -> dict[str, Any]
    async def add_to_watchlist(self, shop_ref: str) -> dict[str, Any]
```

| Member | Required | Meaning |
|---|---|---|
| `shop_id` | yes | One of the `ShopId` literals in `models.py`. Used as `Offer.shop`, cache key part, circuit-breaker key and in `exclude_shops`/`shops` filters. |
| `base_url` | yes | Shop home URL (informational; not used by the aggregator). |
| `search(query)` | yes (abstract) | Fetch and parse. Must return only offers of this shop; must raise on transport/HTTP failure (`resp.raise_for_status()`), so the aggregator can mark the shop as failed and feed the circuit breaker. |
| `parse(html, query)` | no | Offline parse of a saved response, used by fixture tests. The name "html" is historical: JSON adapters (`cernyrytir`, `najada`, `mtgspot`, `axionnow`, `arcanainn`, `threeforone`, `faraos`) accept their JSON body, `playin` accepts a saved detail page. `CardmarketAdapter.parse` raises `NotImplementedError`. `MagicStoreAdapter.parse` still calls Scryfall (see its section). |
| `supports_login`, `supports_cart`, `supports_watchlist` | no (default `False`) | Capability flags, the source of truth for what is exposed: `service.require_login` / `service.require_capability` refuse the call with `AccountFeatureNotSupported` when the flag is False even if the method exists (`UntapAdapter` has working cart methods but `supports_cart = False`). `service.shop_account_capabilities` reports the flags plus `credentials_configured` (`credentials.has_credentials`). |
| `login`, `add_to_cart`, `view_cart`, `clear_cart`, `add_to_watchlist` | no | Default implementations raise `AccountFeatureNotSupported(shop_id, feature)` (a `RuntimeError` subclass; the web layer has an exception handler for it in `web/app.py`). An adapter that implements a feature must override the method and set the flag. No adapter implements `add_to_watchlist`. |

### Rules every `search()` must follow

1. Return `[]` for "the shop has no result", raise for "the request failed". A 5xx must surface as `httpx.HTTPStatusError`, a timeout as `httpx.TimeoutException` (`tests/test_adapters_http.py` checks both for the six Czech adapters).
2. Honour `query.in_stock_only` (drop offers with `stock_qty <= 0`; some adapters also send the flag to the shop), `query.edition` (substring match, see per-shop sections) and `query.include_non_playable` (call `filters.filter_playable(offers)` unless True).
3. Filter by name: shops search fuzzily, so keep only rows whose card name contains `query.name` (case-insensitive). The name search is a substring match in the adapters; the strict equality happens later in `service.py`.
4. Fetch through the shared client: `client = await get_client()` and wrap every request in `async with host_slot("<bare host>")`.
5. Never follow a shop-supplied URL to another site: use `is_same_site` before fetching a href server-side (only `blacklotus`, `bazaargames` and `magicstore` do this in the adapter, see Shared helpers). Links shown to users are additionally checked centrally by `_sanitize_offers`.
6. Convert foreign prices with `fx` and fill `price_native` and `currency`.
7. Be defensive about malformed payloads: parsers return `[]` instead of raising (`tests/test_adapter_robustness.py`). The one deliberate exception is `ManaleakAdapter`, which raises `RuntimeError` when neither product rows nor the "no results" marker exist.

### `SearchQuery` (`models.py`)

| Field | Type / default | Notes |
|---|---|---|
| `name` | `str`, 1 to 120 chars, stripped | Validator rejects whitespace-only. |
| `edition` | `str \| None`, max 120, stripped, `""` becomes `None` | The service sends `None`; direct callers may set it. |
| `in_stock_only` | `bool = True` | |
| `include_non_playable` | `bool = False` | Art Series, oversized, helper, tip and checklist cards, spindown dice (`filters._NON_PLAYABLE_PATTERNS`). |

### `Offer` (`models.py`): what an adapter must fill

Field semantics (how price, stock and condition are used by the optimizer and API) belong to [`search-pipeline.md`](search-pipeline.md). This is the checklist for adapter authors.

| Field | Adapter obligation |
|---|---|
| `shop` | The adapter's `shop_id`. |
| `card_name` | Required. English card name without foil/condition suffixes (use `normalize.strip_card_suffixes` for `(foil)` / `(NM)` style suffixes). Multi-face cards as the shop writes them (`A // B`). |
| `edition` | Shop's set name or `None`. A model validator (`normalize.normalize_edition`) collapses whitespace, unifies quotes, fixes ` : ` and writes a trailing ` Extras` as `: Extras`. |
| `set_code` | Set code if the shop exposes it, else `None`. Used by the edition filters and `filters.is_tournament_illegal`. |
| `condition` | `Condition` enum (`NM, EX, GD, LP, PL, HP, UNKNOWN="?"`). Use `normalize.normalize_condition`. Shops with no grade axis use a documented constant (`NM`) or `UNKNOWN`. |
| `language` | Raw language string or code; a validator (`normalize.normalize_language`) maps known words/codes to upper-case codes (`JP` becomes `JA`, `English` becomes `EN`, Chinese variants `ZH/ZHS/ZHT`), unknown strings are kept stripped. `None` when the shop does not say. |
| `foil` | `True` for any foil finish (etched counts as foil; there is no separate flag). |
| `price_czk` | Required, finite (validator `round_price` rounds to 2 decimals; it does not reject zero or negative values). Adapters should skip such rows themselves; the aggregator drops any offer with `price_czk <= 0` anyway (`_sanitize_offers`). |
| `price_native`, `currency` | For foreign shops the shop's own price and ISO currency (`EUR`, `GBP`, `PLN`, `RON`, `DKK`); CZ shops leave `price_native=None` and `currency="CZK"`. |
| `stock_qty` | Exact count when the shop states one; otherwise `1` for "in stock" and `0` for sold out. |
| `stock_exact` | `False` when the quantity is invented (`1` meaning "in stock") or a lower bound (`>4 ks`). The optimizer treats non-exact stock as unknown. The default is `True`; several adapters set `stock_exact = (stock_qty == 0)`, which is True only for sold-out rows (0 is exact). |
| `url` | Required. Product or result-page URL, `https`, on the host of the adapter's `base_url` (or a subdomain); anything else is dropped by `_sanitize_offers`. Several Czech adapters link to the search-result page because the listing has no per-item URL (`tolarie`, `rishada`, `najada`, `mtgspot`). |
| `shop_ref` | Opaque per-shop id for cart features and de-duplication (`aggregator._merge_responses` includes it in the key it uses to de-duplicate the sub-queries of one shop). `None` when unavailable. |
| `fetched_at` | Defaults to now (UTC). |

## Soft deadline and partial results (`adapters/base.py`)

The aggregator gives each shop `PER_SHOP_TIMEOUT_S = 20.0` seconds (`aggregator.py`). A timeout loses everything the adapter fetched, so adapters that make several requests stop earlier and return what they have.

| Symbol | Behaviour |
|---|---|
| `SOFT_DEADLINE_S = 10.0` | Seconds after the start of `search()` after which an adapter must not start further requests. |
| `Deadline()` | Starts its clock on creation (create it first thing in `search()`). `elapsed()`, `remaining()`, `passed()`. `passed()` returns True when spent and marks the result partial. Adapters ask it only before fetching a further page. |
| `Deadline.gather(awaitables)` | Like `asyncio.gather(..., return_exceptions=True)` within the remaining budget. Tasks still running at the end are cancelled and their result slot is a `DeadlineExceeded` instance. Exceptions of finished tasks are returned in their slot (not raised). Marks partial when any slot is `DeadlineExceeded`. |
| `PartialMarker`, `partial_marker` (ContextVar) | The aggregator sets a marker before `adapter.search`, adapters flip it through `Deadline`, the aggregator reads it afterwards and caches a partial result only `PARTIAL_CACHE_TTL_S = 60.0` seconds instead of `CACHE_TTL_S = 600.0`. The marker is a shared object because `wait_for` runs the adapter in a copied context. |
| `_now()` | Monotonic clock used by `Deadline`; tests monkeypatch `base._now` (`tests/test_soft_deadline.py`). |

Adapters using the soft deadline today: `cernyrytir` (before pages 2 to 5), `untap` (before pages 2 to 6), `manaleak` (before page 2 and for the detail fetches), `axionnow` and `threeforone` (the per-product `.js` fetches via `Deadline.gather`), `blacklotus` (detail fetches via `Deadline.gather`, no fetch is started once it has passed), `bazaargames` (detail enrichment, off by default), `magicmadhouse` (variant enrichment, off by default) and `magicstore` (before search pages 2 to 3 and variation pages 2 to 3). In the enrichment cases (`blacklotus`, `bazaargames`, `magicmadhouse`) offers whose detail was not fetched keep their listing data (exception: unverified `blacklotus` offers, see its section). All others make one request, or a bounded fixed set of requests, and have no deadline logic.

`axionnow` and `threeforone` turn a total loss into an error instead of an empty success: when no offers came back and a fetch raised, the first exception is re-raised (a `HostPaused` fetch also marks the result partial, so it is cached only briefly); when no offers came back and a fetch ran out of time they raise `TimeoutError("no product detail within the soft deadline")` (the aggregator maps it to error code `timeout`).

## Registry (`adapters/__init__.py`)

`build_default_adapters()` builds the adapter list the `Aggregator` uses when none is injected.

| Rule | Detail |
|---|---|
| Default list | 12 adapters, in this order: `tolarie`, `najada`, `blacklotus`, `cernyrytir`, `rishada`, `untap`, `mtgspot`, `magiccorporation`, `traderonline`, `arcanainn`, `faraos`, `manaleak`. |
| Disabled in code | Eight shops: `MagicMadhouseAdapter()` (comment: Cloudflare blocks the client's TLS fingerprint, every search errors) and `JkEntertainmentAdapter()` (the shop dropped MTG singles), both disabled since 2026-11-26; `BazaarGamesAdapter` for `bazaarofmagic` (with the honest User-Agent the first request is 200 and the following ones 429, Cloudflare rate-limits non-browser agents) and for `spellenwinkel` (no Magic singles catalogue, always 0 offers), both disabled since 2026-12-11; `PlayinAdapter()` (the shop's terms of sale, section 19.1, restrict automated access and stock monitoring; owner decision), disabled since 2026-12-12; `MagicStoreAdapter()` (the shop answers every request from the production server with HTTP 403, and was unreachable from a test machine on 2026-12-12; owner decision), disabled since 2026-12-21; `AxionNowAdapter()` and `ThreeForOneAdapter()` (both shops answer product pages with HTTP 429, `Retry-After: 60`, to our client on the first request, and the suggest endpoint alone has no per-variant price, condition or foil; re-enable after the shop agrees), disabled since 2026-12-26. The classes stay importable and tested (`tests/test_shop_optout.py` `test_dead_shops_not_in_default_set`, `test_paused_shops_not_in_default_set`); to re-enable add the instance back to `candidates` (for the Bazaar shops: `BazaarGamesAdapter(shop_id=..., base_url=...)`, see its section). Their catalog entries then flip to `enabled: true` automatically. With Cardmarket (opt-in) there are 21 ids: 12 default, 8 disabled in code, Cardmarket. |
| Disabled shop id in a request | A request that names a disabled shop in `shops` is accepted and the shop is ignored; `no_shops` results when nothing is left (aggregator behaviour, see [`search-pipeline.md`](search-pipeline.md)). |
| Cardmarket | Appended only when `MkmCredentials.from_env()` returns credentials: all four of `MKM_APP_TOKEN`, `MKM_APP_SECRET`, `MKM_ACCESS_TOKEN`, `MKM_ACCESS_TOKEN_SECRET` set and non-empty. Otherwise it is silently dropped (no log line). `MKM_API_BASE` optionally overrides `DEFAULT_API_BASE`. |
| `CZ_MTG_DISABLED_SHOPS` (`DISABLED_SHOPS_ENV`) | Comma-separated shop ids, case-insensitive, whitespace trimmed. Matching adapters are not instantiated; one `INFO` log line lists the dropped ids. Unknown ids are ignored silently (tested: a typo must not stop the server). The check is applied after Cardmarket is appended, so Cardmarket can be disabled the same way. |
| Constructors | No registry-level arguments except Cardmarket's credentials. Overrides such as `eur_to_czk=` exist for tests. |

`ShopAdapter` instances are created once per process (`Aggregator.__init__`) and hold state: the cached Najada token, `authenticated` flags, `PlayinAdapter._action_id`, `MagicStoreAdapter._scryfall`, `RishadaAdapter._login_retry_at`.

## `ShopId` and `ALL_SHOPS` (`models.py`)

`ShopId` is a `Literal[...]` of the 21 ids; `ALL_SHOPS` is a tuple of the same ids in the same order (order = catalog order). Both lists must be edited together; nothing checks that they agree except that `shop_catalog` iterates `ALL_SHOPS`. `web/quota.py` validates shop ids in `CZ_MTG_QUOTA_ANON_SHOPS` / `CZ_MTG_QUOTA_FREE_SHOPS` against `ALL_SHOPS`, and the HTTP layer rejects unknown ids in `shops` with 422 (`docs/web-search-contract.md`).

## Shop catalog for the web (`web/catalog.py`)

`GET /v1/shops/catalog` (`web/app.py` `list_shop_catalog`) returns `shop_catalog(svc.aggregator.shop_ids)`: one `ShopCatalogEntry` per id in `ALL_SHOPS`, in that order.

```python
class ShopCatalogEntry(BaseModel):
    shop: ShopId; label: str; country: str; currency: str; home_url: str; enabled: bool
    notice: Literal["long_term_unavailable"] | None = None
```

- Metadata is the static dict `_SHOP_METADATA[shop] = (label, country, currency, home_url)`. `country` is an ISO 3166 alpha-2 code (the UK is `GB`), `currency` an ISO 4217 code.
- `enabled` is `shop in aggregator.shop_ids`, i.e. "an adapter instance exists in this process". It is false for the eight code-disabled shops, for shops listed in `CZ_MTG_DISABLED_SHOPS` and for Cardmarket without credentials. It is not a health signal (an enabled shop can be failing or sit behind an open circuit breaker; that shows in each search result's `shops[]`).
- Notice: `ShopCatalogEntry.notice: Literal["long_term_unavailable"] | None` (default `None`). `LONG_TERM_UNAVAILABLE = frozenset({"bazaarofmagic", "magicstore", "axionnow", "threeforone"})`; the notice is set only while the shop is not in the aggregator's `shop_ids` (an operator who enables the shop gets no notice). The web shows such a shop greyed out with a tooltip; other disabled shops (including `spellenwinkel`, which has no Magic singles at all, and `magicmadhouse`, `jkentertainment`) stay hidden. Today `bazaarofmagic`, `magicstore`, `axionnow` and `threeforone` are the entries with a notice. To mark another shop as paused for a long time, add it to `LONG_TERM_UNAVAILABLE`.
- Fallback: `_metadata()` returns `(shop_id, "EU", "EUR", "")` for an id missing from `_SHOP_METADATA` so that an adapter landing before its catalog row does not break the endpoint. API clients are told to tolerate this (`docs/web-search-contract.md`).
- Frontend use (public contract only): the web client builds its shop filter, country chips and coverage counters from this endpoint and leaves out entries with `enabled: false`; it tolerates shops missing from the catalog when looking up labels. Hence an adapter that is disabled must stay in the catalog with `enabled: false`, and a shop that is not in the catalog row set shows up with the id as label.
- Other tests: `tests/test_search_diagnostics.py` (`test_shop_catalog_enabled_flag_comes_from_configured_adapter_ids`), `tests/test_web_autocomplete.py`.

## Shared helpers adapters use

### HTTP client (`http_client.py`)

| Symbol | Value / behaviour |
|---|---|
| `get_client()` | One shared `httpx.AsyncClient` for the whole process: `follow_redirects=True` (at most `MAX_REDIRECTS` = 5, https and same site only), response bodies capped at `MAX_RESPONSE_BYTES` = 8 MiB (both raise `http_client.UnsafeResponse`), `http2=True`, headers `User-Agent: USER_AGENT` and `Accept-Language: cs-CZ,cs;q=0.9,en;q=0.8`, timeout `DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)`, response hook that handles HTTP 429 (below). Shared cookie jar: the account adapters' login cookies are attached to later search requests too. Re-created if closed. `close_client()` closes it (tests do this after each test, see `tests/conftest.py`). |
| `host_slot(host)` | Async context manager: per-host `asyncio.Semaphore(PER_HOST_CONCURRENCY = 3)` plus pacing (below). `host` is normalised by `normalize_host` (lower-case, leading `www.` dropped), so `blacklotus.cz` and `www.blacklotus.cz` are the same key. Pass a bare host, no scheme/port/path (`tests/test_http_pacing.py` checks every literal key). The slot is held only while the request is being sent and the response awaited (the `async with` block around `client.get`); do not parse inside it. |
| Pacing | `HOST_MIN_INTERVAL_S` (host to seconds): minimum interval between two request *starts* per host, enforced under a per-host lock so concurrent callers queue one interval apart. Defaults from `_load_host_intervals`: `axionnow.com` 0.5, `shop.threeforonetrading.com` 0.5, `gateway.mtgspot.pl` 0.25, `untap.cz` 0.25, `magicstore.it` 0.5 (the search page is about 1 MB); other hosts have no pacing. Override with `CZ_MTG_HOST_MIN_INTERVAL` (`HOST_MIN_INTERVAL_ENV`), format `host=seconds,host=seconds`; invalid values raise `ValueError` at import time; `0` disables pacing for a host. |
| HTTP 429 | `_on_response` hook: on a 429 the client calls `pause_host(host, _retry_after_s(Retry-After))`: header as seconds or HTTP date, missing/unparseable `RETRY_AFTER_DEFAULT_S = 5.0`, capped at `RETRY_AFTER_MAX_S = 30.0`. New requests to that host wait in `host_slot` while at most `PAUSE_WAIT_MAX_S = 5.0` s is left, otherwise `host_slot` raises `HostPaused` without sending (breaker-neutral, `adapter_error`). The real 429 counts toward the shop's breaker. The adapters never retry a 429 themselves. |
| `is_same_site(url, host)` | True only for an `https` URL whose hostname equals `host` or is a subdomain of it; a leading `www.` is ignored on both sides (`normalize_host`). There is no "last two labels" rule (it was wrong for multi-part suffixes such as `co.uk`); `blacklotus.cz` does not allow `evil-blacklotus.cz`. |

Where the same-site check is used: in the adapters `blacklotus` (listing hrefs and before every detail fetch, with `follow_redirects=False`), `bazaargames` (tile hrefs, JSON-LD URLs, before every detail fetch, `follow_redirects=False`) and `magicstore` (variation permalinks); and centrally in `aggregator._sanitize_offers` for every offer of every adapter, with the adapter's `base_url` host as the allow-list (so `untap`, which accepts any `http...` href, and the adapters that `urljoin` shop hrefs without a check, `traderonline`, `jkentertainment`, `magiccorporation`, are covered too; plain `http` links are dropped as well). `blacklotus`/`bazaargames` are the adapters that also fetch hrefs server-side, which is why they check before fetching.

### User-Agent

- Every request of every adapter, and the Scryfall and CNB requests, carries the one shared agent `USER_AGENT = build_user_agent()` (`http_client.py`) = `CardTutor/<package version> (+<contact>)`, set as a default header of the shared client in `get_client()`. `<contact>` is the environment variable `CZ_MTG_CONTACT` (URL or e-mail) or, when it is unset, empty, or contains control characters (CR/LF would break every request), the project homepage from the installed package metadata (`_FALLBACK_HOMEPAGE` when the package is not installed). `USER_AGENT` is computed once at import, so `CZ_MTG_CONTACT` is read at process start.
- No adapter sends a browser User-Agent anymore (decision 2026-12-11; the constant `BROWSER_USER_AGENT` was removed from `traderonline.py`, `magicmadhouse.py`, `bazaargames.py` and the Magic Store adapter was rewritten without it). `tests/test_honest_user_agent.py` enforces it: no module in `adapters/` may contain `Mozilla/`, and the search requests of `traderonline`, `magicmadhouse` and `bazaargames` (and the Magic Store one in `tests/test_magicstore_adapter.py`) must carry the default agent. Do not add a per-request `User-Agent` header in an adapter; if a shop blocks the honest agent, disable the shop (see Registry) and contact it.
- Why this matters: the older plan documents recorded Cloudflare 403 for non-browser agents at Bazaar of Magic and Magic Madhouse (2026-07-21). With the honest agent Bazaar of Magic now answers the first request with 200 and later ones with 429 (hence disabled, see Registry); Magic Madhouse is blocked by TLS fingerprint regardless of the agent. Not verified: whether Trader-Online and Magic Store accept the honest agent for sustained use (the Magic Store rewrite was checked live on 2026-12-11 with it, see `docs/adapter-plans/it-magicstore.md`).

### FX (`fx.py`)

Foreign adapters call `fx.rate_to_czk(code)` inside `search()` and `fx.rate_to_czk_nolive(code)` in their constructor (for the offline `parse()` path). Resolution order of `rate_to_czk`: explicit `override` argument, then the environment variable, then the cached CNB daily rate, then the static default; it never raises.

| Currency | Env var (`fx.ENV_VARS`) | Static default (`fx.STATIC_DEFAULTS`) |
|---|---|---|
| EUR | `CZ_MTG_EUR_TO_CZK` | 24.5 |
| GBP | `CZ_MTG_GBP_TO_CZK` | 28.5 |
| PLN | `CZ_MTG_PLN_TO_CZK` | 5.8 |
| RON | `CZ_MTG_RON_TO_CZK` | 4.6 |
| DKK | `CZ_MTG_DKK_TO_CZK` | 3.3 |

- Live source: CNB daily sheet `CNB_URL` through the shared client (`host_slot("www.cnb.cz")`, 5 s timeout `REQUEST_TIMEOUT_SECONDS`); cached 24 h (`CACHE_TTL_SECONDS`) in memory and on disk (`CZ_MTG_FX_CACHE` or `~/.cache/cz-mtg-compare/fx/rates.json`). The CNB sheet is accepted only when it contains every code in `STATIC_DEFAULTS` (so adding a currency to `STATIC_DEFAULTS` that CNB does not publish disables live rates for all currencies). A stale cache beats the static default when a refresh fails; after a failed fetch the stale or static rates are served for at most `FAILURE_RETRY_SECONDS` = 3600 s (1 h) before CNB is tried again (not the whole 24 h).
- An unknown currency resolves to 1.0. Every currency an adapter uses (EUR, GBP, PLN, RON, DKK) is in `fx.STATIC_DEFAULTS`, so adapters use the `fx` result directly (no per-adapter fallback constants).
- Adapter constructors take a per-currency override (`eur_to_czk=`, `gbp_to_czk=`, `pln_to_czk=`, `ron_to_czk=`, `dkk_to_czk=`). When it is set, `search()` uses it without any live lookup; tests use this to get deterministic prices (`eur_to_czk=25.0`).
- Cardmarket has its own precedence: constructor `eur_to_czk`, then `MKM_EUR_TO_CZK`, then the normal `fx` chain (`tests/test_cardmarket_adapter.py::test_cardmarket_rate_precedence_keeps_mkm_compatibility`).
- `fx.published_rate_to_czk(code)` serves `GET /v1/fx`: same chain without the static default (then `None`).
- Czech shops quote CZK and do not use `fx`.

### Scryfall lookups inside adapters

Only `MagicStoreAdapter` talks to Scryfall itself: the shop lists Italian titles (the English name is a separate field), so it builds the set of acceptable names from `ScryfallClient.resolve(query.name)` (fuzzy) plus `ScryfallClient.printed_names(canonical)` (printed names in every language, query `lang:any`, at most `PRINTED_NAMES_MAX_PAGES = 3` pages within `PRINTED_NAMES_TIMEOUT_S = 8.0` s, cached on disk) and keeps only rows whose normalised name is in that set. The whole lookup is bounded by `SCRYFALL_TIMEOUT_S = 6.0` (`asyncio.wait_for`); on timeout or HTTP/value error the search continues with the literal query name. The adapter uses its own `ScryfallClient` and therefore ignores the service's Scryfall backoff (`service.scryfall_backing_off()`), on purpose, so that a Scryfall slowdown does not stop the shop search (it is bounded to 6 s instead). See its section. All other adapters rely on `service.py` doing the printed-name filtering centrally (`_name_targets`).

### Parsing helpers (`normalize.py`)

| Helper | Behaviour |
|---|---|
| `normalize_condition(text)` | Case-insensitive map (`_CONDITION_MAP`): `near mint, nm, mint, m, mt, nn` to NM; `excellent, ex, ex+` to EX; `good, gd` to GD; `lightly played, light played, lp, slightly played, sp` to LP; `played, pl, moderately played, mp` to PL; `heavily played, hp, poor, po` to HP; anything else (also `None`/empty) to `UNKNOWN`. Whitespace around the text is stripped. Note `MP` maps to PL. |
| `strip_card_suffixes(name)` | Removes trailing `(foil)` and `(<condition token>)` groups (stackable), returns `(clean_name, foil, condition)`; an unknown parenthesised suffix stays on the name. |
| `parse_price_czk(text)` | `"1 449 Kč"`, `"12,50 Kč"`, `"270,- Kč"` to float; without a currency suffix any number is accepted. A trailing 1 or 2 digit group after `.` or `,` is the decimal part. |
| `parse_stock_qty(text)` | `(\d+)\s*ks` to int, else 0. |
| `is_stock_lower_bound(text)` | True for `>`, `+` or "více než" in the text (`Skladem (>4 ks)`). |
| `normalize_language`, `normalize_edition` | Used by the `Offer` validators, see above. |

### Non-playable filter (`filters.py`)

`filter_playable(offers)` drops offers whose `card_name` or `edition` matches `art series`, `art card`, `oversized`, `helper card`, `tip card`, `checklist card`, `spindown`. Called inside the adapters listed per shop (column "filter_playable" below) and again by the aggregator. `is_tournament_illegal` is used by the optimizer, not by adapters.

## Account features (login, cart)

The `najada` and `tolarie` login posts use `follow_redirects=False`, so credentials are never re-sent to a redirect target. `view_cart` of `blacklotus` and `untap` answers `{"items": [], "note": "cart response was not JSON"}` when the shop does not send JSON; the page is not echoed. `tolarie` cart rows are `{"cart_item_id", "row_text"}`.

| Shop | `supports_login` | `supports_cart` | Credentials | Mechanism |
|---|---|---|---|---|
| `najada` | True | True | `CZ_MTG_NAJADA_USER` / `_PASS` | Token login (`POST {API_BASE}/auth/token/login/`, header `Authorization: Token <key>`; `Bearer` is rejected, see the comment in `_auth_headers`), cart through `own-cart-items/`; one automatic re-login on 401; implements `logout`. |
| `blacklotus` | True | True | `CZ_MTG_BLACKLOTUS_USER` / `_PASS` | Shoptet form login (`LOGIN_URL`), cart via `CART_ADD_URL` with the row's `priceId` (= `Offer.shop_ref`); success detected by a `logged-*` / `customer-id` cookie or a redirect away from `/login`. |
| `tolarie` | True | True | `CZ_MTG_TOLARIE_USER` / `_PASS` | Django form login with CSRF token (`csrfmiddlewaretoken`), cart via `/eshop/cart/add-buy/<product_id>/?amount=N` (jQuery endpoint), `view_cart` returns scraped cart rows. |
| `rishada` | True | True | `CZ_MTG_RISHADA_USER` / `_PASS` | POST login form on `/`, cart via POST `act=20005` with `cardid`, remove via `act=20032`; `search()` logs in automatically when credentials exist; a failed login is remembered for 600 s and the search goes anonymous (see its section). |
| `untap` | True | **False** | `CZ_MTG_UNTAP_USER` / `_PASS` | Prestashop login + `static_token`; cart methods work but are disabled at the capability layer because each login starts a new checkout (comment in `untap.py`). |
| `cernyrytir` | False | False | none | Legacy PHP login/cart code removed 2026-11-26 after the move to a Keycloak SPA (`docs/adapter-plans/cz-cerny-rytir-update.md`). |
| all other shops | False | False | none | Read-only. |

Credentials: `credentials.credentials_for(shop_id)` reads `CZ_MTG_<SHOP_ID upper>_USER` and `_PASS`; either value may be an `op://Vault/Item/Field` 1Password reference resolved once through the `op` CLI (10 s timeout, cached in process). Both unset gives `None`; only one set raises `CredentialError`. `has_credentials(shop_id)` only checks that both variables are non-empty. The blocking `op read` call runs off the event loop: `rishada`, `blacklotus`, `najada`, `tolarie` and `untap` call `credentials_for` through `asyncio.to_thread`. A `CredentialError` surfaces from the account methods as the adapter writes it; in `rishada.search()` it is caught (anonymous search, see its section). The web API only exposes the capability flags (`GET /v1/shops/capabilities`, with `credentials_configured` removed); login and cart actions are MCP tools in `server.py` (`shop_login`, `add_to_cart`, `view_cart`, `clear_cart`, `add_to_watchlist`).

## Catalog of shops

Legend. 12 shops are on by default, 8 are disabled in code (`magicmadhouse`, `jkentertainment`, `bazaarofmagic`, `spellenwinkel`, `playin`, `magicstore`, `axionnow`, `threeforone`) and `cardmarket` is opt-in with credentials. "Default" is whether `build_default_adapters` includes the shop without extra configuration. Host is the key passed to `host_slot`. "Exact"/"binary" in the stock column: an exact shop-reported count versus `1`/`0` derived from an in-stock flag.

### Identity

| Shop id | Label (`catalog.py`) | Country | Currency | Default | Adapter class (module) | `host_slot` host |
|---|---|---|---|---|---|---|
| `cernyrytir` | Černý rytíř | CZ | CZK | yes | `CernyRytirAdapter` (`cernyrytir.py`) | `eshop-api.cernyrytir.eu` |
| `najada` | Najáda | CZ | CZK | yes | `NajadaAdapter` (`najada.py`) | `wizardshop.cz` |
| `blacklotus` | Black Lotus | CZ | CZK | yes | `BlackLotusAdapter` (`blacklotus.py`) | `blacklotus.cz` |
| `tolarie` | Tolarie | CZ | CZK | yes | `TolarieAdapter` (`tolarie.py`) | `tolarie.cz` |
| `rishada` | Rishada | CZ | CZK | yes | `RishadaAdapter` (`rishada.py`) | `rishada.cz` |
| `untap` | Untap | CZ | CZK | yes | `UntapAdapter` (`untap.py`) | `untap.cz` |
| `cardmarket` | Cardmarket | DE | EUR | only with the four `MKM_*` credentials | `CardmarketAdapter` (`cardmarket.py`) | `api.cardmarket.com` |
| `axionnow` | Axion Now | GB | GBP | **no** (disabled in code since 2026-12-26, HTTP 429 on product pages; catalog notice `long_term_unavailable`) | `AxionNowAdapter` (`axionnow.py`) | `axionnow.com` |
| `mtgspot` | MTGSpot | PL | PLN | yes | `MtgspotAdapter` (`mtgspot.py`) | `gateway.mtgspot.pl` |
| `magiccorporation` | MagicCorporation | FR | EUR | yes | `MagicCorporationAdapter` (`magiccorporation.py`) | `boutique.magiccorporation.com` |
| `jkentertainment` | JK Entertainment | DE | EUR | **no** (disabled in code) | `JkEntertainmentAdapter` (`jkentertainment.py`) | `jk-entertainment.de` |
| `bazaarofmagic` | Bazaar of Magic | NL | EUR | **no** (disabled in code since 2026-12-11; catalog notice `long_term_unavailable`) | `BazaarGamesAdapter` (`bazaargames.py`) | `www.bazaarofmagic.eu` (from `base_url`) |
| `spellenwinkel` | Spellenwinkel | NL | EUR | **no** (disabled in code since 2026-12-11; no Magic singles) | `BazaarGamesAdapter` (`bazaargames.py`) | `www.spellenwinkel.nl` (from `base_url`) |
| `traderonline` | Trader-Online | DE | EUR | yes | `TraderOnlineAdapter` (`traderonline.py`) | `trader-online.de` |
| `magicmadhouse` | Magic Madhouse | GB | GBP | **no** (disabled in code) | `MagicMadhouseAdapter` (`magicmadhouse.py`) | `magicmadhouse.co.uk` |
| `magicstore` | Magic Store | IT | EUR | **no** (disabled in code since 2026-12-21, HTTP 403 from the production server; catalog notice `long_term_unavailable`) | `MagicStoreAdapter` (`magicstore.py`) | `www.magicstore.it` (pacing key `magicstore.it`, same host after `normalize_host`) |
| `arcanainn` | Arcana Inn | RO | RON | yes | `ArcanaInnAdapter` (`arcanainn.py`) | `arcanainn.ro` |
| `playin` | Play-in | FR | EUR | **no** (disabled in code since 2026-12-12; terms of sale restrict automated access; hidden in the web) | `PlayinAdapter` (`playin.py`) | `www.play-in.com` |
| `threeforone` | Three for One Trading | AT | EUR | **no** (disabled in code since 2026-12-26, HTTP 429 on product pages; catalog notice `long_term_unavailable`) | `ThreeForOneAdapter` (`threeforone.py`) | `shop.threeforonetrading.com` |
| `faraos` | Faraos Cigarer | DK | DKK | yes | `FaraosAdapter` (`faraos.py`) | `shopws.faraos.dk` |
| `manaleak` | Manaleak | GB | GBP | yes | `ManaleakAdapter` (`manaleak.py`) | `www.manaleak.com` |

Catalog home URLs (`_SHOP_METADATA`): `https://cernyrytir.cz`, `https://najada.games`, `https://www.blacklotus.cz`, `https://www.tolarie.cz`, `https://www.rishada.cz`, `https://untap.cz`, `https://www.cardmarket.com`, `https://axionnow.com`, `https://mtgspot.pl`, `https://boutique.magiccorporation.com`, `https://www.jk-entertainment.de`, `https://www.bazaarofmagic.eu`, `https://www.spellenwinkel.nl`, `https://trader-online.de`, `https://magicmadhouse.co.uk`, `https://www.magicstore.it`, `https://arcanainn.ro`, `https://www.play-in.com`, `https://shop.threeforonetrading.com`, `https://www.faraos.dk`, `https://www.manaleak.com`.

### Technology, requests and limits

| Shop id | Platform / technology | Search request | Pagination and request budget | Extra requests | Soft deadline | Timeouts | `filter_playable` |
|---|---|---|---|---|---|---|---|
| `cernyrytir` | Vue/Quasar SPA, JSON API | `POST https://eshop-api.cernyrytir.eu/api/public/card/list?eshop_mode=STANDARD` (JSON body) | `API_PAGE_SIZE = 100`, up to `API_MAX_PAGES = 5` pages | none | yes (before pages 2+) | default | no |
| `najada` | JSON API (`wizardshop.cz`) | `GET https://wizardshop.cz/api/v1/najada2/catalog/mtg-singles/?q=<name>&limit=100` | one page, `PAGE_LIMIT = 100`, `next` link ignored | none | no | default | no |
| `blacklotus` | Shoptet HTML | `GET https://www.blacklotus.cz/vyhledavani/?string=<name>` | one page | detail page per offer lacking condition/edition or unverified as MTG (`enrich_detail=True`), at most `MAX_DETAIL_FETCHES = 8` (unverified offers first), concurrent | yes (`Deadline.gather`) | default | no |
| `tolarie` | Django HTML | `GET https://www.tolarie.cz/vyhledavani/?q=<name>&searchbtn=` | one page | none | no | default | no |
| `rishada` | custom PHP HTML | `GET https://www.rishada.cz/kusovky/vysledky-hledani?searchtype=basic&xxcardname=<name>&xxpagesize=100` | one page, `PAGE_SIZE = 100` | login POST + home page GET when credentials configured (not retried for `LOGIN_RETRY_AFTER_S` = 600 s after a failure) | no | default | no |
| `untap` | Prestashop HTML | `GET https://untap.cz/vyhledavani?search_query=<name>&submit_search=Hledat` (+ `&page=N`) | up to `_MAX_PAGES = 6`, sequential, next page only while the HTML links `&page=N+1` | none | yes (before pages 2+) | default | no |
| `cardmarket` | OAuth1 REST API | `GET {api_base}/products/find?search=<name>&idGame=1&exact=false` | one request; first `max_results = 5` products whose name matches (name filter runs before the cap) | none | no | default | no |
| `axionnow` | Shopify (`suggest.json` + `.js`) | `GET https://axionnow.com/search/suggest.json?q=<name>&resources[type]=product&resources[limit]=10` | one suggest request, at most `MAX_HANDLES = 10` handles | `GET /products/<handle>.js` per handle, concurrent | yes (`Deadline.gather`) | default | yes |
| `mtgspot` | JSON API (gateway) | `GET https://gateway.mtgspot.pl/api/shop/articles?...` | one page of `PAGE_LIMIT = 100`, offset 0 | none | no | default | yes |
| `magiccorporation` | Laravel HTML | `GET https://boutique.magiccorporation.com/recherche?q=<name>` | one page | none | no | default | yes |
| `jkentertainment` | Shopware HTML + GA4 dataLayer JSON | `GET https://www.jk-entertainment.de/search?search=<name>` | one page | none | no | default | yes |
| `bazaarofmagic`, `spellenwinkel` | "Bazaar Games" HTML | `GET <base_url>/en-WW/query?name=<name>&tab=singles` | one page | detail page per offer only when `enrich_detail=True` (off); stops at the soft deadline | enrichment only | default | yes |
| `traderonline` | OXID HTML | `GET https://trader-online.de/index.php?lang=1&cl=search&searchparam=<name>&_artperpage=100` | one page of up to 100 | none | no | default | yes |
| `magicmadhouse` | BigCommerce HTML + BODL JSON | `GET https://magicmadhouse.co.uk/search.php?search_query=<name>[&page=N]` | `max_pages` (default `DEFAULT_MAX_PAGES = 1`, clamp 1 to `MAX_SEARCH_PAGES = 4`); stops when a page has fewer than 16 products | with `enrich_variants=True` (default False): product page + one `product-attributes` POST per condition option, for up to `MAX_ENRICH_PRODUCTS = 5` products; products not finished at the soft deadline keep their listing offer | enrichment only (`Deadline.gather`) | default | yes |
| `magicstore` | WordPress + WooCommerce (HTML search + Store API JSON) | `GET https://www.magicstore.it/?s=<name>&post_type=product` (+ `/page/N/`) | up to `MAX_SEARCH_PAGES = 3` search pages (next page only while a page has matching rows and an `a.next` link) | 1 variations request `GET /wp-json/wc/store/v1/products?type=variation&parent=<ids>&per_page=100` (up to `MAX_PARENTS = 50` printings, up to `MAX_VARIATION_PAGES = 3` pages); Scryfall name lookup (bounded `SCRYFALL_TIMEOUT_S = 6.0`) and FX run concurrently first | yes (before search pages 2+ and variation pages 2+) | every shop request `_SHOP_TIMEOUT = httpx.Timeout(18.0, connect=5.0)` | yes |
| `arcanainn` | Shopify (`suggest.json`) | `GET https://arcanainn.ro/search/suggest.json?q=<name>&resources[type]=product&resources[limit]=10` | one request, `MAX_RESULTS = 10` | none | no | default | yes |
| `playin` | Next.js (server action + RSC flight) | `POST https://www.play-in.com/en/recherche?q=<name>` with header `Next-Action` | search page 1 only; up to `MAX_CARDS = 4` cards | `GET /en/carte/<id>/<slug>` per card, concurrent; re-discovery of the action id (page + JS chunks) on "action not found" | no | default | yes |
| `threeforone` | Shopify (`suggest.json` + `.js`) | `GET https://shop.threeforonetrading.com/search/suggest.json?q=<name>&resources[type]=product&resources[limit]=10` | `SUGGEST_LIMIT = 10`; at most `MAX_DETAIL_FETCHES = 6` handles | `GET /products/<handle>.js` per handle, concurrent | yes (`Deadline.gather`) | default | yes |
| `faraos` | Angular SPA, JSON API | `POST https://shopws.faraos.dk/api/1/items/filtered` (JSON body) | `subPage` 0, then 1 and 2 concurrently when subPage 0 returned exactly `SUBPAGE_SIZE = 8` items (a failing later page keeps the others' offers and marks the result partial, so it is cached for `PARTIAL_CACHE_TTL_S` only); cap `MAX_SUBPAGES = 3`; query shorter than `MIN_SEARCH_LEN = 3` returns `[]` without a request | none | no | default | yes |
| `manaleak` | OpenCart HTML | `GET https://www.manaleak.com/index.php?route=product/search&search=<name>&category_id=416&sub_category=true&limit=100[&page=2]` | `MAX_PAGES = 2`, `LIMIT = 100` | product page for the first `MAX_DETAIL_FETCHES = 6` in-stock rows | yes (page 2, details) | default | yes |

### Field coverage

| Shop id | Stock | Condition | Language | Foil | Edition | Set code | `shop_ref` |
|---|---|---|---|---|---|---|---|
| `cernyrytir` | exact (`availEshopQty`) | per item (NM/LP/PL) | yes | yes (etched counts) | yes | yes (from `calculatedName`) | `productUid` |
| `najada` | exact (`total_availability`) | per article | yes | yes | yes | yes | article UUID |
| `blacklotus` | exact, lower bound, or invented 1 | listing image alt or detail page | no | yes | listing description or detail meta | no | `priceId` (only when the row has the cart form) |
| `tolarie` | exact (lower bound possible) | icon/tooltip or name suffix, default NM | only in the 2026-11 layout | yes | yes | no | product id |
| `rishada` | exact | text cell, default NM | no | name contains "foil" | yes | no | `cardid` (only when logged in) |
| `untap` | invented 1 or 0 | from reference suffix, default NM | no | from reference suffix | yes | from reference | `id_product` |
| `cardmarket` | invented 1 | UNKNOWN | no | separate foil offer | yes | yes | none |
| `axionnow` | binary | per variant | no | yes | yes (description HTML) | from title | variant id |
| `mtgspot` | exact | yes | yes | yes | yes | no | article id |
| `magiccorporation` | exact (`data-max`) | NM constant | EN / FR from variant | yes | yes | from Scryfall set icon URL | `<id>:<variant>` |
| `jkentertainment` | exact when DOM aligned, else invented 1 | from `item_id` | yes | yes | yes | no | detail-page hash |
| `bazaarofmagic`, `spellenwinkel` | binary | NM constant | no | yes | yes | no | product id |
| `traderonline` | binary | NM constant | yes (from image file name) | yes | yes | yes | OXID article id |
| `magicmadhouse` | `stock_level` or availability text | UNKNOWN unless enriched | yes | yes | yes | from SKU | product id |
| `magicstore` | exact when the stock text has a number (`14 disponibili`), else invented 1 (`stock_exact=False`); rows with price <= 0 dropped | per variation (`attribute_pa_condition`) | yes (`attribute_pa_language`) | yes (`attribute_pa_isfoil`) | set label of the result row (Italian for older sets) | no | variation id |
| `arcanainn` | binary | NM constant | no | yes | yes | no | none |
| `playin` | exact | yes | yes | yes | yes | yes | offer line `_id` |
| `threeforone` | binary | yes | yes | yes | yes | no | variant id |
| `faraos` | exact (negative clamped to 0) | yes | no | yes | yes (+ variant note) | no | barcode |
| `manaleak` | exact for enriched variants, else invented 1 | enriched only, else UNKNOWN | no | yes | yes | no | product id |

Foreign shops fill `price_native` and `currency`; CZ shops do not.

## Per-shop sections

Conventions used below: "name filter" means the adapter keeps a row only when `query.name` (case-insensitive) is a substring of the row's card name; "edition filter" applies only when `query.edition` is set (see Overview, the service never sets it); "in-stock filter" drops `stock_qty <= 0` when `query.in_stock_only`. Fixture dates in file names (`_2026-11-26`) are live captures from that day; the older undated fixtures come from the 2026-07-21 recon (`docs/adapter-plans/`). Live shop behaviour after those captures was not re-observed for this document: every statement about what a shop returns is derived from code, fixtures and the plan documents, and "Not verified" marks gaps. `docs/adapter-plans/adapter-health-audit-2026-11-26.md` is the last live audit.

### Czech shops

#### `cernyrytir` (Černý rytíř, JSON API)

- Code: `adapters/cernyrytir.py` `CernyRytirAdapter`. Tests: `tests/test_cernyrytir_adapter.py`, `tests/test_soft_deadline.py`. Fixture: `tests/fixtures/cernyrytir_api_lightning_bolt.json` (real response, page 1 of 436 rows). History: [`cz-cerny-rytir-update.md`](../adapter-plans/cz-cerny-rytir-update.md) (the old PHP site and its login/cart code were removed 2026-11-26).
- Request: `POST https://eshop-api.cernyrytir.eu/api/public/card/list?eshop_mode=STANDARD` (`CARD_LIST_URL`, `ESHOP_MODE`; `BUYOUT` is the shop's buy-list and is never used), anonymous (no `Authorization`), headers `Accept: application/json`, `Origin`, `Referer`. Body from `_request_body`: `extendedFilter` (the SPA's default filter with `cardName = query.name`, `inStockOnly = query.in_stock_only`, all other filters false, `price {min:0,max:0}`) and `pagination {page, rowsPerPage: 100, rowsNumber: 0, sortBy: "NAME", descending: false}`. The body was copied from the SPA bundle; if the API starts rejecting it, re-copy it from the bundle.
- Pagination: results are sorted by name and the API's fuzzy matcher returns exact substring matches first. `search()` fetches page after page (max `API_MAX_PAGES = 5`) and stops when the page is empty, `page * 100 >= pagination.rowsNumber`, a card on the page does not contain the query name (fuzzy tail reached), or (before pages 2+) the soft deadline is spent.
- Response shape (trimmed):
  ```json
  {"list": [{"name": "Sol Ring", "calculatedName": "KHC-U Sol Ring", "cardEditionName": "Commander KHM", "language": "EN",
             "eshopCardId": {"mtgCardId": 42, "internalCardsFoil": "REGULAR"},
             "internalCards": [{"productUid": "uid-1", "foil": "ETCHED", "condition": "LP", "language": "JA",
                                "priceSell": 99.0, "priceSellDiscounted": 99.0, "availEshopQty": 3}]}],
   "pagination": {"page": 1, "rowsPerPage": 100, "rowsNumber": 436}}
  ```
  One element of `list` is one printing; each `internalCards[]` entry is a sellable variant and becomes one offer.
- Mapping:

  | Offer field | Source |
  |---|---|
  | `card_name` | card `name` minus a trailing `(<text containing a digit>)` suffix (`_VARIANT_SUFFIX_RE`, e.g. `Lightning Bolt (1638★)`). |
  | `edition` | `cardEditionName`. |
  | `set_code` | prefix of `calculatedName` matching `^([A-Z0-9]{2,8})-[A-Z]{1,2}\s` (`_SET_CODE_RE`). |
  | `price_czk` | `priceSellDiscounted`, falling back to `priceSell` when it is `None`; rows with a non-numeric, non-finite or `<= 0` price are skipped. |
  | `stock_qty` | `max(int(availEshopQty or 0), 0)` (e-shop stock; `availStoreQty` is physical store stock and ignored). `stock_exact` stays True. |
  | `condition` | `normalize_condition(item.condition)`, then `Condition[...]` by name, else UNKNOWN. |
  | `foil` | `item.foil` in `FOIL`, `ETCHED` (case-insensitive). |
  | `language` | `item.language` or `card.language`. |
  | `url` | `https://cernyrytir.cz/mtg/detail/<mtgCardId>/<internalCardsFoil or item.foil>[?c_uid=<productUid>]`; `https://cernyrytir.cz/` when the ids are missing. |
  | `shop_ref` | `productUid`. |
- Filters: name filter (card `name`), edition filter against `cardEditionName` or set code, in-stock filter. Out-of-stock rows carry placeholder prices such as 9999 (plan document), which the in-stock filter removes; with `in_stock_only=False` they are returned.
- Quirks: `parse()` takes the saved JSON. `search()` guards `resp.json()`: a 200 whose body is not JSON raises `ValueError("cernyrytir: response is not JSON")`, and JSON that is not an object raises `ValueError("cernyrytir: response is not a JSON object")` (both become a shop `error` with an adapter code, not an empty success; tested in `tests/test_review_adapters.py`). No login/cart.
- Not verified: current API behaviour after 2026-11-26.

#### `najada` (Najáda, JSON API)

- Code: `adapters/najada.py` `NajadaAdapter`. Tests: `tests/test_najada_adapter.py`, `tests/test_account_features.py`, `tests/test_adapters_http.py`, `tests/test_adapter_robustness.py`. Fixture: `tests/fixtures/najada_lightning_bolt.json`. No plan document.
- Request: `GET https://wizardshop.cz/api/v1/najada2/catalog/mtg-singles/?q=<name>&limit=100` (`ENDPOINT`, `PAGE_LIMIT`), headers `Accept`, `Origin: https://najada.games`, `Referer`. Only the first page is read; the `next` link is ignored.
- Response: `{"count", "next", "previous", "results": [card]}`; card has `name`, `localized_name`, `name_cz`, `expansion {localized_name, name, short_code}` and `articles[]`.
- Mapping:

  | Offer field | Source |
  |---|---|
  | `card_name` | first non-empty of `localized_name`, `name_cz`, `name` (stripped). The name filter is applied to this value. |
  | `edition`, `set_code` | `expansion.localized_name` or `expansion.name`; `expansion.short_code`. |
  | `price_czk` | `article.effective_price_czk` or, when falsy, `regular_price_czk`; rows without a price are skipped. |
  | `stock_qty` | `article.total_availability` (int, default 0). |
  | `condition` | `normalize_condition(article.condition)`, fallback `Condition[...]`. |
  | `foil` | `article.additional_properties.is_foil`. |
  | `language` | `article.language_code`. |
  | `url` | the shop's search page `https://najada.games/vyhledavani?q=<name>` (same for all offers). |
  | `shop_ref` | `article.id` (UUID, used by cart calls). |
- Filters: name filter, edition filter against `expansion` names or code, in-stock filter.
- Account: see the Account features table. The auth header is `Authorization: Token <key>` on purpose.
- Quirks: no soft deadline (one request); malformed JSON gives `[]` (`test_najada_search_returns_empty_on_malformed_json`).

#### `blacklotus` (Black Lotus, Shoptet HTML)

- Code: `adapters/blacklotus.py` `BlackLotusAdapter(enrich_detail=True)`. Tests: `tests/test_blacklotus_adapter.py`, `tests/test_account_features_more_shops.py`, `tests/test_adapters_http.py` (built with `enrich_detail=False` there). Fixtures: `blacklotus_lightning_bolt.html`, `blacklotus_lightning_bolt_2026-11-26.html` (all sold out), `blacklotus_detail_lightning-bolt-7.html`, `blacklotus_detail_fab.html`, `blacklotus_mixed_games.html`. Audit entry: `adapter-health-audit-2026-11-26.md` (healthy, genuinely sold out).
- Request: `GET https://www.blacklotus.cz/vyhledavani/?string=<name>`; one page (the audit saw at most about 24 distinct products per search, so in-stock rows of very common cards could be cut off; not observed).
- Selectors: product `div.product div.p[data-micro="product"]`; name `[data-micro="name"]`; price attribute `data-micro-price` on `[data-micro="offer"]` (dot decimal); availability attribute `data-micro-availability` (contains `InStock`); stock text `span.availability-amount`; description `[data-micro="description"]`; SKU `[data-micro="sku"]`; link `a[data-micro="url"]` or `a.image`; cart id `input[name="priceId"]`.
- Mapping:

  | Offer field | Source |
  |---|---|
  | `card_name` | `[data-micro="name"]` text, whitespace collapsed. |
  | `price_czk` | `data-micro-price`; missing/non-finite skips the row. |
  | `stock_qty` | `parse_stock_qty(availability-amount)`; if 0 but schema says `InStock` then 1 with `stock_exact=False`; if `>0` but schema is not `InStock` then 0 (schema wins). `>4 ks` style text is a lower bound (`is_stock_lower_bound`) and sets `stock_exact=False`. |
  | `foil`, `condition` | image alt `Name (Foil ANO\|NE, Stav <cond>)` (`_ALT_RE`); `normalize_condition` of the condition text. Missing alt data leaves `foil=False`, condition UNKNOWN until the detail page. |
  | `edition` | description text `z edice <NAME>.` (`_EDITION_RE`). |
  | `language`, `set_code` | always `None`. |
  | `url` | listing href made absolute; accepted only when `is_same_site(candidate, "www.blacklotus.cz")`, else `https://www.blacklotus.cz`. |
  | `shop_ref` | `priceId` input value (only on templates whose listing row carries the cart form). |
- Other games: the shop sells several TCGs. A listing whose description names another game (`z karetní hry <Game> z edice` or `Kusová karta <Game> z edice`, `_GAME_RE` / `_GAME_NAMED_RE`) is dropped unless the game name starts with `magic`. When the description names no game and the SKU does not start with a year (`_MTG_SKU_RE = ^(?:19|20)\d{2}`), the offer is "unverified": it is dropped by the offline `parse()`, and by `search()` unless its detail page confirms `item_category` starting with `magic`.
- Detail enrichment (`_enrich_offers`, when `enrich_detail=True`, the default): the targets are the offers with UNKNOWN condition, missing edition or unverified; they are sorted unverified first and capped at `MAX_DETAIL_FETCHES = 8` (a shop with many incomplete listings must stay inside the per-shop timeout). Each target is fetched with `GET <offer.url>` and `follow_redirects=False` after an `is_same_site` check; the fetches run concurrently through `Deadline.gather` (bounded by `host_slot`), none is started once the soft deadline has passed, errors are swallowed (best effort). Offers beyond the cap, or whose fetch did not happen, keep their listing data; but an unverified offer whose detail page was not fetched (cap, deadline, error) cannot be confirmed as Magic and is dropped (`non_mtg.extend(unverified not confirmed)`). The page's gtag `view_item` event gives `"variant": "Foil: ANO|NE, Stav: <cond>"` (`_DETAIL_VARIANT_RE`; the listing's foil flag wins when already true) and the meta description gives the edition. A detail page whose `item_category` is not Magic removes the offer.
- Quirks: an offer is "unverified" only when its SKU is non-empty (`needs_check = game is None and bool(sku) and not _MTG_SKU_RE.match(sku)`); with an empty SKU and no game it is kept. With `enrich_detail=False`, `search()` also drops unverified offers. No pagination.

#### `tolarie` (Tolarie, Django HTML)

- Code: `adapters/tolarie.py` `TolarieAdapter`. Tests: `tests/test_tolarie_adapter.py`, `tests/test_account_features.py`, `tests/test_adapters_http.py`. Fixtures: `tolarie_lightning_bolt.html` (legacy table layout), `tolarie_lightning_bolt_2026-11-26.html` (current layout). History: audit 2026-11-26 (parser broke after the shop's redesign and went unnoticed because the adapter returned `[]`).
- Request: `GET https://www.tolarie.cz/vyhledavani/?q=<name>&searchbtn=`; one page. All offers use this search URL as `url`.
- Layout A (current, 2026-11): `div.lrow` per card, `.lrow__name`, set `.lrow__set .mono`, one `.lrv` per variant with `.lrv__price`, `.lrv__stock`, `.cond`, `.lrv__foil` (an `svg` inside means foil), `svg.lrv__uk` (its `aria-label` is the language), cart input class `js-add_to_cart_amount-<id>-card` (the id is `shop_ref`). Rows without a parsable price (sold out show an empty price cell) are skipped.
- Layout B (legacy): `table.kusovky_search tbody tr`, cells `td.td_name` (`span.product_name`, `div.availability`), `td.td_price`, `td.td_edice`, `td.td_priznak` (icons with `data-tooltip`). Tooltip map `_TOOLTIP_TO_CONDITION`: near mint NM, excellent EX, slightly/lightly played LP, played / moderately played PL, heavily played / poor HP; tooltip `foil` sets foil. Kept for old fixtures; `_parse` runs both layouts.
- Mapping: `card_name` is `strip_card_suffixes(raw_name)` (so `(foil)` and `(NM)` style suffixes move into `foil`/`condition`; other suffixes such as `(extended art foil)` stay in the name, e.g. `Emeritus of Conflict // Lightning Bolt (extended art foil)` with `foil=True` in the fixture); condition from `.cond`, else suffix, else `NM` (default, the shop shows NM unless stated); `stock_qty` from `ks` text with lower-bound detection; `language` only from layout A; `set_code` none.
- Filters: name filter, edition filter against `edition` only, in-stock filter.
- Quirk: no layout check; an unrecognisable page returns `[]` (silent-empty path listed in the audit).

#### `rishada` (Rishada, custom PHP tabular HTML)

- Code: `adapters/rishada.py` `RishadaAdapter`. Tests: `tests/test_rishada_adapter.py`, `tests/test_account_features_more_shops.py`, `tests/test_account_features.py` (`rishada_cart_one_item.html`, `rishada_counterspell_logged_in.html`). Fixtures: `rishada_lightning_bolt.html`, `rishada_lightning_bolt_2026-11-26.html` (18 rows, all stock 0), `rishada_mountain.html`.
- Request: `GET https://www.rishada.cz/kusovky/vysledky-hledani?searchtype=basic&xxcardname=<name>&xxpagesize=100`; one page. `url` of every offer is this search URL.
- Auto-login: when `credentials.has_credentials("rishada")` is true, `search()` first calls `_ensure_auth()` (login POST to `/` plus a home-page GET). The logged-in HTML contains the per-row cart form with the hidden `cardid` input that becomes `shop_ref`; anonymous rows have none. A failed login (any exception, e.g. `CredentialError` or an HTTP error) no longer fails the search: it is logged as a warning, remembered in `_login_retry_at` for `LOGIN_RETRY_AFTER_S = 600.0` s (no login attempt in that window, `time.monotonic()` based), and the search goes anonymously (rows without `shop_ref`). `credentials_for` (which may run the blocking 1Password `op read`) is called through `asyncio.to_thread` in `_ensure_auth`.
- Parsing: any `tr` with at least 6 `td.tbody` cells (the compact layout drops mana/type/P/T cells, 6 to 9 cells occur). Cell 0 is the name, cell 1 the edition. Condition: the first cell (any index) whose text `normalize_condition` recognises, else the name suffix, else `NM`. Price: first cell containing `Kč`/`CZK`. Stock: the cell after the first `Kč` cell; digits become the exact quantity, otherwise `parse_stock_qty` / lower-bound detection. Foil: `strip_card_suffixes` result, forced True when the word `foil` appears anywhere in the raw name (`(judge foil)`, `(etched foil)`). `language` and `set_code` are `None`.
- Quirk: sold-out rows carry a price of `0 Kč`; with `in_stock_only=False` `parse()` still returns them as offers with `price_czk = 0.0` and `stock_qty = 0` (checked on `rishada_lightning_bolt_2026-11-26.html`), but `aggregator._sanitize_offers` drops them before any caller sees them, so over the API sold-out Rishada rows never appear.
- Account: login form POST (`login-name`, `login-pass`, `dologin=1`), success = login form no longer on the home page; cart actions `_ACT_ADD = "20005"` and `_ACT_REMOVE = "20032"`.

#### `untap` (Untap, Prestashop HTML)

- Code: `adapters/untap.py` `UntapAdapter`. Tests: `tests/test_untap_adapter.py`, `tests/test_account_features_more_shops.py`, `tests/test_soft_deadline.py`. Fixtures: `untap_lightning_bolt.html`, `untap_counterspell.html`, `untap_lightning_bolt_page1_2026-11-26.html`, `untap_lightning_bolt_page4_2026-11-26.html`. History: audit 2026-11-26 (only page 1 was read; the single in-stock Bolt was on page 4; pagination added).
- Request: `GET https://untap.cz/vyhledavani?search_query=<name>&submit_search=Hledat`, then `&page=2` .. while the response (with `&amp;` replaced by `&`) contains `&page=<n+1>`; at most `_MAX_PAGES = 6`; soft deadline checked before pages 2+. Paced at 0.25 s per request by default. The audit noted results of 24 per page in relevance order with in-stock items anywhere.
- Parsing: `article.product-miniature`. Name `h2.product-name a` (a trailing ` - foil` / ` (foil)` is dropped); price from `span.product-price`'s `content` attribute, else `parse_price_czk` of its text; sold out when `.product-unavailable` exists or the text contains `Vyprodáno`.
- Mapping:

  | Offer field | Source |
  |---|---|
  | `stock_qty` | 0 when sold out, else 1 (listings do not show counts); `stock_exact = out_of_stock`, i.e. False for in-stock rows. |
  | `condition`, `foil` | trailing letters of `.product-reference` (`M10#146#N`): `_REFERENCE_RE = #([A-Z]{1,3})\s*$` mapped by `_VARIANT_TO_CONDITION_FOIL`: `N` NM, `F` NM foil, `EX`/`EXF`, `LP`/`LPF`, `PL`/`PLF`, `MP`/`MPF` (to PL), `HP`/`HPF`; unknown or absent gives NM. |
  | `set_code` | text before the first `#` of the reference, upper-cased. |
  | `edition` | first `.product-features p.feature-value` that is not the rarity tag `[common]` (`_RARITY_RE`). |
  | `url` | the name link href (absolute if it starts with `http`, else `https://untap.cz` + path; no same-site check). |
  | `shop_ref` | `data-id-product` attribute, else the id in the URL (`/<id>-<slug>.html`). |
- Filters: name filter, edition filter against `edition` or `set_code`, in-stock filter.
- Account: login works (`supports_login = True`); `supports_cart = False` on purpose (see Account features).

### International: Shopify JSON shops

These four share one technique: `GET /search/suggest.json?q=...&resources[type]=product&resources[limit]=10` returns `resources.results.products[]` (Shopify caps this at 10), and for variant data a second request `GET /products/<handle>.js`.

#### `axionnow` (Axion Now, UK, GBP) - disabled by default

- Status: disabled in `build_default_adapters` since 2026-12-26 because the shop answers product pages with HTTP 429 (`Retry-After: 60`) to our client on the first request (verified 2026-12-26 from the production server and a second network; rate-limited since at least the 2026-11-26 health audit), and the suggest endpoint alone has no per-variant price, condition or foil. The catalog marks it `long_term_unavailable`. To re-enable, put `AxionNowAdapter()` back into `candidates` after the shop agrees.
- Code: `adapters/axionnow.py` `AxionNowAdapter(gbp_to_czk=None)`. Tests: `tests/test_axionnow_adapter.py`, `tests/test_adapter_robustness.py`, `tests/test_soft_deadline.py`, `tests/test_http_pacing.py`. Fixtures: `axionnow_lightning_bolt_suggest.json`, `axionnow_lightning_bolt_product.js.json`. Plan: [`uk-axion-now.md`](../adapter-plans/uk-axion-now.md) (written before the build; the audit entry documents the HTTP 429 problem on `.js`, later handled by the soft-deadline and error logic below).
- Suggest filter (`_parse_suggest`): product `type` equals `singles` and tags contain `magic` (case-insensitive); title `Name (<collector no>) - <SET>` is split by `_TITLE_RE` into name and set code; the product `body` HTML supplies the exact name (`.product-description-name`) and the edition (`.product-description-set-name`); name filter; edition filter against edition, set code or title. At most `MAX_HANDLES = 10` handles are fetched.
- Product fetch (`_parse_product`): `variants[]`, `price` in pence (`/100` gives GBP, `currency="GBP"`, `price_native` set), `option1` is the finish (`Foil` gives foil) and `option2` the condition, falling back to the variant title split on `/` (`Non-Foil / Near Mint`); `available is True` gives `stock_qty = 1`, else 0 (`stock_exact = (stock_qty == 0)`); `url = https://axionnow.com/products/<handle>`; `shop_ref` = variant id; `set_code` from the title. `filter_playable` unless `include_non_playable`.
- Concurrency and failures: product fetches run through `Deadline.gather`, are paced at 0.5 s per request (`axionnow.com` default) and share the 10 s soft deadline. Offers from the fetches that succeeded are kept; if none succeeded the first exception is raised, or `TimeoutError` when the deadline cut them off (see Soft deadline).
- Rate: `fx.rate_to_czk("GBP")` per search; with a constructor override it is used as is.

#### `arcanainn` (Arcana Inn, RO, RON)

- Code: `adapters/arcanainn.py` `ArcanaInnAdapter(ron_to_czk=None)`. Tests: `tests/test_arcanainn_adapter.py`. Fixtures: `arcanainn_lightning_bolt_suggest.json`, `arcanainn_plasma_bolt_suggest.json`, `arcanainn_sol_ring_suggest.json`. Plan: [`ro-arcana-inn.md`](../adapter-plans/ro-arcana-inn.md).
- One request only (the suggest response already has the price and `available`). Keep products with `type == "Singles"` and tag `mtg` (case-insensitive). Title `Plasma Bolt 152 Foil` is reduced by `_TITLE_RE` to the name (collector number and trailing ` Foil` removed); foil = tag `foil` or title ending ` foil`. Edition = the `<li>Set Name: ...</li>` entry in the `body` HTML (`_edition`). `price` is a decimal RON string (`price_native`, `currency="RON"`). `stock_qty = 1 if available else 0`. Condition is a constant `NM` (the shop's FAQ says singles are NM unless stated; recorded in the plan), `language`, `set_code` and `shop_ref` are `None`. `url = https://arcanainn.ro/products/<handle>`.
- Quirk: the catalog is thin on staples (plan document: "Lightning Bolt" and "Sol Ring" were not in the catalog on 2026-11-26), so empty results are normal.

#### `threeforone` (Three for One Trading, AT, EUR) - disabled by default

- Status: disabled in `build_default_adapters` since 2026-12-26 because the shop answers product pages with HTTP 429 (`Retry-After: 60`) to our client on the first request (verified 2026-12-26 from the production server and a second network), and the suggest endpoint alone has no per-variant price, condition or foil. The catalog marks it `long_term_unavailable`. To re-enable, put `ThreeForOneAdapter()` back into `candidates` after the shop agrees.
- Code: `adapters/threeforone.py` `ThreeForOneAdapter(eur_to_czk=None)`. Tests: `tests/test_threeforone_adapter.py`, `tests/test_soft_deadline.py`. Fixtures: `threeforone_lightning_bolt_suggest.json`, `threeforone_counterspell_suggest.json` and the `*_product.js.json` files (`lightning_bolt_international`, `lightning_bolt_alpha`, `lightning_bolt_beta`, `counterspell_playtest`, `sol_ring_collectors`, `foil_greaves`, `graded_greaves`). Plan: [`at-three-for-one.md`](../adapter-plans/at-three-for-one.md).
- Suggest filter (`_parse_suggest`): `type == "mtg singles"` (`SINGLES_TYPE`), `available is True` when `in_stock_only`, parsable title (graded slabs return `None`), `_matches` (tag `Graded` rejects; name substring; edition substring against the title's edition). At most `MAX_DETAIL_FETCHES = 6` handles, de-duplicated.
- Title grammar (`_parse_title`): split on ` - `; a leading `[FOIL]` sets foil; a last part that is one of `NM EX GD LP PL HP MP` is the condition; then a last part in `_LANGUAGES` is the language; name = first part minus a trailing `( ... )`; edition = last remaining part when more than one remains. Graded titles (`CGC|PSA|BGS|CSG|TAG|SGC` followed by a digit) are dropped.
- Variants (`_parse_product`): `price` is in cents (`/100` EUR). Condition: `option2` when present (`Regular / NM`, foil if `option1` contains `foil`), else the leading token of `option1` (`EX - 37971`) when it is a condition token, else the title's condition (`Default Title`). Language: title token, else a language tag. `stock_qty = 1 if available else 0`, `stock_exact = (stock_qty == 0)`. `url = https://shop.threeforonetrading.com/products/<handle>`; `shop_ref` = variant id; `set_code` none.
- Failure behaviour: fetches via `Deadline.gather`, paced 0.5 s per request; the shop rate-limits `.js` fetches with HTTP 429 (plan document: about 25 requests in a few minutes, `Retry-After: 60`); partial results are kept, and a search in which every fetch failed re-raises the first error (or raises `TimeoutError` if nothing finished in time).

#### `playin` (Play-in, FR, EUR): Next.js server action

Not Shopify; listed here because it is a two-stage JSON-ish scrape.

- Code: `adapters/playin.py` `PlayinAdapter(eur_to_czk=None)`. Tests: `tests/test_playin_adapter.py`. Fixtures: `playin_search_lightning_bolt.txt` (raw action response), `playin_card_2337_lightning_bolt.html` (card page). Plan: [`fr-playin-magicbazar.md`](../adapter-plans/fr-playin-magicbazar.md) (the top of the file records an early "not implemented" state; the section "2026-11-26 search capture" supersedes it).
- Stage 1, discovery: `POST https://www.play-in.com/en/recherche?q=<name>` with headers `Next-Action: <action id>`, `Content-Type: text/plain;charset=UTF-8`, `Accept: text/x-component` and body `[{"searchTerms": <name>, "lang": "en", "page": 1, "filters": {"family": ["1"], "searchType": ["CARDS"]}, "orderBy": []}]` (`MAGIC_FAMILY_ID = "1"`). The response is RSC "flight" text; `parse_search` takes the line whose JSON has `items` and `totalCount` and returns each `item.card`. `_pick_cards` keeps cards whose `englishName` (or `transName`) contains the query, exact names first, at most `MAX_CARDS = 4`.
- Action id: build-specific. `self._action_id` starts at `DEFAULT_ACTION_ID`. On HTTP 400 with response header `x-nextjs-action-not-found`, `_rediscover_action` loads the search page, scans every `/_next/static/chunks/*.js` referenced there for `createServerReference("<id>", ..., "fetchSearchResults")` (`_ACTION_RE`) and retries once (`_search_cards` has two attempts). If the regexes stop matching after a site deploy this is the first thing to fix.
- Stage 2, offers: for each picked card `GET https://www.play-in.com/en/carte/<_id>/<slug>` (`card_url`; the slug is derived from `englishName`, the site ignores it), fetched concurrently with `gather(return_exceptions=True)` (so no soft deadline; failures are tolerated unless all fail, then the first is raised). The page embeds the data in `self.__next_f.push([1, "..."])` script chunks; they are joined, then every `{"__typename":"CardProduct"` object is decoded with `json.JSONDecoder.raw_decode` and de-duplicated by `_id`.
- Mapping: `card_name` = `transName` (English on `/en/`); `edition` = `linkedEdition.transName`; `set_code` = `linkedEdition.codeName` upper-cased; price = `sellPrice`, fallback `discountedPrice` (EUR, `price_native`); `stock_qty` = `quantity` (exact); condition = `cardData.declination.grading.name` through `_CONDITIONS` (`mint/nmint` NM, `exc` and `excellent` EX, `good` GD, `played` PL, `poor` HP) with `normalize_condition` as fallback; language = `declination.lang.transName` through `_LANGUAGES` (`English` EN, `French` FR, `Japanese` JP, ...); foil = `bool(declination.foil)`; `shop_ref` = the offer's own `_id`; `url` = the card page.
- Filters: name filter on `transName`, edition filter (substring of edition name, or equality with the set code), in-stock filter, `filter_playable`.
- Cost: card pages are large (the plan measured about 600 KB each; up to 4 per search). Not verified: current page size and whether Cloudflare throttles bursts (plan: a 522 during early recon).
- Docs drift (corrected in `docs/adapter-plans/README.md`): it used to call this shop "opt-in via `CZ_MTG_ENABLE_PLAYIN=1`"; no such variable exists. It was registered by default until 2026-12-12; since then it is commented out of `build_default_adapters` because the shop's terms of sale (section 19.1) restrict automated access and stock monitoring (owner decision). It has no catalog notice, so the web hides it. To re-enable: add `PlayinAdapter()` back to `candidates`.

### International: HTML and other APIs

#### `mtgspot` (MTGSpot, PL, PLN, JSON gateway)

- Code: `adapters/mtgspot.py` `MtgspotAdapter(pln_to_czk=None)`. Tests: `tests/test_mtgspot_adapter.py`, `tests/test_adapter_robustness.py`. Fixture: `mtgspot_lightning_bolt.json`. Plan: [`pl-mtgspot.md`](../adapter-plans/pl-mtgspot.md) (the plan documents that the Nuxt SSR payload does not carry offers, which is why the gateway API is used).
- Request: `GET https://gateway.mtgspot.pl/api/shop/articles` with params `filter[name]=<name>`, `filter[id_category]=1` (`SINGLES_CATEGORY`), `sort=name`, `page[limit]=100`, `page[offset]=0`, and `filter[is_in_channel]=1` when `in_stock_only`. Headers: `X-Api-Key: <API_KEY constant>`, `X-Game-Id: 1` (`GAME_ID`), `Accept`, `Origin`, `Referer: https://mtgspot.pl/single`. The key is a constant in the module (`API_KEY`); the plan describes it as the key embedded in the shop's own front end, and it may rotate (a changed key would show up as 401/403 errors). Only the first page of 100 is read. Paced 0.25 s.
- Response: `{"response": {"total": n, "data": [{"id", "attributes": {...}}]}}`. Keep `attributes.type == "single"` rows whose `title` contains the query.
- Mapping: `card_name` = `title`; `edition` = `expansion_name`; price = `attributes.price` (PLN string; `price_native`, `currency="PLN"`; non-finite or negative skipped); `stock_qty` = `max(0, int(stock))`; condition = `normalize_condition(condition)` then `Condition[...]`; language = `attributes.language` through `_LANGUAGES` (`english` EN, `german` DE, `japanese` JP, `chinese simplified` ZHS, ...), else the raw string; foil = `is_foil is True`; `shop_ref` = item `id`; `url` = `https://mtgspot.pl/single?search=<card_name>`; `set_code` none.
- Filters: name, edition (against `expansion_name`), in-stock, `filter_playable`.

#### `magiccorporation` (MagicCorporation, FR, EUR, Laravel HTML)

- Code: `adapters/magiccorporation.py` `MagicCorporationAdapter(eur_to_czk=None)`. Tests: `tests/test_magiccorporation_adapter.py`. Fixtures: `magiccorporation_sol_ring.html`, `magiccorporation_lightning_bolt.html`. Plan: [`fr-magiccorporation.md`](../adapter-plans/fr-magiccorporation.md) (section 14 records that on 2026-11-26 the origin answered 502 for every URL; the adapter was left unchanged).
- Request: `GET https://boutique.magiccorporation.com/recherche?q=<name>`; one page.
- Rows: each `form.js-cart-row` inside a `tr`. Skipped when the hidden `type` input exists and is not `carte` (sealed products use other types), when the product id (`input[name="id"]`) or the card link is missing. Name: the small grey span inside `a[href*="/carte/"]` (`span.block.text-xs.text-gray-500`), falling back to `span.block.text-white`. Edition: the `title` (else text) of `a[href*="/cartes/"]`. Set code: the code in the Scryfall set-icon URL `svgs.scryfall.io/sets/<code>.svg` found in the row HTML (`_SET_CODE_RE`).
- One offer per `select[name="variant"] option` whose `value` is in `{vo, vf, vo_foil, vf_foil}`: price is the text `... · 25,00 €` parsed by `_EUR_RE`; stock is the option's `data-max`; language `EN` for `vo*` and `FR` for `vf*`; foil for `*_foil`; condition constant `NM` (search results list new copies only; the plan says the detail pages label that stock NM); `shop_ref = "<id>:<variant>"`; `url` = the card link href (absolute in the fixtures, used as is).
- Filters: name (the name above), edition against edition or set code, in-stock, `filter_playable`.

#### `jkentertainment` (JK Entertainment, DE, EUR, Shopware) - disabled by default

- Code: `adapters/jkentertainment.py` `JkEntertainmentAdapter(eur_to_czk=None)`. Tests: `tests/test_jkentertainment_adapter.py`, `tests/test_adapter_robustness.py`. Fixtures: `jkentertainment_lightning_bolt.html`, `jkentertainment_counterspell.html`, `jkentertainment_sol_ring.html`, `jkentertainment_lightning_bolt_2026-11-26.html` (the "no product found" page). Plan: [`de-jk-entertainment.md`](../adapter-plans/de-jk-entertainment.md). Status: disabled in `build_default_adapters` because the shop dropped MTG singles (audit 2026-11-26: searches answer "kein Produkt gefunden", Sol Ring only hit Yu-Gi-Oh). Not verified: whether MTG returned since.
- Request: `GET https://www.jk-entertainment.de/search?search=<name>`; one page.
- Parsing: the page inlines `var onEventDataLayer = JSON.parse('...')` (`_DATA_LAYER_RE`; decoded as JSON, with a `unicode_escape` fallback). The event must be `view_item_list`; `ecommerce.items[]` is the result list. Items whose `item_category` matches `_NON_MTG_RE` (Yu-Gi-Oh, Pokémon, One Piece, Digimon, Lorcana, Flesh and Blood, Speed Duel, Weiss, Vanguard) are dropped.
- Mapping from an item: `item_name` split on the last ` - ` into name and edition (else a non-`MTG` category root becomes the edition); a DOM `Edition:` characteristic of the product card overrides the edition (`_labeled_characteristic`); `item_id` = `<id>#<condition>#<language>#<FO|nFO>#<...>` (example `16589#NM#EN#nFO#nFI`), needs at least 4 `#` parts: condition = `normalize_condition(part[1])`, language = part 2 through `_LANGUAGES` (`EN` English, `GE` German, ...), foil = part 3 equals `FO`. Price = `item.price` EUR.
- DOM alignment: the HTML anchors `a.product-name` are matched to dataLayer items by index only when both have the same length (`aligned`). Then `url` is the anchor href (via `urljoin`), `shop_ref` the 32-hex id in `/detail/<hex>`, and the stock is the `max` attribute of `input.product-detail-quantity-input` (exact). When not aligned the offer links to the search URL, has no `shop_ref`, and stock is an invented 1 with `stock_exact=False`.
- Filters: name filter, edition filter, in-stock filter, `filter_playable`.
- Plan note: the dataLayer exposes only the default variant per listing.

#### `bazaarofmagic` and `spellenwinkel` (NL, EUR, "Bazaar Games" platform) - disabled by default

- Code: `adapters/bazaargames.py` `BazaarGamesAdapter(shop_id, base_url, eur_to_czk=None, enrich_detail=False)`; the registry builds two instances. Tests: `tests/test_bazaargames_adapter.py`, `tests/test_adapter_robustness.py`. Fixtures: `bazaarofmagic_lightning_bolt_singles.html`, `bazaarofmagic_sol_ring_singles.html`, `bazaarofmagic_lightning_bolt.html`, `bazaarofmagic_sol_ring.html`, `bazaarofmagic_detail_lightning-bolt-magic-2011.html`, `spellenwinkel_sol_ring_singles.html`, `spellenwinkel_sol_ring.html`. Plan: [`nl-bazaar-spellenwinkel.md`](../adapter-plans/nl-bazaar-spellenwinkel.md) (recon with a browser agent; the adapter now sends the honest `USER_AGENT` like all others). Status: both ids were removed from `build_default_adapters` on 2026-12-11. `bazaarofmagic`: with the honest agent the first request is answered 200 and every following one 429 (Cloudflare rate-limits non-browser agents); it is not supported for now and the shop is not being contacted (owner decision 2026-12-12). The catalog shows it greyed out (`notice = "long_term_unavailable"`, see Shop catalog). `spellenwinkel`: no Magic singles catalogue, always 0 offers; hidden in the web. To re-enable: add `BazaarGamesAdapter(shop_id="bazaarofmagic", base_url="https://www.bazaarofmagic.eu")` (and/or the `spellenwinkel` instance, `https://www.spellenwinkel.nl`) back to `candidates` and drop the id from `LONG_TERM_UNAVAILABLE`. Not verified: whether the 429 behaviour persists.
- Request: `GET <base_url>/en-WW/query?name=<name>&tab=singles`; one page. Spellenwinkel has no MTG singles catalogue (plan, live recon 2026-07-21: `div.singles` never appears), so it legitimately returns `[]` (and is therefore disabled); the adapter would pick up singles if the shop adds them. Not verified: current state.
- Tile parsing: `div.singles`; link `div.thumb a[href]` made absolute with `urljoin(base_url, href)` and accepted only when `is_same_site(url, host)`, else the offer keeps `base_url`; the link `title` attribute is `More information about <Name> - <Edition>` (prefix `_TITLE_PREFIX` removed, split on the last ` - `); a trailing `(foil)` sets foil and `(#123)` collector-number suffixes are stripped (`_FOIL_RE`, `_COLLECTOR_RE`); other parenthesised treatments stay in the name. Price from `div.price-display span.nowrap` (`€ 2,60`, comma decimal, dot thousands). Stock: the presence of `a.button.cta.cart.buy` means in stock, mapped to `stock_qty = 1`, `stock_exact = False` (the listing has no quantity; the plan says quantity is JS-only). Condition constant `NM`, `language` and `set_code` none. `shop_ref` = the numeric tail of the product URL, else `data-id` of `div.name a.list.toggle`.
- Optional detail enrichment (`enrich_detail=True`, off by default, also off in the registry code): the fetches run through `Deadline.gather` and none starts once the soft deadline has passed (offers not enriched keep their listing data); each is `GET offer.url` (same-site check, `follow_redirects=False`), reads the JSON-LD `Product` (`_find_product`, also inside `@graph`), and overwrites name, edition (`category`), foil, price, stock (`InStock` becomes 1 non-exact, `OutOfStock` 0) and `shop_ref` (`sku`); a final in-stock filter is re-applied. Failures are swallowed.
- Filters: name, edition, in-stock, `filter_playable`.

#### `traderonline` (Trader-Online, DE, EUR, OXID HTML)

- Code: `adapters/traderonline.py` `TraderOnlineAdapter(eur_to_czk=None)`. Tests: `tests/test_traderonline_adapter.py`. Fixtures: `traderonline_sol_ring.html`, `traderonline_lightning_bolt.html`. Plan: [`de-trader-online.md`](../adapter-plans/de-trader-online.md) (recommends a browser User-Agent; no longer true: the search request carries the honest `USER_AGENT`, see User-Agent).
- Request: `GET https://trader-online.de/index.php?lang=1&cl=search&searchparam=<name>&_artperpage=100`; one page.
- Tiles: `div.card.product-card`. Skipped when the link (`a.stretched-link[href]`) is missing or contains `/card-purchase/` or `/card-purchase-` (buy-list rows show what the shop pays), and when the tile has neither a product-code image nor an `Edition` attribute (accessories, sealed). Name: `.card-title`, or the image `alt` when the title is truncated with an ellipsis; `strip_card_suffixes`. Edition: `ul.attributes li` with `<strong>Edition:</strong>` and a `<span>` value. Set code and language: regex `([A-Z0-9]{2,4})-([A-Z]{2})\d+` on the product image `src` (`_PRODUCT_CODE_RE`). Price: `.grid-price .price-pre` (euros) plus `.price-decimal` (cents); a nested struck `.oldPrice` is ignored. Stock: `span.stockFlag`; text `not available` / `unavailable` / `out of stock` gives 0; icon class `text-success` or text `ready for shipping` gives 1; else 0 (`stock_exact = (stock_qty == 0)`). Condition constant `NM` (the shop sells NM/Mint; the plan). Foil: suffix, or `foil` in name/edition. `shop_ref`: `button.divi-add-to-cart[data-id]`, else the `anid` query parameter of the account/wishlist link. `url`: `urljoin(BASE, href)` (no same-site check).
- Filters: name, edition against edition or set code, in-stock, `filter_playable`.

#### `magicmadhouse` (Magic Madhouse, UK, GBP, BigCommerce) - disabled by default

- Code: `adapters/magicmadhouse.py` `MagicMadhouseAdapter(enrich_variants=False, max_pages=1, gbp_to_czk=None)`. Tests: `tests/test_magicmadhouse_adapter.py`, `tests/test_adapter_robustness.py`. Fixtures: `magicmadhouse_search_ragavan.html`, `magicmadhouse_product_sun_spider.html`, `magicmadhouse_attributes_sun_spider.json`. Plan: [`uk-magic-madhouse.md`](../adapter-plans/uk-magic-madhouse.md), section 14 (2026-11-26): the shop's Cloudflare managed challenge answers the Python client (HTTP 403, `cf-mitigated: challenge`) even with the browser User-Agent used at that time, while `curl` gets 200; only fingerprint impersonation, a headless browser or cookies would help, which the plan records as out of policy. Not verified: whether the block still applies.
- Request: `GET https://magicmadhouse.co.uk/search.php?search_query=<name>[&page=N]` with the shared honest User-Agent; `max_pages` (clamped to 1 to 4) pages, stopping when a page returns fewer than 16 products. The search is cross-game, so products are kept only when `brand.name == "Magic: The Gathering"`.
- Data source: the page's `var BODL = JSON.parse("...")` (`_BODL_RE`; the string is JSON-encoded twice), `search.products[]`.
- Mapping: name from `name` (split on the last ` | ` into name and edition; `(Foil)`, `(Reverse Holo)` and a trailing `[...]` removed); edition from custom field `magic set`, else the name suffix; `language` from custom field `language` (`english` EN, `german` DE, ...); `set_code` = second `-`-separated part of the SKU; foil if the name has `(Foil)`, the `single cards` custom field says foil (not non-foil), or the SKU's last segment matches `[AB]\d`; price = `price.with_tax.value` GBP; stock = integer `stock_level`, else availability text heuristics (`out of stock` 0; `dispatch`/`in stock`/`available` 1; else 0), `stock_exact` False when no numeric `stock_level`; condition UNKNOWN; `url` = product URL without query string (`_canonical_url`); `shop_ref` = product id. Name filter is token-insensitive (`_name_matches`).
- Optional enrichment (`enrich_variants=True`): for up to `MAX_ENRICH_PRODUCTS = 5` products with `has_options`, fetch the product page, read `.form-options--condition` inputs `attribute[<id>]`, and POST `https://magicmadhouse.co.uk/remote/v1/product-attributes/<product id>` once per option (form fields `action=add`, `product_id`, `qty[]=1`, `attribute[<id>]=<value>`, header `X-Requested-With: XMLHttpRequest`). The response gives exact price (`price.with_tax.value`), stock (`available_to_sell`, else `available_on_hand`; 0 when `instock` or `purchasable` is false) and condition (from the option's `data-sid` / label title). When some options fail, the BODL fallback offer is appended unless a variant already has the same price and condition. The per-product enrichment runs through `Deadline.gather`: a product whose enrichment has not finished at the soft deadline (or that raised) keeps its listing offer.
- Filters: edition against edition or set code, in-stock, `filter_playable` (the edition filter and the in-stock filter run after enrichment).

#### `magicstore` (Magic Store, IT, EUR, WooCommerce) - disabled by default

- Status: disabled in `build_default_adapters` since 2026-12-21 because the shop answers every request from the production server with HTTP 403 (it was also unreachable from a test machine on 2026-12-12). The catalog marks it `long_term_unavailable`, so the web shows it greyed out. To re-enable, put `MagicStoreAdapter()` back into `candidates` after confirming from the server that a search returns 200.

- Code: `adapters/magicstore.py` `MagicStoreAdapter(eur_to_czk=None, scryfall=None)`. Tests: `tests/test_magicstore_adapter.py` (respx mocks for the shop and for Scryfall), `tests/test_review_adapters.py` (`test_magicstore_known_names_times_out_to_literal_name`), `tests/test_honest_user_agent.py`. Fixtures (directory `tests/fixtures/magicstore/`): `search_sol_ring.html`, `search_counterspell.html`, `search_lightning_bolt.html`, `search_burst_lightning.html`, `search_forest_page1_first6rows.html`, `variations_sol_ring.json`, `variations_burst_lightning.json`. Plan: [`it-magicstore.md`](../adapter-plans/it-magicstore.md) (rewritten 2026-12-11; the shop's old custom PHP site and its `ricerca.php?q=...&id_cat=9` search are gone, the old fixtures `magicstore_*.html` in `tests/fixtures/` are leftovers of that site).
- Site: WordPress + WooCommerce (Woostify theme). One WooCommerce *variable product* per printing (set); its title is the Italian printed name, the English name is in a separate span; variations are condition x language x foil, one row per stock lot. The adapter uses two endpoints, both allowed by the shop's `robots.txt` (it never builds an `add-to-cart` URL):
  1. HTML site search `GET https://www.magicstore.it/?s=<name>&post_type=product` (further pages `/page/N/?s=...`, `_search_url`). It is the only search that matches the English name. About 1 MB, 50 rows per page, in-stock printings first, no prices.
  2. Store API `GET https://www.magicstore.it/wp-json/wc/store/v1/products?type=variation&parent=<id,id,...>&per_page=100` (`_variations_url`, header `Accept: application/json`): one request for all matched printings, with price, stock text and a permalink carrying the attributes.
- Pipeline (`search`): a shared `Deadline()` starts first. `_known_names` (Scryfall) and the FX lookup start concurrently; the names are awaited first because they decide which rows count. Then `fetch_printings` reads search pages 1 to `MAX_SEARCH_PAGES = 3` (page N+1 only when the page had matching rows, the `main.site-main` has an `a.next` link and the soft deadline has not passed). The matched printings that are in stock (all of them when `in_stock_only=False`), at most `MAX_PARENTS = 50`, go into one variations request; further pages up to `MAX_VARIATION_PAGES = 3` while `X-WP-TotalPages` says so and the soft deadline allows. No matched printing in stock means no variations request. Typical cost: 2 requests. Every shop request uses `_SHOP_TIMEOUT = httpx.Timeout(18.0, connect=5.0)` (the shop is slow); paced 0.5 s per request start by default (`magicstore.it` in `http_client._load_host_intervals`). HTTP errors on either request raise (shop `error`); a variations payload that is not a JSON list raises `ValueError("magicstore: variations payload is not a list")`; a search page without `main.site-main` yields no rows (empty success).
- Name matching (`_known_names`): the site search is fuzzy (Sol Ring also returns Solcaflutti Audace and Art Series cards). The query is resolved to the canonical English name with `ScryfallClient.resolve(query.name)` (fuzzy); keys are `_norm_name` of the canonical name, of `info.printed_names.values()` and of `ScryfallClient.printed_names(canonical)`, plus the front face of every `//` name (`_norm_name` is accent-, case- and punctuation-insensitive and writes split names as `front // back`). The whole lookup runs under `asyncio.wait_for(..., SCRYFALL_TIMEOUT_S = 6.0)`; on `TimeoutError`, `httpx.HTTPError` or `ValueError` it is logged as a warning and the key set is just the literal query name (`canonical` = the typed name): precision over recall. The adapter's own `ScryfallClient` ignores the service backoff on purpose. A row matches (`_row_matches`) when `_norm_name(english name)` is in the keys, or, when the row has no English name, `_norm_name(Italian title)`.
- Row parsing (`_parse_rows`, `_parse_row`): `main.site-main li.product` (the featured carousels outside `main` are ignored). A row is a Magic single only when its classes contain both `product_cat-carte-singole` and `product_cat-magic-single` (`_SINGLE_CLASSES`; sealed product, Yu-Gi-Oh!, Pokemon and books lack one); it needs a `post-<id>` class (`_PRODUCT_ID_RE`) and a `h2.woocommerce-loop-product__title`. English name: `span.meta-custom-englishName` with a trailing `(V.n)` decoration removed (`_VARIANT_SUFFIX_RE`). Edition: `span.meta-custom-set` with the collector number `<n.44>` removed (`_SET_NUMBER_RE`). `in_stock` is the `instock` class (coarse; the variations carry the real stock).
- Variation to offer (`_variation_offer`): skipped when the `permalink` is empty, contains `add-to-cart`, or fails `is_same_site(url, "www.magicstore.it")`. The attributes are the permalink's query parameters (machine slugs): `attribute_pa_condition`, `attribute_pa_language`, `attribute_pa_isfoil`, `attribute_pa_isaltered`, `attribute_pa_issigned`. Altered (`isaltered=yes`) and signed (`issigned=yes`) variations are skipped (collectibles, not the plain single).

  | Offer field | Source |
  |---|---|
  | `card_name` | the printing's English name, else the canonical name. |
  | `edition` | the printing's set label (Italian for older sets, not mapped to English; the edition filter compares against this label). |
  | `set_code` | `None`. |
  | `condition` | `normalize_condition(attribute_pa_condition)` (`mt` NM, `nm`, `ex`, `gd`, `lp`, `pl`, `po` HP). Only NM was seen live (plan). |
  | `language` | `attribute_pa_language` with `_` replaced by a space (`english`, `italian`, `simplified chinese`); `Offer` normalises it. |
  | `foil` | `attribute_pa_isfoil == "yes"`. |
  | `price_native`, `price_czk` | `prices.price` in minor units (`"228"` with `currency_minor_unit` 2 is 2.28 EUR, `_minor_units`); rows with a missing, non-finite or `<= 0` price are skipped; `price_czk = round(eur * rate, 2)`; the shop's prices are consumer prices (VAT treatment: Not verified, see the plan). |
  | `stock_qty`, `stock_exact` | `is_in_stock` false gives 0 (exact). Otherwise the first integer in `stock_availability.text` (`14 disponibili`), else `low_stock_remaining`; with no number the offer is `1` and `stock_exact=False`. |
  | `url` | the variation permalink (`.../?attribute_pa_condition=nm&...`). |
  | `shop_ref` | the variation id. |
- Filters (`_build_offers`): edition filter = case-insensitive substring of the printing's edition (no match when the printing has none), in-stock filter on the final offers (sold-out lots stay listed by the shop and are returned only with `in_stock_only=False`), `filter_playable` unless `include_non_playable`. Several variations can share condition/language/foil (separate stock lots with different prices); each is one offer.
- `parse(html, query)` still calls Scryfall (`_known_names`), but a saved search page carries no prices, so it yields no offers by itself (empty and garbage input give `[]`); use `search` with a respx mock for tests.
- Not verified: current shop behaviour after the 2026-12-11 recon (shop answers the honest agent; page size and timing as in the plan); whether the Store API list keeps the `permalink` attribute query format.

### Other shops

#### `faraos` (Faraos Cigarer, DK, DKK, Angular SPA + JSON API)

- Code: `adapters/faraos.py` `FaraosAdapter(dkk_to_czk=None)`. Tests: `tests/test_faraos_adapter.py`. Fixtures: `faraos_lightning_bolt_sub0.json` .. `_sub3.json`, `faraos_counterspell_sub0.json`, `faraos_sol_ring_sub0.json` (top-level keys `searchListSelection`, `htmlDocument`, `menuIds` removed). Plan: [`dk-faraos-cigarer.md`](../adapter-plans/dk-faraos-cigarer.md).
- Request: `POST https://shopws.faraos.dk/api/1/items/filtered`, JSON body from `_request_body(name, sub_page)` (copied from the Angular bundle's search dialog call: `inSearchDialog: true`, `searchString`, `sortOrder: 5`, `subPage`, `page: 1`, and a list of null/false filter fields), headers `Accept`, `Origin`, `Referer`. Queries shorter than `MIN_SEARCH_LEN = 3` return `[]` without a request.
- Pagination: `subPage` 0 is fetched first; only when it returns exactly `SUBPAGE_SIZE = 8` items are subPages 1 and 2 (`MAX_SUBPAGES = 3` in total) fetched, concurrently via `asyncio.gather(..., return_exceptions=True)`. A failing later subPage no longer fails the search: the offers of the pages that worked are kept, and the first error is raised only when no offers were found at all. A failing subPage 0 still raises. The API reports no total. The cap was lowered from 6 to 3 on 2026-11-26 because broad queries took 3 to 10 s per subPage (plan).
- Items: keep `menuPath` starting with `/games/kortspil/magicenkeltkort/` (`MTG_MENU_PREFIX`; the search is fuzzy and returns jewellery, comics, other games) whose `displayName` contains the query. One offer per `usedConditions[]` row: price `price.price` DKK (item-level `status.normalPrice` is a "from" price and not used); stock `max(0, int(available))` (negative values were seen); condition `normalize_condition(row.name)` (labels like `Near Mint`, `Slightly Played\n`); `foil = row.foil is True`; `edition` = `displayName2` plus ` (<note>)` when the row has a `note` (`Showcase`, `Alt Art`, `Surge Foil`); `shop_ref` = `barcode`; `url` = `https://www.faraos.dk` + `menuPath` + `/` + `itemPath`; `language`, `set_code` none. Edition filter compares against `displayName2` only.
- Not verified: the product URL pattern (the plan notes the shop returns the SPA shell with 200 for any path, so the route comes from the bundle only).

#### `manaleak` (Manaleak, UK, GBP, OpenCart)

- Code: `adapters/manaleak.py` `ManaleakAdapter(gbp_to_czk=None)`. Tests: `tests/test_manaleak_adapter.py`, `tests/test_soft_deadline.py`. Fixtures: `manaleak_search_lightning_bolt.html`, `manaleak_search_counterspell.html`, `manaleak_search_sol_ring_p1.html`, `manaleak_search_sol_ring_p2.html`, `manaleak_search_empty.html`, `manaleak_product_annul.html`, `manaleak_product_counterspell_foil.html`. Plan: [`uk-manaleak.md`](../adapter-plans/uk-manaleak.md) (verified 2026-11-26).
- Request: `GET https://www.manaleak.com/index.php?route=product/search&search=<name>&category_id=416&sub_category=true&limit=100` (+ `&page=2`). Category 416 is "Magic the Gathering Singles" including sub-categories (drops sealed, accessories, other games). Total pages come from the footer text `(N Pages)` (`_PAGES_RE`); at most `MAX_PAGES = 2` pages (200 rows), page 2 only if the soft deadline allows.
- Layout guard: when no `div.product-list-item` rows and no `p.text-empty` "no results" marker exist, `_parse_page` raises `RuntimeError("manaleak search layout changed ...")`. This is the only adapter that fails loudly on an unrecognised page (the circuit breaker treats a `RuntimeError` as a neutral outcome, not a shop fault).
- Listing rows: name `div.name a` (`product_id` from its `product_id=` href parameter); trailing ` - Foil` sets foil and is stripped; variant text such as `(Borderless)` stays in the name; edition = text of the first `div.description a`; price `div.price` (`£12.00`, thousands comma allowed); `outofstock` class gives stock 0, else 1 with `stock_exact=False`; condition UNKNOWN (the listing price is the Mint/Near Mint price but the in-stock flag means any condition). The site search also matches descriptions, so a name filter is applied. `url` = `https://www.manaleak.com/index.php?route=product/product&product_id=<id>`; `shop_ref` = product id.
- Enrichment (`_enrich`): the first `MAX_DETAIL_FETCHES = 6` in-stock offers get their product page fetched concurrently through `Deadline.gather` (errors and deadline cancellations leave the listing offer). `parse_product` reads `div.option-select select option` texts of the form `Mint/Near Mint (£12.00) - Qty:2` (`_OPTION_RE`, `_QTY_RE`) and emits one offer per option with `Qty > 0`: condition from `_OPTION_CONDITIONS` (`mint/near mint` NM, `light play` LP, `played` PL, `heavy play` HP; others such as `Damaged` give UNKNOWN), price from the option (they differ by condition), exact quantity, `stock_exact=True`. In-stock rows beyond the sixth keep UNKNOWN condition, quantity 1 and the NM price (plan, "Risks").
- Filters: name, edition, in-stock (applied to listing rows before enrichment), `filter_playable`.

#### `cardmarket` (Cardmarket, DE, EUR, OAuth1 API) - only with credentials

- Code: `adapters/cardmarket.py` `CardmarketAdapter(credentials=None, eur_to_czk=None, max_results=5)`, `MkmCredentials`, `build_oauth1_authorization_header`. Tests: `tests/test_cardmarket_adapter.py` (JSON built inline, plus request-signing checks). No fixture file and no plan document; the README section "Optional: enable Cardmarket" describes it and states it was not tested live (Cardmarket paused API signups). Not verified: everything about the live API.
- Credentials: `MKM_APP_TOKEN`, `MKM_APP_SECRET`, `MKM_ACCESS_TOKEN`, `MKM_ACCESS_TOKEN_SECRET` (all four required, else the adapter is not registered), optional `MKM_API_BASE` (default `DEFAULT_API_BASE = https://api.cardmarket.com/ws/v2.0/output.json`) and `MKM_EUR_TO_CZK`. `search()` returns `[]` when constructed without credentials.
- Request: `GET {api_base}/products/find?search=<name>&idGame=1&exact=false` (`MTG_GAME_ID = 1`) with an `Authorization: OAuth ...` header built by `build_oauth1_authorization_header` (HMAC-SHA1, realm = full request URL including the query string, signing key `app_secret&access_token_secret`). HTTP 401/403 logs a warning (first 200 characters of the body) and returns `[]`, so bad credentials look like "no offers", not like an error.
- Mapping (`_parse_find_payload`): products whose `enName`/`name` contains the query are selected first (the name filter runs before the cap, so non-matching products do not use up slots), then the first `max_results = 5` of those are used; edition = `expansionName` or `expansion.enName`; set code = `expansion.abbreviation` or `expansionCode` (upper-cased); price = first positive of `priceGuide.TREND`, `AVG`, `LOW`, then `priceFrom`, `lowest`, `averagePrice`; a second foil offer when `TRENDFOIL`, `AVGFOIL`, `FOIL_LOW` or `LOWFOIL` is positive. Both offers: condition UNKNOWN, `stock_qty = 1`, `stock_exact=False` (a price-guide aggregate, no real stock), `language` None, `url` = `website` or `url` or `/en/Magic/Products/Singles/<name>`, always joined onto `https://www.cardmarket.com` (MKM API 2.0 gives `website` relative to the site root; a relative link would be dropped by the aggregator's link check). `in_stock_only` and `include_non_playable` have no effect. `parse()` raises `NotImplementedError`.

### Shops investigated but not built

`docs/adapter-plans/be-outpost.md` (Outpost Game Centers, Cloudflare WAF block) and `uk-chaos-cards.md` (Chaos Cards, Cloudflare managed challenge) record evidence that the shops cannot be read with the project's client; no code, fixtures or tests exist. The gap surveys (`europe-gap-survey-2026-11.md`, `europe-gap-survey-2026-11-wave2.md`) list further candidates.

## How to add a new shop

1. Recon the shop first (see `docs/adapter-plans/README.md` for the plan skeleton): find the cheapest anonymous endpoint (Shopify `suggest.json`, JSON API, server-rendered HTML), check that the shop accepts the project's honest default User-Agent (do not work around a block with a browser string: `tests/test_honest_user_agent.py` forbids it), check `robots`/terms yourself, note the currency and whether stock quantities are exact.
2. Write `src/cz_mtg_compare/adapters/<shop>.py` with a `ShopAdapter` subclass:
   - class attributes `shop_id` and `base_url`; leave the `supports_*` flags False unless you implement the account methods;
   - a constructor with a currency override (`eur_to_czk: float | None = None`) storing `self._<ccy>_override` and `self._<ccy>_to_czk = fx.rate_to_czk_nolive("<CCY>", override=...)`; in `search()` use the override when given, else `await fx.rate_to_czk("<CCY>")`;
   - `base_url` must be the https site of the shop; every `Offer.url` must be https on that host or a subdomain, otherwise `aggregator._sanitize_offers` drops the offer;
   - `search()`: `client = await get_client()`, every request inside `async with host_slot("<bare host>")`, `resp.raise_for_status()`, then parse; `Deadline()` first when it fetches several pages or detail URLs;
   - `parse(html, query)` for fixture tests;
   - the filters from "Rules every `search()` must follow".
3. `src/cz_mtg_compare/models.py`: add the id to the `ShopId` literal and to `ALL_SHOPS` (same position in both).
4. `src/cz_mtg_compare/adapters/__init__.py`: import the class, add it to `__all__`, add an instance to `candidates` in `build_default_adapters` (or leave it out with a comment when it ships disabled).
5. `src/cz_mtg_compare/web/catalog.py`: add `_SHOP_METADATA[<id>] = (label, country, currency, home_url)`. Without a row the web catalog shows the id as label, country `EU`, currency `EUR`, empty URL.
6. New currency only: add it to `fx.STATIC_DEFAULTS` and `fx.ENV_VARS` (`CZ_MTG_<CCY>_TO_CZK`); the CNB sheet must publish that code, otherwise live rates stop working for every currency (`_fetch_cnb` requires all `STATIC_DEFAULTS` codes). Add a row to the README configuration table and a test in `tests/test_fx.py`.
7. Pacing: if the shop rate-limits, add its host to `http_client._load_host_intervals` defaults (and to the lists in `tests/test_http_pacing.py`).
8. Fixtures: save real responses as `tests/fixtures/<shop>_<card>[_<yyyy-mm-dd>].<ext>` (the exact body the adapter parses; strip personal data, session ids and anything large and irrelevant).
9. Tests `tests/test_<shop>_adapter.py` (pattern: fixture + `adapter.parse(...)`, `eur_to_czk=25.0` style override for deterministic prices, `respx` for the `search()` path): parse of the fixture, in-stock filter, edition filter, foil/condition/language mapping, name filter against fuzzy neighbours, empty and garbage input, HTTP 5xx propagation. Then register the shop in the shared lists:
   - `tests/test_adapter_robustness.py` (empty/garbage parse),
   - `tests/test_account_features_more_shops.py` `test_capability_flags_per_shop` (`read_only_adapters`; it includes the code-disabled shops too),
   - `tests/test_server_capability_gate.py` `NEW_READ_ONLY_SHOPS` (read-only shops that are enabled by default only; the code-disabled ones are not listed there, so the four lists are deliberately not identical),
   - `tests/test_aggregator.py` `NEW_SHOPS` and `tests/test_shop_optout.py` `UNCONDITIONAL_SHOPS` (default registration; a shop that ships disabled goes into `test_dead_shops_not_in_default_set` / `test_paused_shops_not_in_default_set` instead),
   - `tests/test_honest_user_agent.py` (nothing to add for a new adapter: its module scan covers every file in `adapters/`; add the new adapter to the parametrised request test only if you want its search request checked),
   - `tests/test_adapters_http.py` only for the six account-capable Czech adapters.
10. Docs: the README shop table, the account capability matrix and the architecture diagram/module list (`README.md` must change in the same PR, see `CLAUDE.md`), `docs/adapter-plans/<country>-<shop>.md` for the recon notes, and a row in the catalog tables of this document plus a per-shop section.
11. Web: shop labels and country grouping come from `/v1/shops/catalog`, so the web client needs no code change. Any per-plan shop lists (`CZ_MTG_QUOTA_ANON_SHOPS`, `CZ_MTG_QUOTA_FREE_SHOPS`) default to a fixed set; decide whether the new shop belongs in them (`web/quota.py`). Not verified: whether the private web repository keeps its own hard-coded list of shop ids.
12. Run `pytest` (the `live` marker is excluded by default, `addopts = "-m 'not live'"`).

## Debugging a broken adapter

1. Reproduce one adapter live from a Python shell (from the repository root; the repository's virtualenv is `.venv`). This sends real requests to the shop, so run it sparingly:

   ```bash
   PYTHONPATH=src .venv/bin/python - <<'PY'
   import asyncio
   from cz_mtg_compare.adapters.untap import UntapAdapter
   from cz_mtg_compare.http_client import close_client
   from cz_mtg_compare.models import SearchQuery

   async def main():
       try:
           offers = await UntapAdapter().search(SearchQuery(name="Lightning Bolt", in_stock_only=False))
           for o in offers[:5]:
               print(o.model_dump_json())
       finally:
           await close_client()

   asyncio.run(main())
   PY
   ```

   (The imports and the offline `parse()` path of this pattern were run against fixtures when writing this document; the live `search()` call was not.) `in_stock_only=False` shows whether parsing works even when everything is sold out; compare with the shop page in a browser.
2. Look at the raw response, not at the parsed result. Fetch with the same client and headers the adapter uses (`from cz_mtg_compare.http_client import get_client`, `host_slot`) and print `resp.status_code`, `resp.headers`, `resp.text[:2000]`. Cloudflare challenges (`403`, `cf-mitigated: challenge`, "Just a moment...") and rate limits (`429`) are not parser problems; see `magicmadhouse` and `threeforone`. `docs/adapter-plans/adapter-health-audit-2026-11-26.md` shows the classification used last time: BROKEN-PARSER, BLOCKED, OK (genuinely sold out), shop dropped the catalog.
3. Compare the live response with the fixture used by the adapter test (Per-shop sections list them). If the markup changed: save the new response as a dated fixture (`<shop>_<card>_<yyyy-mm-dd>.html|json`), adapt the parser (keep old layouts only when an old fixture still needs them, as `tolarie` does), add a test that reads the new fixture, and keep the old one only if the code path stays.
4. Silent failures: most adapters return `[]` for an unrecognised page (the audit lists the paths), so "success with 0 offers" can hide a layout change. Check `list_shops` / the per-shop status in a compare response, and run the adapter live for a common card with `in_stock_only=False`. If you add a layout check, raise (as `manaleak` does) so the shop shows as an error.
5. Live smoke tests: `pytest -m live tests/test_live_smoke.py` hits the real sites. It covers only the six Czech adapters (parametrised over `TolarieAdapter`, `NajadaAdapter`, `BlackLotusAdapter`, `CernyRytirAdapter`, `RishadaAdapter`, `UntapAdapter`, search "Lightning Bolt", asserts the shop id and positive prices) and `Aggregator()` with the default adapters (expects offers from at least two shops, sorted by price). No live test exists for the foreign shops.
6. Per-host pacing and 429s: `CZ_MTG_HOST_MIN_INTERVAL=host=seconds` slows a host down while debugging; `http_client.pause_remaining(host)` tells how long a 429 pause still lasts.
7. Circuit breaker: after `CZ_MTG_SHOP_FAILURE_THRESHOLD` (3) consecutive fault searches the shop is skipped for `CZ_MTG_SHOP_COOLDOWN_S` (900 s) and reports `unavailable`; restart the process (or wait) when you test a fix through the full service.

### Test harness facts (`tests/conftest.py`)

- `load_fixture(name)` returns the text of `tests/fixtures/<name>`; adapter tests call `adapter.parse(...)` with it.
- Autouse fixtures: FX cache is redirected to a tmp dir and reset (`CZ_MTG_FX_CACHE`), host pacing is emptied (`HOST_MIN_INTERVAL_S = {}`), the shared httpx client is closed after every test, `service.ScryfallClient` is replaced by an offline stub (`_OfflineScryfall`, now with `prints` and `popular_containing`) that applies only to services built in a test without their own client; adapters get their own `ScryfallClient`, see `test_magicstore_adapter.py`, quota/billing environment is neutralised.
- HTTP-level tests use `respx` (`respx.mock(assert_all_called=False)`); no test contacts a real shop unless marked `live`. `asyncio_mode = "auto"` (pytest-asyncio).
- `tests/_factories.py` has `make_offer` and `StubAdapter` for tests above the adapter layer.

### Test and fixture map

| Shop | Test file(s) | Fixtures in `tests/fixtures/` |
|---|---|---|
| `cernyrytir` | `test_cernyrytir_adapter.py`, `test_soft_deadline.py` | `cernyrytir_api_lightning_bolt.json` |
| `najada` | `test_najada_adapter.py`, `test_account_features.py` | `najada_lightning_bolt.json` |
| `blacklotus` | `test_blacklotus_adapter.py`, `test_account_features_more_shops.py` | `blacklotus_*` (5 files) |
| `tolarie` | `test_tolarie_adapter.py`, `test_account_features.py` | `tolarie_lightning_bolt.html`, `tolarie_lightning_bolt_2026-11-26.html` |
| `rishada` | `test_rishada_adapter.py`, `test_account_features*.py` | `rishada_*` (5 files) |
| `untap` | `test_untap_adapter.py`, `test_soft_deadline.py`, `test_account_features_more_shops.py` | `untap_*` (4 files) |
| `axionnow` | `test_axionnow_adapter.py`, `test_adapter_robustness.py` | `axionnow_lightning_bolt_suggest.json`, `axionnow_lightning_bolt_product.js.json` |
| `mtgspot` | `test_mtgspot_adapter.py` | `mtgspot_lightning_bolt.json` |
| `magiccorporation` | `test_magiccorporation_adapter.py` | `magiccorporation_*` (2 files) |
| `jkentertainment` | `test_jkentertainment_adapter.py` | `jkentertainment_*` (4 files) |
| `bazaarofmagic`, `spellenwinkel` | `test_bazaargames_adapter.py` | `bazaarofmagic_*` (5 files), `spellenwinkel_*` (2 files) |
| `traderonline` | `test_traderonline_adapter.py` | `traderonline_*` (2 files) |
| `magicmadhouse` | `test_magicmadhouse_adapter.py` | `magicmadhouse_*` (3 files) |
| `magicstore` | `test_magicstore_adapter.py`, `test_review_adapters.py` | `tests/fixtures/magicstore/` (7 files) |
| `arcanainn` | `test_arcanainn_adapter.py` | `arcanainn_*` (3 files) |
| `playin` | `test_playin_adapter.py` | `playin_*` (2 files) |
| `threeforone` | `test_threeforone_adapter.py`, `test_soft_deadline.py` | `threeforone_*` (suggest and `product.js.json` files) |
| `faraos` | `test_faraos_adapter.py` | `faraos_*` (6 files) |
| `manaleak` | `test_manaleak_adapter.py`, `test_soft_deadline.py` | `manaleak_*` (7 files) |
| `cardmarket` | `test_cardmarket_adapter.py` | none (inline JSON) |
| review-fix tests | `test_review_adapters.py` (Black Lotus cap and deadline, Magic Store Scryfall timeout, Faraos partial pages, Cardmarket name filter before the cap, Cerny rytir non-JSON errors, Rishada login retry and `to_thread`, Bazaar and Magic Madhouse deadline), `test_review_core.py` (aggregator sanitising, cache key), `test_honest_user_agent.py` | |
| all | `test_adapter_robustness.py`, `test_adapters_http.py` (Czech six), `test_shop_optout.py`, `test_http_pacing.py`, `test_soft_deadline.py`, `test_account_features*.py`, `test_server_capability_gate.py`, `test_live_smoke.py` | |

## Gotchas

- **Silent empties.** Most parsers return `[]` for a page they do not recognise (only `manaleak` raises, and `cernyrytir` for a non-JSON body, `magicstore` for a variations payload that is not a list). A shop redesign shows up as "success, 0 offers" (this is how the Tolarie redesign went unnoticed). Fixture tests cannot catch it; a live run can.
- **Cache key and `include_non_playable`.** `Aggregator._cache_key` now ends with `|int(include_non_playable)` (fixed in the review round; before that an Art Series search could be served the filtered list cached by a normal search, because 13 adapter classes filter inside `search()`). If you add another query flag that changes what an adapter returns, add it to the key too.
- **Zero and negative prices.** `Offer.round_price` only checks finiteness, and some adapters still emit `price_czk = 0.0` (`rishada` sold-out rows; most foreign adapters skip only negative prices), but `aggregator._sanitize_offers` drops every offer with `price_czk <= 0` after each adapter call, so API results never contain them. Adapter unit tests that call `parse()` directly still see them.
- **Off-site links are dropped silently.** `_sanitize_offers` removes offers whose `url` is not https on the `base_url` host (or a subdomain); only a `WARNING` log line with the count tells you. If a shop starts to lose all its offers after a change, check the logs for `linking off-site` and the adapter's `base_url`.
- **`stock_exact` has an inverted-looking idiom.** `stock_exact = (stock_qty == 0)` (axionnow, threeforone, arcanainn, traderonline, bazaargames, manaleak listing rows) means "0 is exact, 1 is invented". `untap` uses `stock_exact = out_of_stock`. Do not "simplify" it to True.
- **Listing URLs that are search pages.** `tolarie`, `rishada`, `najada`, `mtgspot` set `Offer.url` to the search-results page, not a product page (the listing has no stable per-item link). `cernyrytir` builds the SPA route itself. `faraos` and `playin` URLs come from bundle/route knowledge, see their sections.
- **Account side effects on search.** `RishadaAdapter.search` logs in whenever `CZ_MTG_RISHADA_USER`/`_PASS` are set; a wrong password costs one failed login every 600 s (`LOGIN_RETRY_AFTER_S`) and otherwise searches anonymously. The shared httpx client keeps login cookies, so searches to the shops you are logged in to carry the session.
- **User-Agent facts** are in "Shared helpers": one honest agent for everything, no per-adapter strings; `tests/test_honest_user_agent.py` fails on `Mozilla/` in any adapter module.
- **Two `filter_playable` passes.** Adapters and the aggregator both filter; the aggregator's pass is the only one that matters for shops that do not filter themselves (`najada`, the Czech HTML shops, `cardmarket`).
- **`is_same_site` is an exact-host or subdomain test.** A leading `www.` is dropped on both sides, so `base_url` `https://www.example.com` allows `example.com` and every `*.example.com`, but not a sibling domain. A shop that links to another domain (for example a separate checkout or product domain) loses those offers; use a `base_url` host that is the common parent, or accept the drop.
- **`parse()` is not uniform.** For JSON shops it takes the JSON body, for `axionnow`/`threeforone` a product `.js` payload (not the suggest payload), for `playin` a card page, for `manaleak` a search page (`parse_product` is the separate detail parser), for `magicstore` it needs a Scryfall client.
- **Bundle-derived constants rot.** `cernyrytir` request body, `faraos` request body, `playin` `DEFAULT_ACTION_ID` and the `mtgspot` `API_KEY` were copied from the shops' front-end bundles. When one of these shops starts returning 4xx/5xx or empty lists, re-read the current bundle first.
- **Stale statements in older documents.** `docs/adapter-plans/*.md` are historical recon logs written against live recon at the time and are not kept in sync (`docs/adapter-plans/README.md` says so); where they disagree with this document or the code, the code wins. The plans whose known errors were corrected: `ro-arcana-inn.md` (registered, RON in `fx`), `at-three-for-one.md` (`MP` maps to PL), `README.md` (no `CZ_MTG_ENABLE_PLAYIN` variable), `it-magicstore.md`. Plans still showing the old agent `cz-mtg-compare-mcp/0.1` or a Chrome string: left as history. Other examples: `nl-bazaar-spellenwinkel.md` and `uk-magic-madhouse.md` describe the Cloudflare User-Agent gate that the project no longer works around.

## Changing this safely

| Change | Touch | Tests |
|---|---|---|
| Shop changed its markup/JSON | the adapter module only; capture a dated fixture | `tests/test_<shop>_adapter.py` (add a test for the new fixture), `tests/test_adapter_robustness.py`, `tests/test_adapters_http.py` where the shop is listed |
| Shop blocks the client | do not add bypasses; remove it from `candidates` in `adapters/__init__.py` with a dated comment (as done for `magicmadhouse`), keep the class | `tests/test_shop_optout.py::test_dead_shops_not_in_default_set` pattern, `tests/test_aggregator.py` / `UNCONDITIONAL_SHOPS` lists |
| Re-enable a disabled shop | add the instance back to `candidates`; update README (shop table, disabled note) | remove it from the "dead shops" test, add it to `UNCONDITIONAL_SHOPS` |
| Add a shop | see "How to add a new shop" | listed there |
| Change a mapping (condition, language, foil) | the adapter; shared maps in `normalize.py` affect every shop | `tests/test_normalize.py`, all adapter tests |
| Change the soft deadline or timeouts | `adapters/base.py` (`SOFT_DEADLINE_S`) or `aggregator.py` (`PER_SHOP_TIMEOUT_S`); keep the soft deadline well below the per-shop timeout | `tests/test_soft_deadline.py`, `tests/test_aggregator_cache_and_timeout.py` |
| Change pacing or 429 behaviour | `http_client.py` | `tests/test_http_pacing.py`; update the README env-var table (`CZ_MTG_HOST_MIN_INTERVAL`) |
| Change FX | `fx.py` | `tests/test_fx.py`, adapters' `test_invalid_*_env_falls_back` |
| Change catalog metadata | `web/catalog.py` | `tests/test_search_diagnostics.py`, `tests/test_web_autocomplete.py`; the web client reads label/country/currency/`home_url`/`enabled` |
| Enable or disable cart/login for a shop | flag in the adapter class plus the implementation | `tests/test_account_features*.py`, `tests/test_server_capability_gate.py`; README capability matrix |
