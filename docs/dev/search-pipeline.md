# Card search pipeline

This document follows one card search from the typed name to the response: input validation, Scryfall name resolution, the game-card filter, fan-out to the shop adapters, normalization of offers, name matching, filters, edition matching, FX conversion, merging, sorting, the response shape, per-shop diagnostics, shop opt-out and Cardmarket gating. The surrounding architecture (circuit breaker, caches, concurrency) is in [`architecture.md`](architecture.md); the HTTP contract the web client relies on is [`../web-search-contract.md`](../web-search-contract.md).

Source files: `src/cz_mtg_compare/service.py`, `aggregator.py`, `scryfall.py`, `normalize.py`, `name_match.py`, `filters.py`, `editions.py`, `fx.py`, `models.py`, `credentials.py`, `adapters/__init__.py`, `adapters/base.py`, `web/app.py` (search routes only).

Verified against commit a039938 and later changes on this branch, on 2026-12-23.

## Overview

```
typed name --> [validate] --> resolve_card (Scryfall exact, then fuzzy)
                                 |  card or None (None = unresolved, fail open)
                                 v
                    query_name + extra_names  --> Aggregator.search_with_status
                                                    per adapter, per name: cache -> adapter.search
                                                    -> filter_playable -> merge -> sort by price
                                 v
          name filter (targets from Scryfall, or typed-name rule)
                                 v
          edition filter (edition_matches, optional)
                                 v
          SearchResult(requested_name=typed name)
```

Entry points into this pipeline: `CardCompareService.compare_card` (returns `SearchResult` with diagnostics; `GET /v1/cards/compare`), `CardCompareService.search_card` (returns only the offers; MCP tool `search_card` and `GET /v1/cards/search`). The second calls the first. The decklist optimizer does NOT use `compare_card`; it calls `Aggregator.search_with_status` itself (see the optimizer doc), but it shares `shop_listed_name`, `offer_matches` and the Scryfall bulk resolution described at the end.

## 1. Input validation

Layers, outermost first:

| Layer | Rule | Symbol |
|---|---|---|
| Route `GET /v1/cards/compare` | `name` 1 to `MAX_NAME_LENGTH` (120) characters, `edition` at most 120; violation is a 422 | `web/app.py` `compare_card`; `models.py` `MAX_NAME_LENGTH` (the one source for every route and the decklist parser) |
| Route `GET /v1/cards/search` | `name` 1 to `MAX_NAME_LENGTH` (120) characters (422 above); `edition` at most 120 (the service never puts it into `SearchQuery`, see below) | `web/app.py` `search_card` |
| Routes `GET /v1/cards/lookup`, `/v1/cards/prints`, `/v1/cards/autocomplete` (`q`) | same 1 to 120 characters, 422 above | `web/app.py` |
| All `name` parameters above | cleaned by `clean_name` like `SearchQuery` below, before any lookup; a control character is a 422 | `web/app.py` `CardName` |
| `SearchQuery` | `name` cleaned by `clean_name` (whitespace runs, tabs, newlines and no-break spaces become one space; control characters, Unicode category Cc, are refused), 1 to 120 characters, empty rejected; `edition` stripped, at most 120, blank becomes `None` | `models.py` `SearchQuery`, `clean_name`, `trim_name`, `trim_edition` |
| `ShopId` | `shops` / `exclude_shops` must be members of the `ShopId` literal (422 on the HTTP routes) | `models.py` |

Notes:

- `SearchQuery` is built inside `compare_card` AFTER name resolution, from `query_name`. On the HTTP routes the length is already limited to 120 (422), measured on the raw query string before any trimming; `SearchQuery` strips first and then checks, so a padded name that the route refuses would pass it. Where the route check does not apply (MCP tools, direct service calls) an overlong name fails with a pydantic `ValidationError` (a `ValueError`). The same applies to a canonical `query_name` taken from Scryfall (always short in practice).
- `SearchQuery.edition` is always `None` when the service builds the query: the edition is never sent to shops (section 7).
- `include_non_playable` and `in_stock_only` are plain booleans on `SearchQuery`.
- A blank or whitespace-only `edition` means "no edition": `compare_card` and `search_card` strip it first (`(edition or "").strip() or None`).

## 2. Name resolution through Scryfall

### `CardCompareService.resolve_card(name, *, cached_only=False)`

1. With `cached_only=True`, or while Scryfall is backing off, only `_cached_card(name)` is returned (no request): `scryfall.cached(name)` (the typed name's exact file, else the file of the canonical name an earlier fuzzy lookup found; stale files count), refused unless it is a game card and a plausible match of the typed name.
2. Inside one `asyncio.timeout(SCRYFALL_LOOKUP_TIMEOUT_S)` (5.0 s) it calls `scryfall.resolve(name, exact=True)`; only if that returns `None` (404, or a 400 for a name Scryfall cannot use, which is the query's fault and starts no backoff) it calls `scryfall.resolve(name, exact=False)` (fuzzy). Both share the one 5 s budget, queueing for the throttle included.
3. Any exception logs `scryfall lookup failed, using typed name unfiltered: <ExceptionName>` and returns `_cached_card(name)`. It also sets the `SCRYFALL_BACKOFF_S` (45.0 s) backoff, except when our own deadline expired or nothing was sent (`HostPaused`, including `ScryfallBusy` for a full queue): those fail open for this caller only. A failed request, or one over `scryfall.REQUEST_TIMEOUT` (4 s), starts the backoff.
4. A result is rejected (returns `None`) when `card.name` is empty or `is_game_card(card)` is false.
5. A fuzzy result is additionally rejected unless `is_plausible_suggestion(name, card.name)` or `is_plausible_suggestion(name, shop_listed_name(card))` holds. `is_plausible_suggestion(typed, found)`: after `name_match.normalize_name`, the typed text is contained in the found name, or `difflib.SequenceMatcher(...).ratio() >= CHECK_SUGGESTION_MIN_RATIO` (0.7). Reason (comment in `service.py`): Scryfall's fuzzy match can return an unrelated card (`sol rng` gives `Oathsworn Giant`).

Note that an exact hit that is a token (non-game layout) ends the lookup with `None`; fuzzy is not tried after a non-`None` exact result.

### `ScryfallClient` (`scryfall.py`)

| Method | Scryfall endpoint | Cache | Notes |
|---|---|---|---|
| `resolve(name, exact=)` | `GET /cards/named` with `exact=` or `fuzzy=` | exact hit: disk file `exact-<typed name>`. A fuzzy lookup first reads `exact-<typed name>` (a typed name with an exact entry is its own canonical name), then the alias map. Fuzzy hit: the card is written to disk only as `exact-<canonical name>`, and the typed text is remembered in the in-memory alias map (`ALIAS_CACHE_MAX` 5000, `ALIAS_CACHE_TTL_S` 3600 s) so a repeat is served from the canonical file; a legacy `fuzzy-...` file from older versions is still read first. 404 only in the memory miss cache | returns `CardInfo` or `None`; other HTTP errors raise (`raise_for_status`) |
| `exact_many(names)` | `POST /cards/collection`, batches of `COLLECTION_BATCH_SIZE` (75) | reads the exact disk cache first; writes hits under the exact key of the requested name; misses are not cached | raises `httpx.HTTPError`; the exception carries `.partial` (cache hits and finished batches) |
| `exact_cached(names)` | none | disk only, **ignores the file age** | used while Scryfall is backing off (`resolve_card` skipped, `/v1/cards/lookup`, `/v1/cards/images`, the decklist check) and as the "disk hits first" step of `_resolved_names`; old data beats none when Scryfall is down |
| `printed_names(name)` | `GET /cards/search?q=!"<name>" lang:any&unique=prints`, follows `next_page` up to `PRINTED_NAMES_MAX_PAGES` (3) | disk `printed-names-...`, fresh for `PRINTED_NAMES_CACHE_TTL_S` (30 days, mtime; a stale file is a miss and is rewritten by the refetch), written only for a found result (`{"names": [...]}`). A 404 is remembered in memory only (`MISS_CACHE_TTL_S`, answered as an empty set); a failure is remembered in memory for `FAILURE_MEMORY_TTL_S` (300 s) and during that time the call answers an empty set without a request (the failing call itself still raises) | whole call bounded by `asyncio.wait_for(..., PRINTED_NAMES_TIMEOUT_S)` (8.0 s); multi-face cards add both `"A // B"` joined printed names and the front-face printed name |
| `prints(name)` | `GET /cards/search?q=!"<name>" game:paper&unique=prints&order=released&dir=desc`, up to `PRINTS_MAX_PAGES` (3) | disk `prints-...` fresh for `PRINTS_CACHE_TTL_S` (7 days, judged by file mtime); an empty result is not written to disk, only remembered in the memory miss cache | bounded by `PRINTS_TIMEOUT_S` (8.0 s); one `CardPrint` per set, keeping the lowest collector number (`_collector_key`); a name containing a backslash returns `[]` without a request; a name containing `"` is resolved exactly first and queried by `oracleid:<id> game:paper` |
| `autocomplete(query, limit=10)` | `GET /cards/autocomplete` | none | returns at most `limit` names |
| `popular_containing(text)` | `GET /cards/search?q=name:"<text>" game:paper&order=edhrec&unique=cards` | none | own timeout `POPULAR_TIMEOUT_S` (8.0); quotes and backslashes stripped from the text first |

`cached(name)` is the cache-only lookup used by `resolve_card` (own exact file, else the alias; the file age is ignored). `next_page` links are followed only when they point at `API_BASE`.

Throttling and concurrency: every call first `await self._throttle()`, which reserves the next start slot (request starts at least `MIN_REQUEST_INTERVAL_S` = 0.1 s apart per client) and raises `ScryfallBusy` without sending anything when the slot, or the end of a pause after a 429, is more than `QUEUE_WAIT_MAX_S` (3 s) away. `ScryfallBusy` is a subclass of `http_client.HostPaused` (an `httpx.HTTPError`), so callers that degrade on a failed lookup handle it; `HostPaused` never starts the backoff and `printed_names` does not remember it. Every request except `popular_containing` has `REQUEST_TIMEOUT` (4 s). The call then runs inside `host_slot("api.scryfall.com")` (3 concurrent). Scryfall asks consumers to stay at or below 10 requests per second (comment at `MIN_REQUEST_INTERVAL_S`).

Disk cache details: directory from `CZ_MTG_SCRYFALL_CACHE` or `~/.cache/cz-mtg-compare/scryfall` (`_default_cache_dir`, read when a client is constructed), created in `ScryfallClient.__init__`; if that raises `OSError` the client logs a warning and runs without a disk cache (`_disk` false; reads are misses, writes are skipped). File name `{mode}-{safe}-{hash}.json` where `safe` is the lowercased stripped name with non-alphanumerics replaced by `-` (first 60 characters) and `hash` the first 16 hex digits of `sha1(name.lower().strip())` (`_key`). Max age by mtime (`_read_cache(path, max_age)`): `exact-*` `EXACT_CACHE_TTL_S` and `printed-names-*` `PRINTED_NAMES_CACHE_TTL_S` 30 days (card data and printed foreign names change when a printing is added), `prints-*` `PRINTS_CACHE_TTL_S` 7 days. A stale file is a miss: the reader fetches again and the write refreshes the mtime. Decision per reader: `resolve` (exact, the exact-before-fuzzy read, the alias read and the legacy `fuzzy-*` read), `exact_many` and `printed_names` read FRESH files only; if the refetch fails the call raises as before (and `resolve_card` starts the 45 s backoff). `exact_cached` deliberately returns stale files, so while Scryfall is down the site still answers from old data. `printed_names` has no stale fallback: on failure the service already falls back to English names only. `prune_cache(cache_dir=None)` (called from the daily `run_maintenance` through `asyncio.to_thread`, never raises, logs and continues) deletes regular files (no symlinks, no subdirectories) in the cache directory whose name matches `(exact|printed-names|prints|fuzzy)-*-<16 hex>.json` and whose mtime is older than their max age (`exact-*` are kept much longer: `EXACT_PRUNE_AFTER_S` = 365 days, so that `exact_cached` can still serve a stale card while Scryfall is down); `fuzzy-*` (legacy; their `__not_found__` marker files are named `exact-*`/`fuzzy-*` too) use `LEGACY_CACHE_TTL_S` (30 days). Other files are never touched. A corrupted, unreadable or non-object JSON file is a miss. A legacy `{"__not_found__": true}` file is still read as "not found" (older versions wrote them; new code never does). The memory miss cache `_misses` holds `(mode, lowercased name)` for `MISS_CACHE_TTL_S` (3600 s), at most `MISS_CACHE_MAX` (5000) entries; the reason (comment) is that a disk file per distinct name would let anonymous clients grow the cache directory without bound.

`CardInfo` (`scryfall.py`): `name`, `oracle_id`, `set_code` (upper case), `set_name`, `collector_number`, `rarity`, `mana_cost`, `type_line`, `oracle_text`, `image_url` (first of `normal`, `large`, `small`; the front face for double-faced cards), `scryfall_uri`, `layout`, `printed_names` (`{lang: printed_name}` of this one payload; filled only when the payload carries `printed_name`).

### Failure fallbacks

| Failure | Result |
|---|---|
| Scryfall request error or request timeout in `resolve_card` | the cached card if one fits, else `card = None`; 45 s backoff for `resolve_card`, `suggest_game_card`, `_edition_codes`, `_printed_names`, `_exact_game_card`; an unresolved search proceeds with the typed name and the unresolved name filter |
| Own 5 s deadline or `HostPaused` / `ScryfallBusy` in `resolve_card` or `_exact_game_card` | same answer for this caller, no backoff |
| Name not found / unrelated fuzzy hit / token | `card = None`, no backoff; same unresolved path |
| `printed_names` failure in `_name_targets` | warning `scryfall printed-names lookup failed, using English names only`; targets are the English names only (`_card_names`). `_printed_names` returns an empty set without a request while the service backoff is active (a failure here does not start it; the client's own 5-minute failure memory covers repeats) |
| `prints` failure or timeout (`EDITION_CODES_TIMEOUT_S` = 3.0 s) in `_edition_codes` | warning; both code sets empty, edition matched by words only |
| Non-HTTP errors in the Scryfall client | not special-cased; a bug raising a non-`Exception` would propagate |

## 3. The game-card filter

`service.py` `is_game_card(card)` is true when `card` is not `None` and `card.layout` is not in `NON_GAME_LAYOUTS`: `token`, `double_faced_token`, `emblem`, `art_series`, `planar`, `scheme`, `vanguard`, `front_card`. A card with `layout is None` counts as a game card. These objects are not sold as singles, so using them to resolve a name would drop the real card's offers (for example the legend `Ragavan` versus the `Ragavan` token). Callers: `resolve_card`, `suggest_game_card`, `_exact_game_card`, `_resolved_names`, and `web/app.py` `check_decklist`.

`shop_listed_name(card)`: the name shops list the card under. For layouts in `FRONT_FACE_LAYOUTS` (`transform`, `modal_dfc`, `double_faced_token`, `reversible_card`, `flip`, `adventure`) whose name contains `FACE_SEPARATOR` (`" // "`) it is the front face; otherwise the full `card.name`. Split and aftermath cards are listed under the full `A // B` name (comment at `FRONT_FACE_LAYOUTS`).

The filter that removes non-game PRODUCTS from shop results (Art Series, oversized and so on) is different and is in section 8.

## 4. `compare_card` step by step

```
compare_card(name, edition, in_stock_only, shops, exclude_shops, include_non_playable, card=_UNSET)
```

1. `card is _UNSET` means "resolve here"; the web routes pass `card=` when the quota already resolved the name, so Scryfall is asked once (`tests/test_compare_name_resolution.py` `test_compare_uses_given_card_without_resolving_again`, `test_quota_path_resolves_once`). `card=None` means "resolved: nothing usable".
2. `query_name`: starts as the typed `name`. If `card` is set and the accent-folded typed name equals neither the folded `card.name` nor the folded `shop_listed_name(card)`, then `query_name = shop_listed_name(card)` (typo fix, ligature, wrong-face typing). `_fold_accents` is NFKD plus casefold with whitespace collapsed and does NOT fold ligatures (that is why `Aether Vial` typed for `Æther Vial` is replaced by the canonical name).
3. `extra_names`: `[shop_listed_name(card)]` only when `card` is set, `query_name == name` (typed name accepted as is), the typed name contains `" // "` and the layout is in `FRONT_FACE_LAYOUTS`. Reason: autocomplete suggests full `Front // Back` names, but most shops list those cards under the front face only (`docs/web-search-contract.md`, "Multi-face card names"). Split and aftermath cards, unknown cards and plain names get no extra query.
4. `SearchQuery(name=query_name, edition=None, in_stock_only=..., include_non_playable=...)` is created (validation of section 1).
5. Two background tasks are started with `asyncio.ensure_future` so they run while the shops answer: `_name_targets(card)` and, only when `edition` is truthy, `_edition_codes(card, edition)`.
6. `await aggregator.search_with_status(query, shops=, exclude_shops=, extra_names=, count_faults=_is_confirmed_name(query.name, card))` (section 5; only a confirmed card name can count toward a shop's breaker), then `await targets_task` and `await codes_task`. Both tasks are cancelled in a `finally` if the search raises. A cold printed-names lookup can therefore add up to `PRINTED_NAMES_TIMEOUT_S` (8 s) after the shops answered; warm lookups come from disk.
7. Name filter (section 6): `card is None` uses the typed-name rule; otherwise, when `targets is not None`, `offer_matches` against the targets.
8. Edition filter (section 7), only when `edition` is non-blank (it was stripped at the top of `compare_card`).
9. `result.model_copy(update={"requested_name": name})`: `requested_name` is the name as typed, `query.name` the name sent to shops.

`_filter_offers(result, keep)` (used by both filters): drops the offers `keep` rejects, recomputes `offer_count` for every shop whose status is not `error` from the remaining offers (a shop emptied by the filter stays `success` with `offer_count` 0), leaves error rows untouched, and degrades only an overall `success` to `no_results`. `partial` stays `partial` even when no offer is left, and `failed` stays `failed`.

## 5. Fan-out: `Aggregator.search_with_status`

Selection: adapters are filtered by `shops` (allow-list; `None` means all) and then `exclude_shops` (deny-list, applied after). An empty allow-list (`shops=[]`) selects no adapter, an empty `exclude_shops` is a no-op. If no adapter remains the result is `status="no_shops"` with empty `offers` and `shops`. Keyword-only `cache_only` (shop ids, default empty): such a shop is served from the cache when every sub-query is cached and otherwise gets an `error` row with code `timeout` (`Shop skipped after repeated timeouts`) without a request and without touching the breaker; the decklist optimizer passes the shops of its slow-shop cutoff (`decklist-and-optimizer.md` section 4). The list API `Aggregator.search` and `CardCompareService.search_card` treat `[]` as "all shops" instead (historical contract).

Extra names: `queries = [query]` plus a copy of `query` with each distinct (case-insensitive, stripped) extra name.

Per adapter, in parallel (`asyncio.gather`), `_search_shop(adapter, queries)`:

1. Breaker admission, unless every sub-query is already cached (architecture doc, "Circuit breaker"). A skipped shop returns an `error` row with `code="unavailable"`.
2. Per sub-query `_search_one_with_status`, run in parallel: `_run_one` -> `TTLCache.get_or_compute(_cache_key, fetch, ttl_of)` where `fetch` runs `asyncio.wait_for(adapter.search(query), PER_SHOP_TIMEOUT_S)` with a fresh `PartialMarker` bound to the `partial_marker` context variable. The cached value is the adapter's RAW offer list; a partial result (soft deadline hit) is cached for `PARTIAL_CACHE_TTL_S` (60 s), others for `CACHE_TTL_S` (600 s).
3. On success, after every adapter call (cached or not), `_sanitize_offers` drops offers with `price_czk <= 0` (debug log) and offers whose `url` is not `https` on the adapter's `base_url` host or a subdomain (`http_client.is_same_site`: https only, host equal to the allowed host or a subdomain of it, a leading `www.` ignored on both sides, no "last two labels" shortcut; a warning with the count is logged). The list is then reduced by `filters.filter_playable` unless `query.include_non_playable`. `ShopSearchResult.offer_count` is the count AFTER the playable filter; `ShopStatus.last_offer_count` (the `/v1/shops` view) is the count after sanitizing but before it.
4. `_merge_responses` folds the sub-queries of one shop: with a single query it is returned as is; if none succeeded, or some failed and the successful ones found no offers, the first failed sub-query's error row is used (with the max `duration_ms`), so the shop is reported as `error` with that code instead of looking like "no hits"; otherwise the successful sub-queries' offers are merged and de-duplicated by the key `(shop, url, shop_ref, edition, set_code, condition, language, foil, price_czk)` (a later offer with the same key is dropped; `stock_qty`, `card_name` and `fetched_at` are not part of the key), `duration_ms` is the slowest sub-query, and a failed sub-query is ignored when the others found offers.
5. The breaker records one outcome for the whole shop search: when the merged result is `error` the outcome is a fault if any fetched sub-query was a fault, else neutral, never success. With `count_faults=False` (the name is not a confirmed card name) a fault is recorded as neutral (details in the architecture doc).

After the gather, offers from shops whose row is not `error` are concatenated and sorted by `(price_czk, shop)` (a stable sort, so ties keep adapter order). `Aggregator._last_status` is updated per shop from this call's own result (never by reading the shared snapshot after the concurrent requests finished: the `search_with_status` docstring states this on purpose).

Overall status (`search_with_status`): among shops actually queried (those without an `unavailable` row): all failed (or none queried) gives `failed`; some failed gives `partial`; none failed with offers gives `success`; otherwise `no_results`. `SearchResult.duration_ms` is wall time of the aggregator call only (it does not include Scryfall resolution or the post-filters).

Where in-stock filtering happens: each adapter applies `query.in_stock_only` itself (for example `if query.in_stock_only and offer.stock_qty <= 0` in most adapters; `cernyrytir` also sends `inStockOnly` to the API; `threeforone` checks `available`). There is no central in-stock filter, and `in_stock_only` is part of the cache key (so is `include_non_playable`, see section 8).

Where the edition goes: the service passes `edition=None`. Several adapters still contain their own `query.edition` filter (for example `arcanainn`, `axionnow`, `blacklotus`, `cardmarket`) which is therefore inactive on the service path but active when `Aggregator`/an adapter is called directly with an edition (the cache key includes the edition for that case).

## 6. Normalization and name matching

### Offer model (`models.py` `Offer`)

| Field | Meaning and unit |
|---|---|
| `shop` | `ShopId` of the adapter |
| `card_name` | the name as the shop shows it, after the adapter's own cleanup (for example `strip_card_suffixes`); NOT canonicalized, which is why name matching exists |
| `edition` | shop's edition text, normalized by the `Offer` validator `normalize_edition` |
| `set_code` | shop's set code if it gives one (may be a shop-specific code Scryfall does not know) |
| `condition` | `Condition` enum: `NM`, `EX`, `GD`, `LP`, `PL`, `HP`, `UNKNOWN` (value `"?"`); default `UNKNOWN` |
| `language` | normalized by the validator `normalize_language`; `None` when the shop gives none |
| `foil` | bool |
| `price_czk` | price in CZK (float, rounded to 2 decimals by the validator; must be finite) |
| `price_native`, `currency` | the shop's own amount and ISO currency (`currency` defaults to `"CZK"`; `price_native` is `None` unless the adapter sets it, which the foreign-currency adapters do) |
| `stock_qty` | pieces in stock; `> 0` means in stock; `0` default |
| `stock_exact` | `False` when the shop states no quantity and the adapter invented one (for example 1 for "in stock") |
| `url` | deep link |
| `shop_ref` | opaque per-shop id used by cart features; `None` for most adapters |
| `fetched_at` | UTC time the `Offer` object was created; offers served from the cache keep their original time |

### Parsers shared by adapters (`normalize.py`)

| Function | Behaviour (verified by running it) |
|---|---|
| `parse_price_czk(text)` | finds `<number> Kč` / `CZK` (also `270,- Kč`); a comma or dot followed by exactly 1 or 2 digits at the end is the decimal separator, everything else (spaces, NBSP, thin space, dot, comma) is a thousands separator: `1 449 Kč` gives 1449.0, `12,50 Kč` 12.5, `1.449 Kč` 1449.0; without a currency word the first number in the text is used; `None` when there is no number |
| `parse_stock_qty(text)` | the integer before `ks`, else 0 |
| `is_stock_lower_bound(text)` | true for `>`, `+` or `více než` in the text (for `Skladem (>4 ks)`) |
| `normalize_condition(text)` | lookup in `_CONDITION_MAP` (for example `near mint`, `nm`, `mint`, `m`, `mt`, `nn` to NM; `excellent`, `ex`, `ex+` to EX; `good`, `gd` to GD; `lightly played`, `lp`, `slightly played`, `sp` to LP; `played`, `pl`, `moderately played`, `mp` to PL; `heavily played`, `hp`, `poor`, `po` to HP); anything else, or empty, is `UNKNOWN` |
| `strip_card_suffixes(name)` | removes stacked trailing `(foil)` and condition suffixes, returns `(clean_name, foil, condition)`; an unrecognized suffix (`(Showcase)`) stops the stripping and stays on the name |
| `normalize_language(value)` | words and shop codes to an upper-case code (`english`/`anglicky` to `EN`, `czech`/`cz`/`česky` to `CS`, `jp` to `JA`, `ge` to `DE`, `sp` to `ES`, `kr` to `KO`, `cn` to `ZH`, `chinese simplified` to `ZHS`, `chinese traditional` to `ZHT`, and so on, see `_LANGUAGE_MAP`); a 2 or 3 letter unknown code is upper-cased; other unknown text is kept stripped; `None`/blank gives `None` |
| `normalize_edition(value)` | maps `´ ’ ‘ \`` to `'`, collapses whitespace, removes whitespace before `:`, and writes a trailing ` Extras` (not already preceded by `:`) as `: Extras` |

### Name matching (`name_match.py`, pure functions)

`normalize_name`: casefold, `æ`/`œ` to `ae`/`oe`, NFKD with combining marks removed, quote variants to `'`, dash variants to `-`, `/` or `//` (with surrounding spaces) to `" // "`, whitespace collapsed.

`strip_decorations`: removes `(...)` and `[...]` groups anywhere (repeatedly, so nested leftovers go) and a trailing `" - ..."` or `" | ..."` tail. This is why `Tundra (GD)` and `Tundra - Promo Pack` match `Tundra`, while `Zootopia - Tundratown` and `Tundra Wolves` do not.

`offer_matches(offer_name, targets)`: true when the normalized offer name, raw or after `strip_decorations`, equals one of the normalized targets. Exact equality, not substring: shops search by substring or fuzzy match, so adapters return other cards whose name merely contains the query; this filter removes them.

Resolved card: targets are `sorted(card names)` where `_card_names` is `{card.name} | card.printed_names.values() | {front face for FRONT_FACE_LAYOUTS}`, plus (from `_name_targets`) `scryfall.printed_names(card.name)`, the printed names in every language Scryfall knows. A foreign printed name therefore passes (`test_foreign_printed_name_is_kept`), a split card needs its full name (`test_split_card_requires_full_name`).

Unresolved card (Scryfall found nothing usable, or failed): `unresolved_offer_matches(offer_name, typed, allow_token_names=True)`, which is `unresolved_match_kind(...) is not None`. `unresolved_match_kind` returns:

- `"exact"`: the offer name or its front face equals the typed name after normalization, decorations removed, and punctuation squashed (`_squash`); for a typed `A // B` the listing `A` also counts. A back face never counts.
- `"shorthand"`: the offer name starts with the typed name followed by a comma (`Ragavan` for `Ragavan, Nimble Pilferer`).
- `None`: otherwise, and always for token products: the word `token` (or `spielstein`, `jeton`, `gettone`, `ficha`, `zeton`) in the offer name, or a back face from `_TOKEN_BACK_FACES` (`treasure`, `schatz`, `clue`, `food`, `blood`, `map`, `powerstone`, `incubator`, `walker`) behind the typed front face. With `allow_token_names=True` (single-card search) the token word is accepted when the typed name itself contains it (`Goblin Token`).

In a single-card search both kinds are kept (so `Ragavan` with no Scryfall game card still lists `Ragavan, Nimble Pilferer`). The optimizer is stricter (`optimizer.py` `_filter_unresolved`: exact wins; shorthand only if all shorthand offers are the same card).

## 7. Edition filtering (`editions.py`, `service.py` `_edition_codes`)

The edition is not sent to shops because their wording differs ("Revised", "Revised Edition", "Revised - 3th Edition", "Strixhaven: Mystical Archive") while the web picker sends Scryfall's set name. Searching without it also shares one cache entry with plain searches. After the shop search, `edition_matches(o.edition, o.set_code, edition, codes, other_codes)` filters.

`_edition_codes(card, edition)` returns `(wanted, all)`: empty sets when `card` is `None`, has no name, Scryfall is backing off, or `prints` failed or exceeded `EDITION_CODES_TIMEOUT_S` (3.0 s). Otherwise from `scryfall.prints(card.name)`: `wanted` = set codes of printings whose code equals `edition` (casefold) or whose `edition_tokens(set_name)` equals the non-empty `edition_tokens(edition)`; `all` = codes of all printings.

`edition_tokens(text)`: casefold, accents removed, `&` as `and`, punctuation and apostrophes as separators, ordinal words to numbers (`first` to `1st` ... `tenth` to `10th`, `3th` to `3rd`, `revised` to `3rd`), and the filler words `edition`, `the`, `magic`, `mtg` dropped.

`edition_matches(offer_edition, offer_set_code, wanted, wanted_codes, other_codes)`:

1. If the offer has a set code and it equals `wanted` or a wanted code (case-insensitive), or starts with a wanted code of 3 or more characters (`2X2E` matches `2X2`): match.
2. Else if the offer's set code is the code of a DIFFERENT printing of the same card (`other_codes` minus `wanted_codes`): no match (`Commander Legends` is not `CLB`).
3. Else the wanted tokens must appear as a contiguous run in the offer's edition tokens. A shop code Scryfall does not know (Cerny rytir lists Archenemy: Nicol Bolas as `ANB`, Scryfall `E01`) cannot veto a correct name match, because step 2 only vetoes codes of other printings.

Tests: `tests/test_editions.py`, `tests/test_service_edition_filter.py`.

## 8. Filters (`filters.py`)

- `is_non_playable(offer)` / `filter_playable(offers)`: display-only products. A case-insensitive match of `art series`, `art card`, `oversized`, `helper card`, `tip card`, `checklist card` or `spindown` as whole words (regexes in `_NON_PLAYABLE_PATTERNS`) in `card_name` or `edition`. Applied in the aggregator after the cache read, and ALSO inside `search()` of 13 adapters (`arcanainn`, `axionnow`, `bazaargames`, `faraos`, `jkentertainment`, `magiccorporation`, `magicmadhouse`, `magicstore`, `manaleak`, `mtgspot`, `playin`, `threeforone`, `traderonline`). Because those adapters return an already filtered list, `include_non_playable` is part of the cache key (`Aggregator._cache_key`); without it a result cached for `False` would be served to a `True` request. Default off (`SearchQuery.include_non_playable = False`, so non-playable products are hidden).
- `is_tournament_illegal(offer)`: World Championship Decks, (International) Collectors' Edition, 30th Anniversary Edition, Pro Tour Collector Set, by edition text, by the set codes in `_ILLEGAL_SET_CODES` (`CED`, `CEI`, `30A`, `PTC`, `WC97` to `WC04`, `WCD`), or a card name containing `(world championship deck)`. Only the optimizer uses it; single-card search still lists these. The whole-string anchor on the Collectors' Edition pattern keeps `Commander: ...: Collector's Edition` (TRC, MSC) legal.
- There is no condition filter in single-card search; the minimum-condition filter (`min_condition`, `_CONDITION_RANK`) belongs to the optimizer.

## 9. FX conversion (`fx.py`)

Adapters convert foreign prices to CZK themselves; the result is `Offer.price_czk`, with the original in `price_native`/`currency`. Foreign currencies in play: EUR, GBP, PLN, RON, DKK (`STATIC_DEFAULTS`, `ENV_VARS`).

`rate_to_czk(currency, override=None)` (async, never raises) resolves in this order: explicit `override` argument, then the env variable (`CZ_MTG_EUR_TO_CZK`, `CZ_MTG_GBP_TO_CZK`, `CZ_MTG_PLN_TO_CZK`, `CZ_MTG_RON_TO_CZK`, `CZ_MTG_DKK_TO_CZK`; invalid or non-positive values fall through), then the cached live CNB rate, then `STATIC_DEFAULTS` (`EUR` 24.5, `GBP` 28.5, `PLN` 5.8, `RON` 4.6, `DKK` 3.3); an unknown currency falls back to `1.0`.

`rate_to_czk_nolive(...)` is the same without network: override, env, the in-memory rates if any, the disk cache file (any age), static default. Adapters call it in `__init__` to precompute a rate for fixture/parser paths and constructor overrides. In `search`, the adapters checked (`magiccorporation`, `arcanainn`, `magicstore`) use the precomputed value only if a constructor override was given, else `await fx.rate_to_czk(...)`. `cardmarket` additionally honours `MKM_EUR_TO_CZK` first (`fx.rate_from_env`).

Live source: `_fetch_cnb` downloads the CNB daily sheet (`CNB_URL`) through the shared client within `REQUEST_TIMEOUT_SECONDS` (5.0), and `parse_cnb` computes `rate / amount` per currency code (the sheet has an amount column). The sheet is accepted only if it contains every currency in `STATIC_DEFAULTS`. `_cached_live_rates`: memory if fresh (`CACHE_TTL_SECONDS` = 24 h), else under a per-event-loop `asyncio.Lock` re-check, then the disk file (`rates.json` in `CZ_MTG_FX_CACHE` or `~/.cache/cz-mtg-compare/fx`) if younger than 24 h, else fetch and write; if the fetch fails the stale disk rates (possibly none) are remembered in memory for `FAILURE_RETRY_SECONDS` = 1 h only (stored as if they were `CACHE_TTL_SECONDS` - `FAILURE_RETRY_SECONDS` old), so CNB is retried after an hour. Tests: `tests/test_fx.py`.

## 10. Merging, sorting, response

- Merging: only the sub-query merge of section 5 (one shop, several names). Offers of different shops are never merged or de-duplicated against each other; the same product listed twice by a shop appears twice unless the key above matches.
- Sorting: `Aggregator.search_with_status` sorts by `(price_czk, shop)`. Filters keep that order.
- Response (`SearchResult`, `models.py`; the web adds `quota`):

```json
{
  "query": {"name": "lightning bolt", "edition": null, "in_stock_only": true, "include_non_playable": false},
  "requested_name": "lightning bolt",
  "status": "partial",
  "offers": [ { "shop": "tolarie", "card_name": "Lightning Bolt", "price_czk": 35.0, "currency": "CZK", "...": "..." } ],
  "shops": [
    {"shop": "tolarie", "status": "success", "offer_count": 1, "duration_ms": 41, "error": null},
    {"shop": "najada", "status": "success", "offer_count": 12, "duration_ms": 18, "error": null},
    {"shop": "blacklotus", "status": "error", "offer_count": 0, "duration_ms": 20001,
     "error": {"code": "timeout", "message": "Shop request timed out"}}
  ],
  "duration_ms": 20004
}
```

(Shape from `docs/web-search-contract.md` and `models.py`; `requested_name` is added by `compare_card`. A name that differs from the card's canonical name only by case keeps the typed text in `query.name`: `compare_card` replaces it by the shop-listed name only when the accent-folded, casefolded forms differ.) `GET /v1/cards/compare` returns `CompareResponse` (`web/schemas.py`), which is `SearchResult` plus `quota` (`null` when quota is disabled). `GET /v1/cards/search` and the MCP `search_card` return only the offers list, so they cannot show shop failures.

## 11. Diagnostics

Per-shop status and timings are built from each task's own result, never from shared mutable state (`tests/test_search_diagnostics.py` `test_compare_status_is_scoped_to_each_concurrent_query` runs two concurrent compares, one failing and one succeeding, and asserts they do not see each other's status).

- `ShopSearchResult.duration_ms`: `elapsed_ms` from the start of `_search_one_with_status` (cache lookup included), so a cache hit is a few milliseconds; for several sub-queries the maximum; `0` for a shop skipped by the breaker.
- `SearchResult.duration_ms`: the aggregator call only.
- `ShopSearchResult.error`: only the three safe `SearchError` codes (architecture doc). The tests assert that secrets and URLs inside exception texts never reach `model_dump()`.
- `/v1/shops` and MCP `list_shops` return `Aggregator.status()`: the last known `ShopStatus` per shop (`ok`; `last_error` is the exception class name, `Timeout: Shop request timed out` or `Unavailable: Shop temporarily unavailable`; `last_offer_count` is the count after sanitizing, before the playable filter). That is a shared snapshot; per-request truth is in `shops[]`.
- `/v1/shops/catalog` (`web/catalog.py` `shop_catalog`): one static entry per `ALL_SHOPS` id with `enabled` true when the shop's adapter is configured at startup, and `notice`: `"long_term_unavailable"` for the ids in `LONG_TERM_UNAVAILABLE` (currently `bazaarofmagic`) while they are not enabled, else `null`. The web shows such shops greyed out with a tooltip; other disabled shops stay hidden. It is not a health signal.

## 12. Shop opt-out and Cardmarket gating

- Per call: `shops` (allow-list) and `exclude_shops` (deny-list, applied after the allow-list so an explicit deny wins), on the MCP tools, the HTTP routes and the optimizer. `tests/test_shop_optout.py`.
- Server-wide: `CZ_MTG_DISABLED_SHOPS` (`adapters/__init__.py` `DISABLED_SHOPS_ENV`): comma-separated, case-insensitive, whitespace-tolerant; read in `build_default_adapters` when the `Aggregator` is constructed; matching adapters are never instantiated; unknown names are ignored silently; an info log `disabled adapters via CZ_MTG_DISABLED_SHOPS: ...` lists what was dropped. A disabled (or never configured) shop id passed in `shops=` is accepted and ignored: it simply matches no adapter, so a request naming only such shops gets `no_shops`; `CardCompareService._require_adapter` (account features) raises `ValueError` mentioning the variable.
- Shops off by default regardless of the variable (commented out of `candidates` in `build_default_adapters`, adapter code kept): `magicmadhouse`, `jkentertainment`, `bazaarofmagic`, `spellenwinkel`, `playin`, `magicstore`, `axionnow`, `threeforone` (`tests/test_shop_optout.py` `test_dead_shops_not_in_default_set`, `test_paused_shops_not_in_default_set`). That leaves 12 enabled shops by default; Cardmarket is a 13th only with credentials; `ALL_SHOPS` has 21 ids.
- Cardmarket: `adapters/__init__.py` appends `CardmarketAdapter(credentials=creds)` only if `MkmCredentials.from_env()` is not `None`, which requires all four of `MKM_APP_TOKEN`, `MKM_APP_SECRET`, `MKM_ACCESS_TOKEN`, `MKM_ACCESS_TOKEN_SECRET` to be non-empty (`MKM_API_BASE` optional). Without them Cardmarket is silently absent ("to avoid useless 401s"); `/v1/shops/catalog` then reports it as `enabled: false`. `web/startup_guard.py` `check_production_config` refuses to start in production with any `MKM_*` credential set, so Cardmarket is a local/MCP feature.
- `credentials.py` is separate: per-shop LOGIN credentials for cart features (`CZ_MTG_<SHOP>_USER`, `CZ_MTG_<SHOP>_PASS`, optional `op://` 1Password references resolved through the `op` CLI and cached in `_resolved_secrets`). `credentials_for` raises `CredentialError` for a half-configured pair; `has_credentials` only checks that both variables are non-empty and is what `shop_account_capabilities()` reports as `credentials_configured`. Search does not need these credentials, with one exception: the `rishada` adapter logs in during `search` when `has_credentials("rishada")` is true, so that the cart form and `shop_ref` appear in the HTML (comment in `adapters/rishada.py`). A failed login is not retried for `LOGIN_RETRY_AFTER_S` = 600 s (the search runs anonymously meanwhile), and `credentials_for` runs through `asyncio.to_thread` in every adapter that uses it.

## 13. Bulk resolution used by the decklist path (for orientation)

`CardCompareService._resolve_decklist_names(names)` is passed to the optimizer as `resolve_names`:

- names longer than `MAX_CARD_NAME_LENGTH` (120) are never sent to Scryfall (the parser already rejects them as `line N: name too long`, so this is a second line of defence);
- while backing off: only cached cards (`scryfall.exact_cached`) resolve;
- otherwise one `exact_many` collection call (batches of 75), then a per-name `_exact_game_card` for the first `DECKLIST_RESOLVE_FALLBACK_BUDGET` (25) misses, then `_shorthand_names` for names still unresolved (legend shorthand only, at most `BULK_SHORTHAND_BUDGET` = 40 Scryfall requests in total and only for the first 25 names), all under `DECKLIST_RESOLVE_TIMEOUT_S` (45.0 s);
- never fuzzy; a failure of the collection call sets the 45 s backoff and unresolved names are searched as typed; when the 45 s timeout hits, the backoff starts too and the names resolved up to then are kept (`cards` and `resolved` are filled as results arrive), the rest are searched as typed;
- each resolved card yields a `ResolvedName(search_name, targets, extra_names, more_targets)`; the printed names are fetched lazily per card (`_printed_names`) while that card's shop search runs.

The web name check `POST /v1/decklists/check` (`web/app.py` `check_decklist`) has its own budgets: `CHECK_TIMEOUT_S` 45, `CHECK_FALLBACK_BUDGET` 25 (per-name exact lookups), `CHECK_SUGGESTION_BUDGET` 20 (Scryfall requests for suggestions), `CHECK_CONFIDENT_RATIO` 0.85, and in `service.py` `AUTOCOMPLETE_CANDIDATES` 20 and `SUGGESTION_RESOLVE_TRIES` 3.

## Limits and thresholds

| Value | Symbol | Where |
|---|---|---|
| 120 | `SearchQuery` `name`/`edition` max length; `models.MAX_NAME_LENGTH` (imported by `web/app.py` and `decklist.py`); `MAX_CARD_NAME_LENGTH` | `models.py`, `web/app.py`, `decklist.py`, `service.py` |
| 20.0 s | `PER_SHOP_TIMEOUT_S` | `aggregator.py` |
| 10.0 s | `SOFT_DEADLINE_S` | `adapters/base.py` |
| 600 s / 60 s / 5000 | `CACHE_TTL_S` / `PARTIAL_CACHE_TTL_S` / `CACHE_MAX_ENTRIES` | `aggregator.py` |
| 3 / 900 s / 5 s | `DEFAULT_FAILURE_THRESHOLD` / `DEFAULT_COOLDOWN_S` / `BREAKER_BURST_WINDOW_S` | `aggregator.py` |
| 3 | `PER_HOST_CONCURRENCY` | `http_client.py` |
| 10 s, connect 5 s | `DEFAULT_TIMEOUT` | `http_client.py` |
| 5.0 s | `SCRYFALL_LOOKUP_TIMEOUT_S` | `service.py` |
| 3.0 s | `EDITION_CODES_TIMEOUT_S` | `service.py` |
| 45.0 s | `SCRYFALL_BACKOFF_S`, `DECKLIST_RESOLVE_TIMEOUT_S` | `service.py` |
| 0.7 | `CHECK_SUGGESTION_MIN_RATIO` | `service.py` |
| 25 / 40 | `DECKLIST_RESOLVE_FALLBACK_BUDGET` / `BULK_SHORTHAND_BUDGET` | `service.py` |
| 0.1 s | `MIN_REQUEST_INTERVAL_S` | `scryfall.py` |
| 3.0 s / 4.0 s | `QUEUE_WAIT_MAX_S` / `REQUEST_TIMEOUT` | `scryfall.py` |
| 100000 offers | `CACHE_MAX_OFFERS` | `aggregator.py` |
| 8 MiB / 5 | `MAX_RESPONSE_BYTES` / `MAX_REDIRECTS` | `http_client.py` |
| 75 | `COLLECTION_BATCH_SIZE` | `scryfall.py` |
| 3 pages, 8.0 s | `PRINTED_NAMES_MAX_PAGES`, `PRINTED_NAMES_TIMEOUT_S` | `scryfall.py` |
| 3 pages, 8.0 s, 7 days | `PRINTS_MAX_PAGES`, `PRINTS_TIMEOUT_S`, `PRINTS_CACHE_TTL_S` | `scryfall.py` |
| 30 days | `EXACT_CACHE_TTL_S`, `PRINTED_NAMES_CACHE_TTL_S`, `LEGACY_CACHE_TTL_S` | `scryfall.py` |
| 365 days | `EXACT_PRUNE_AFTER_S` | `scryfall.py` |
| 5000 / 3600 s | `MISS_CACHE_MAX` / `MISS_CACHE_TTL_S` | `scryfall.py` |
| 5000 / 3600 s | `ALIAS_CACHE_MAX` / `ALIAS_CACHE_TTL_S` | `scryfall.py` |
| 300 s | `FAILURE_MEMORY_TTL_S` (failed printed-names lookup) | `scryfall.py` |
| 6.0 s | `SCRYFALL_TIMEOUT_S` (Magic Store's own name lookup) | `adapters/magicstore.py` |
| 8.0 s | `POPULAR_TIMEOUT_S` | `scryfall.py` |
| 24 h / 5.0 s / 1 h | `CACHE_TTL_SECONDS` / `REQUEST_TIMEOUT_SECONDS` / `FAILURE_RETRY_SECONDS` | `fx.py` |
| 2 chars min, 10 results | `AUTOCOMPLETE_MIN_LENGTH`, `AUTOCOMPLETE_LIMIT` | `web/app.py` |

## Gotchas

- A Scryfall lookup that only ran out of our own time budget (queueing included) does not start the backoff, so two slow but answering requests do not; an error or a single request over 4 s does.
- Every response of the shared client is read in full and capped, and a redirect off the site or off https raises `UnsafeResponse` (architecture doc, "Shared HTTP client").
- Resolution happens once per request but in two places: with quota enabled the web route resolves first (from the cache alone when the caller is out of searches, `quota.may_lookup`) and passes `card=`; without quota `compare_card` resolves. Keep both paths in sync when changing resolution (`tests/test_compare_name_resolution.py`).
- `resolve_card` caches nothing itself: speed comes from the Scryfall disk cache (`exact-` files) and, for typos, the in-memory alias map in `ScryfallClient`. A fuzzy hit is stored on disk only under the canonical name, so a restart forgets typo to canonical mappings (the next typo costs one fuzzy request) but the directory does not grow with misspellings. A fuzzy lookup of a correctly typed name is answered from its `exact-` file, also after a restart.
- `_name_targets` is awaited after the shop search, so a cold printed-names lookup delays the response by up to 8 s even when all shops answered (not during a Scryfall backoff, and not for 5 minutes after a failed lookup of that card).
- Results returned from the aggregator share `Offer` objects with the cache (see architecture doc); the filters create new lists but not new offers.
- `ShopSearchResult.offer_count` is post-filter, `ShopStatus.last_offer_count` is pre-playable-filter and pre-name-filter.
- A failed shop in a multi-name search (DFC full and front name) is invisible if the other name succeeded WITH offers: the user can get fewer offers without any error row. When the other name found nothing, the shop is reported as `error`.
- The offer filter by link host means a shop whose `base_url` differs from the host it really links to (a new domain, a CDN-hosted product page) shows no offers at all after the move; fix `base_url` in the adapter. `bazaargames`, `blacklotus` and `magicstore` also apply `is_same_site` to hrefs before fetching them.
- Not changed on purpose: names of 121 or more characters never reach this pipeline from the web (422), and a decklist item with such a name is a parse error, not a failure of the whole list (see the decklist doc).
- Edition `Offer.edition` normalization (`normalize_edition`) runs on every `Offer` construction, so adapter code should not pre-normalize in a different way.

## Changing this safely

- Change how a typed name is resolved or which names are accepted: `service.py` (`resolve_card`, `_card_names`, `_name_targets`, `shop_listed_name`, `NON_GAME_LAYOUTS`, `FRONT_FACE_LAYOUTS`) and `name_match.py`. Tests: `tests/test_review_core.py` (alias map, backoff, blank edition, resolution timeout), `tests/test_compare_name_resolution.py`, `tests/test_name_filter_service.py`, `tests/test_multiface_search.py`, `tests/test_name_match.py`, `tests/test_service.py`, `tests/test_web_compare.py`. A change to `FRONT_FACE_LAYOUTS` or the matching rules must also be reflected in `docs/web-search-contract.md` and the README.
- Change edition matching: `editions.py` (`_ORDINALS`, `_DROPPED`, `edition_matches`) and `service.py` `_edition_codes`. Tests: `tests/test_editions.py`, `tests/test_service_edition_filter.py`.
- Change which offers are dropped centrally (price, link host): `aggregator.py` `_sanitize_offers`, `http_client.py` `is_same_site`; tests `tests/test_review_core.py` (`test_non_positive_prices_are_dropped`, `test_offer_with_foreign_link_is_dropped_and_logged`, `test_is_same_site`).
- Change what counts as a non-playable or illegal product: `filters.py`; tests `tests/test_filters.py`, `tests/test_aggregator_filter.py`, `tests/test_optimizer*.py`.
- Add a parser rule used by adapters (condition word, language, price format): `normalize.py` maps; tests `tests/test_normalize.py`, plus the affected adapter test with its fixture.
- Add a currency: `fx.py` `STATIC_DEFAULTS` and `ENV_VARS` (the CNB sheet must then contain it, because `_fetch_cnb` requires every `STATIC_DEFAULTS` currency), the README configuration table, `tests/test_fx.py`.
- Change the Scryfall client (endpoints, cache, throttling): `scryfall.py`; tests `tests/test_scryfall.py`, `tests/test_scryfall_hardening.py`. The suite replaces `cz_mtg_compare.service.ScryfallClient` in `tests/conftest.py` with `_OfflineScryfall` (which now has `resolve`, `exact_many`, `exact_cached`, `printed_names`, `autocomplete`, `prints`, `popular_containing`), so a new Scryfall method used by the service must be added there too. The stub only affects services constructed inside a test: `default_service` (built at import) and the `ScryfallClient` that `magicstore` creates itself are real clients.
- Add a field to `Offer`: `models.py` `Offer`; `tests/_factories.py` `make_offer`; check `optimizer.py` (it reads offers with `getattr` for `stock_exact`), the web response models and the dedupe key in `aggregator.py` `_merge_responses`.
- Change response status semantics: `aggregator.py` `search_with_status`, `service.py` `_filter_offers`, `docs/web-search-contract.md`, the private web client. Tests: `tests/test_search_diagnostics.py`, `tests/test_aggregator.py`, `tests/test_name_filter_service.py`.
