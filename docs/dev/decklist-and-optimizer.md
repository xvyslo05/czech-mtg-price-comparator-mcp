# Decklists, name checking and the optimizer

This document covers the whole bulk-list ("decklist") flow of the backend: the text parser, the name check endpoint (`POST /v1/decklists/check`), the optimizer that turns a list into a shopping plan, the two optimize endpoints (plain and NDJSON stream), how the quota and attempt caps are charged for them, and where the time goes. The HTTP contract (status codes, quota JSON shapes) is also described in [`../web-search-contract.md`](../web-search-contract.md); this document is the developer view of how it is produced and what can go wrong.

Source files:

- `src/cz_mtg_compare/decklist.py` (parser)
- `src/cz_mtg_compare/models.py` (`MAX_NAME_LENGTH`, imported by the parser)
- `src/cz_mtg_compare/optimizer.py` (strategies, allocation, result models)
- `src/cz_mtg_compare/service.py` (`CardCompareService.optimize_decklist`, bulk name resolution, suggestion lookup)
- `src/cz_mtg_compare/scryfall.py` (`ScryfallClient`: collection lookup, caches, throttle)
- `src/cz_mtg_compare/name_match.py`, `src/cz_mtg_compare/filters.py` (offer name matching, tournament-illegal printings)
- `src/cz_mtg_compare/web/app.py` (routes `check_decklist`, `optimize_decklist`, `optimize_decklist_stream`, constants `CHECK_*`)
- `src/cz_mtg_compare/web/schemas.py` (request / response models)
- `src/cz_mtg_compare/web/quota.py`, `src/cz_mtg_compare/web/rate_limit.py` (only the calls the decklist flow makes; quota internals are documented elsewhere)

Verified against commit 349bea0 and later changes on this branch, on 2026-12-22.

Tests: `tests/test_decklist_parser.py`, `tests/test_decklist_names_security.py`, `tests/test_optimizer.py`, `tests/test_optimizer_allocation.py`, `tests/test_optimizer_limits.py`, `tests/test_optimizer_merge_and_native.py`, `tests/test_optimizer_progress.py`, `tests/test_optimizer_tolerance.py`, `tests/test_optimizer_unresolved_and_status.py`, `tests/test_web_decklist_check.py`, `tests/test_web_decklist_stream.py`, `tests/test_review_web.py` (name length, cap order, check fail-open, stream slot release), `tests/test_review_core.py` (decklist resolution timeout keeps resolved names) (shared fixtures: `tests/_factories.py` `StubAdapter` / `make_offer`, `tests/_web_env.py` `Env`).

## Where the flow is used

| Surface | Entry point | Name resolution | Quota |
|---|---|---|---|
| Web `POST /v1/decklists/check` | `web/app.py` `check_decklist` | Scryfall, fuzzy + suggestions | reserve only, never charges |
| Web `POST /v1/decklists/optimize` | `web/app.py` `optimize_decklist` | `CardCompareService._resolve_decklist_names` | `quota.gate` (charges) |
| Web `POST /v1/decklists/optimize/stream` | `web/app.py` `optimize_decklist_stream` | same | `reserve` + `charge` by hand |
| MCP tool `optimize_decklist` | `server.py` `optimize_decklist` -> `default_service.optimize_decklist` | same | none (the MCP server is not limited) |

All optimize paths go through `CardCompareService.optimize_decklist`, which calls `DecklistOptimizer.optimize(..., resolve_names=self._resolve_decklist_names)`. `DecklistOptimizer.optimize` called without `resolve_names` (as most optimizer unit tests do) performs no Scryfall resolution and does not filter offers by name at all (`test_optimizer_without_resolver_keeps_offers_unfiltered`).

## 1. Parser (`decklist.py`)

`parse_decklist(text) -> DecklistParseResult` is pure and synchronous. Result fields: `entries: list[DecklistEntry]` (`quantity`, `name`, `section: DeckSection`, `raw_line`), `errors: list[str]` (user-facing messages, never raw stack traces), `total_cards: int` (sum of quantities of the accepted entries; rejected items add nothing).

### Constants and errors

| Symbol | Value | Meaning |
|---|---|---|
| `MAX_TOTAL_CARDS` | 1000 | Cap on the summed quantities of all accepted items |
| `MAX_LINE_LENGTH` | 300 | Cap on a line's length after whitespace collapsing |
| `models.py` `MAX_NAME_LENGTH` | 120 | Cap on one card name; a longer name is the parse error `line N: name too long` (the same limit as `SearchQuery.name` and every card route) |
| `web/schemas.py` `MAX_DECKLIST_LENGTH` | 100_000 | Request body field cap (`min_length=1`); longer or empty -> 422 |
| `optimizer.py` `DEFAULT_MAX_UNIQUE_CARDS` / `MAX_UNIQUE_CARDS_ENV` (`CZ_MTG_MAX_UNIQUE_CARDS`) | 100 | Cap on distinct card names per optimize / check call (see section 4) |

`DecklistError(ValueError)` is the only exception whose message is shown to callers. Messages:

- `decklist has {total} cards, exceeds the 1000-card limit` (from `parse_decklist`, a `DecklistError`).
- `decklist has {n} unique cards, exceeds the {limit}-card search limit.` raised by `optimizer.py` `unique_decklist_entries` as a plain `ValueError`; `web/app.py` `_unique_entries` and the `run` closure of `optimize_decklist` re-raise it as `DecklistError` so the text is shown (a `pydantic.ValidationError` is re-raised untouched, see Gotchas).
- Parse messages that go into `errors` (not exceptions): `line {i}: line too long`, `line {i}: could not parse '{shown}'`, `line {i}: invalid entry '{shown}'`, `line {i}: name too long`. `i` is the 1-based line number; `shown` is the whole line if it held one item, else just that item (the `name too long` message does not repeat the text). They are returned as `unparsed` by the check endpoint and as `parser_errors` in the optimize result (same strings). No parse error fails the whole list.

Every `ValueError` that is not a `DecklistError` reaching the app becomes `400 {"detail": "invalid request"}` (`web/app.py` `_value_error_handler`); a `DecklistError` becomes `400 {"detail": <its message>}`.

### Line processing, in order

For each line of `text.splitlines()`:

1. Whitespace collapse: `" ".join(raw.split())`. This is the ReDoS hardening (see below). Blank lines are skipped.
2. Comment lines: a collapsed line starting with `//` or `#` is skipped silently.
3. Length: more than `MAX_LINE_LENGTH` characters -> error `line N: line too long`, line skipped. The length is measured after collapsing, so a short line padded with spaces is fine (`test_line_limit_applies_after_collapsing`).
4. Section header: if the line without trailing `:` (stripped, lowercased) equals a key of `_SECTION_KEYWORDS` the current section changes and the line is consumed. The header `about` starts an "about" block instead.
5. If inside an about block (and the line was not a header) the line is ignored: not a card, not an error.
6. Otherwise the line is split into items (`_split_items`) and each item is parsed. A name with a control character (`models.clean_name`) is reported as `line N: invalid entry ...` and skipped; the other items are parsed as usual.

`_SECTION_KEYWORDS` (case-insensitive, optional trailing colon):

| Header text | `DeckSection` |
|---|---|
| `deck`, `main`, `mainboard`, `main deck` | `MAIN` |
| `sideboard`, `side`, `sb`, `companion` | `SIDEBOARD` |
| `maybeboard`, `maybe` | `MAYBEBOARD` |
| `commander`, `commanders` | `COMMANDER` |

`Companion` is deliberately `SIDEBOARD`. The `About` block (MTG Arena export: `About` / `Name <deck name>`) lasts until the next recognised section header; any header, including `Deck`, ends it. The initial section is `MAIN`. The section applies to every following item until the next header. Sections do not change what is bought: the optimizer treats every entry alike (commander, sideboard and maybeboard cards are searched and bought); the section is only carried through to `CardPick.section`.

### Items per line

`_split_items` splits a line into items:

- on `;`, and on `,` followed by whitespace and a digit (`_ITEM_SPLIT_RE` = `;|,\s+(?=\d)`), so `Jace, the Mind Sculptor` and `Borrowing 100,000 Arrows` stay one name;
- additionally on every `, ` that directly follows a piece ending in a trailing quantity (`_TRAILING_QTY_RE`), so `Sol Ring x2, Lightning Bolt x3` is two items but `Jace, the Mind Sculptor x2` is one.

Empty items are dropped (`Sol Ring;; Island;` -> two items).

### Item grammar

Per item, in this order:

1. `SB:` prefix (`_SB_PREFIX_RE`, `^\s*sb\s*:\s*`, case-insensitive, space before the colon allowed) is removed and marks only this item as sideboard; it does not change the section for later lines. A bare `SB:` line is a section header (section header check runs first).
2. Trailing tags are stripped repeatedly from the end (`_strip_tags` with `_TAG_RE` = `\s+(?:\[[^\]]*\]|\^[^^]*\^|#\S*)$`): `[Category]`, `^Tag,#hex^` and a whitespace-preceded `#word` / `#!word`.
3. `_LINE_RE` is matched on the result: `[<qty><separator>] <name> [(set...) ...] [*foil*]`.
   - quantity: digits (`\d+`, any Unicode decimal digit; full-width digits work), then a separator: `x`, `ks`, `krát` (case-insensitive, optionally preceded by spaces, **must be followed by whitespace**), or `×` (spaces optional), or plain whitespace;
   - name: anything up to the first `(` or `*`, lazily, then whitespace collapsed;
   - optional set / collector chunk: `(...)` followed by anything except `*` (this swallows collector numbers and any `x4` after the set);
   - optional `*...*` foil marker; then end of item.
4. A leading quantity of the item wins. Only when there is none, a trailing quantity inside the name is read (`_TRAILING_QTY_RE`: `\s+(?:[xX×]\s*(\d{1,4})|(\d{1,4})\s*[xX×])$`) and removed from the name.
5. Quantity absent -> 1.
6. Rejections (error `line N: invalid entry '...'`): quantity `<= 0`, empty name, or a name that is only digits (`123`). A name longer than `MAX_NAME_LENGTH` (120) characters, checked after the rejections above and after tag, set and quantity were removed, is `line N: name too long`; such an item adds nothing to the totals and the other items of the line still count. No match at all (for example `(CMR) 263`) -> `line N: could not parse '...'`.

Accepted examples (all verified by tests or by running the parser):

| Input | Result (qty, name, section) |
|---|---|
| `4 Lightning Bolt` | 4, Lightning Bolt, main |
| `4x Lightning Bolt`, `4 x ...`, `4X`, `4×Lightning Bolt`, `4 ×`, `4ks`, `4 ks`, `4krát`, `4 KRÁT` | 4 |
| `Sol Ring` | 1 |
| `Lightning Bolt x4`, `x 4`, `×4`, `4x`, `4 ×` (trailing) | 4 |
| `1 Sol Ring (CMR) 263`, `1 Lightning Bolt (M11) 149 *F*` | name without set / collector / foil |
| `1x Counterspell [Interaction] ^Have,#37d67a^`, `2 Brainstorm #!Cantrip`, `1 Sol Ring (CMR) 472 *F* #ramp` | tags stripped |
| `5 Sol Ring, 2krát Sylvan Library, 25x Lightning Bolt` | three items, 32 pieces |
| `2 Sol Ring; 3 Counterspell` | two items |
| `SB: 2 Negate`, `sb:1 Duress`, `SB : Island x3` | sideboard |
| `1 Fire // Ice`, `1 Wear // Tear` | name keeps ` // ` |

Not parsed as you might expect (all verified by running the parser):

| Input | Result | Why |
|---|---|---|
| `2 Lightning Bolt x4` | 2, `Lightning Bolt x4` | trailing quantity only without a leading one |
| `Lightning Bolt 4` | 1, `Lightning Bolt 4` | a bare trailing number is part of the name |
| `Lightning Bolt (M10) x4` | 1, `Lightning Bolt` | the set chunk swallows `x4` |
| `4xLightning Bolt` | 1, `4xLightning Bolt` | `x` needs whitespace after it |
| `x4 Island` | 1, `x4 Island` | no leading multiplier form |
| `1 Lightning Bolt [Burn] (M10)` | name `Lightning Bolt [Burn]` | tags are stripped only at the very end of the item |
| `4 Lightning Bolt # comment` | name `Lightning Bolt # comment` | only a single trailing `#word` token is a tag; inline comments are not supported |
| `4 Lightning Bolt,` | name `Lightning Bolt,` | trailing comma not trimmed |
| `600 Island, 401 Swamp` | `DecklistError` (1001 > 1000) | caps apply across items |
| `1 Sol Ring` followed by a 130 character name | error `line 2: name too long`, Sol Ring kept | an item with an over-long name is skipped, not fatal |

### What is ignored

Blank lines; lines starting with `//` or `#`; the about block (until the next section header); empty items (`;;`). Nothing else is silently ignored: everything else either becomes an entry or an `errors` message.

### ReDoS hardening

`_LINE_RE` has nested optional parts; with long runs of whitespace inside a line it backtracked cubically (QA finding SEC-1: a 1.4 KB anonymous request stalled the event loop for seconds). Fixes, all in `parse_decklist`: collapse whitespace first, cap the line length at 300 after collapsing, and (in `web/app.py`) answer the list-independent denials (401 / 402 `plan_required`) before the list is parsed. `tests/test_decklist_names_security.py` pins timings (`< 0.5 s` for 5000 spaces, 4000 commas and a 100 000 character line; `< 2 s` for 20 000 lines). Any change to `_LINE_RE`, `_TAG_RE` or `_split_items` needs those tests re-run, and any new regex must be safe on adversarial whitespace, `,`, `;` and `^` input.

## 2. Name check (`POST /v1/decklists/check`)

Purpose: verify card names against Scryfall before the (slow, charged) search, so the web UI can offer typo fixes. Request `DecklistCheckRequest {decklist}`; response `DecklistCheckResponse {entries, unparsed}` with `DecklistCheckEntry {name, count, status, card, confident}`.

```json
{"entries": [{"name": "soulring", "count": 5, "status": "suggestion", "card": "Sol Ring", "confident": true}],
 "unparsed": ["line 3: could not parse '(not a card)'"]}
```

Field semantics: `name` as typed (first spelling of a case-insensitively merged card), `count` the summed quantity, `status` one of `ok` / `suggestion` / `unknown`, `card` the name shops list the card under (`shop_listed_name`: front face for the layouts in `service.py` `FRONT_FACE_LAYOUTS`, the full `A // B` otherwise; `None` for `unknown`), `confident` only on suggestions (`None` otherwise). Entries are in list order of first occurrence.

### Access and quota (what the route does before looking at Scryfall)

1. `quota.bulk_precheck(request)`: 401 anonymous, 402 `plan_required`, 503 quota store down - before the list is parsed.
2. `_unique_entries(payload.decklist)`: parses and dedupes; a `DecklistError` (1000-card cap, unique-card cap) is `400` with its message; no quota effect. Names over 120 characters never get here: they are in `unparsed` (`line N: name too long`).
3. Quota enabled: `quota.reserve(request, kind="decklist", key=<list key>)` with no `cards=` and no `attempt=`: the plan's card cap (`bulk_too_large`) is **not** checked here (the search enforces it), the daily limit is (402 `quota_exceeded`) unless the same list was already charged today (`Reservation.exists`). `charge` is never called, so nothing is written and the attempts cap is not touched. Quota disabled: nothing more (`bulk_precheck` already ran `quota.deny_bulk`, so a verified login is still required).
4. The list key (`_decklist_quota_key`) is the SHA-256 of the sorted lines `"<quantity> <normalize_name(name)>"` of all parsed entries (not merged per name, sections ignored), so the same list reordered or re-cased maps to the same key; it is the same key the optimize endpoints use, which is why a list already searched today passes the check when the daily budget is used up.
5. Rate limit: `rate_limit.py` classifies `POST /v1/decklists/check` into its own bucket `check`, with the limit `optimize_per_minute` (`CZ_MTG_RATE_OPTIMIZE_PER_MINUTE`, default 3 per client IP per process per minute).

### Lookup algorithm (`lookup()` inside `check_decklist`)

Constants in `web/app.py`:

| Constant | Value | Meaning |
|---|---|---|
| `CHECK_TIMEOUT_S` | 45.0 | `asyncio.wait_for` over the whole lookup |
| `CHECK_FALLBACK_BUDGET` | 25 | Names the batch missed that may get per-name requests |
| `CHECK_SUGGESTION_BUDGET` | 20 | Scryfall requests for suggestions per check |
| `CHECK_CONFIDENT_RATIO` | 0.85 | `SequenceMatcher` ratio for a typo fix to be `confident` |
| `models.py` `MAX_NAME_LENGTH` | 120 | enforced by the parser (`name too long` in `unparsed`), so the check never sees a longer name |
| `service.py` `CHECK_SUGGESTION_MIN_RATIO` | 0.7 | Minimum similarity of a fuzzy hit to be offered |
| `service.py` `AUTOCOMPLETE_CANDIDATES` | 20 | Completions requested per autocomplete call |
| `service.py` `SUGGESTION_RESOLVE_TRIES` | 3 | Candidates resolved to a game card per name |
| `service.py` `SCRYFALL_BACKOFF_S` | 45.0 | Pause of Scryfall lookups after a failure |
| `scryfall.py` `COLLECTION_BATCH_SIZE` | 75 | Names per `POST /cards/collection` |

Steps:

0. If `svc.scryfall_backing_off()` the whole list is returned unverified (`ok`, `card` = typed name) without any request.
1. `svc.scryfall.exact_many(names)`: exact on-disk cache first, then one collection request per 75 uncached names (hits are written to the cache; misses are not cached). Returns a dict keyed by lowercased name. A failure raises (`httpx.HTTPError`); see "Failure mapping" below.
2. Collection misses in list order: the first `CHECK_FALLBACK_BUDGET` (25) are "budgeted"; the rest of the misses are returned as `ok` with `card` equal to the typed name (unverified) so one caller cannot flood the shared Scryfall throttle.
3. Per entry (`one()` wraps `verify()`; all entries concurrently via `asyncio.gather`):
   - not in the collection result and either not budgeted or Scryfall started backing off meanwhile -> `ok`, `card` = typed name (unverified);
   - otherwise `card = collection hit or scryfall.resolve(name, exact=True)`; a game card (`is_game_card`: layout not in `NON_GAME_LAYOUTS`) -> `ok`, `card = shop_listed_name(card)`;
   - no exact hit (`card is None`) -> `scryfall.resolve(name, exact=False)` (fuzzy); a game card that passes `is_plausible_suggestion` (typed name contained in the found name, or similarity >= 0.7; `sol rng` -> `Oathsworn Giant` fails) becomes a suggestion;
   - a token or other non-game hit (exact or fuzzy), an implausible fuzzy hit, or a name too short (`Ragavan`, `Jace` resolve to tokens) falls to `svc.suggest_game_card(name, spend)`: Scryfall autocomplete of the typed text (limit 20); when empty and the first `max(4, len // 2)` characters differ from the name, autocomplete of that prefix; candidates from `_suggestion_candidates` (a single legend shorthand `name,` first - several shorthands such as `Jace` give no candidates at all -, then names containing the typed text as whole words (word at the start first), then as a substring, then plausible similar names by ratio); at most 3 candidates are resolved exactly and the first game card wins. Every Scryfall call first asks `spend()`.
   - `suggest_game_card` returns a card -> suggestion; returns `None` -> `unknown`; raises `SuggestionUnavailable` (budget spent, Scryfall backing off, or a request failed) -> `ok` with `card` = typed name (unverified, never `unknown`).
4. `suggestion()` builds the entry: `suggested = shop_listed_name(card)`, `confident = _is_confident_suggestion(name, card)`: true when the normalized `card.name` or shop-listed name starts with `typed + ","` (legend shorthand) or has a `SequenceMatcher` ratio >= 0.85 against the typed name (typo fix). When not confident, the typed text has >= 3 normalized characters, is contained in the suggested name and `spend()` still has budget, `scryfall.popular_containing(name)` (`GET /cards/search?q=name:"<text>" game:paper&order=edhrec&unique=cards`, not cached, 8 s timeout) is asked and the first game card whose shop-listed name contains the typed text replaces the suggestion (`Bolt` -> `Lightning Bolt`, still `confident: false`). `httpx.HTTPError` / `ValueError` there are swallowed and the earlier suggestion stays.

`status="suggestion"` entries are the only ones with `confident` set. Web clients pre-select only confident ones.

Failure mapping: the check never answers 502 and never turns a Scryfall problem into `unknown`. An `httpx.HTTPError`, `ValueError` or `TimeoutError` while verifying ONE name (`one()`) marks that name `ok` unverified and starts the Scryfall backoff (`svc.start_scryfall_backoff()`); the same exception out of `lookup()` as a whole (the collection call, or the 45 s `CHECK_TIMEOUT_S`) starts the backoff and returns EVERY name unverified. Only the exception type is logged. Scryfall failing inside the suggestion path (`SuggestionUnavailable`) also leaves the name `ok` unverified.

Tokens are never `ok`: a name whose exact (or fuzzy) Scryfall hit has a layout in `NON_GAME_LAYOUTS` (`token`, `double_faced_token`, `emblem`, `art_series`, `planar`, `scheme`, `vanguard`, `front_card`) is never returned as `ok` and never offered as the suggestion.

Because every unverifiable name is `ok`, a client cannot tell a verified name from an unverified one except that `card` equals the typed name.

The suggestion budget is a closure counter shared by all concurrent names of one request (`spend()`); who gets the 20 requests depends on await order, so under a large list of bad names the later names become unverified `ok`.

## 3. Bulk name resolution inside the optimizer (`service.py`)

The optimizer resolves names in `CardCompareService._resolve_decklist_names(names) -> dict[lowercased typed name, ResolvedName]`. It is stricter and more fail-open than the check:

1. Names longer than `MAX_CARD_NAME_LENGTH` (120) are not looked up (the parser has already rejected them; this is a second line of defence for direct service calls).
2. While Scryfall is in backoff (`_scryfall_down_until`, set for `SCRYFALL_BACKOFF_S` = 45 s after any failure), no requests are made, but cached cards still resolve (`ScryfallClient.exact_cached`).
3. Otherwise `exact_many` (collection, 75 per batch, disk cache). On failure the exception's `partial` attribute (cache hits and finished batches) is kept, backoff starts, and no per-name lookups follow.
4. If the collection succeeded, the first `DECKLIST_RESOLVE_FALLBACK_BUDGET` (25) misses get a per-name `scryfall.resolve(name, exact=True)` (`_exact_game_card`, 5 s each, `SCRYFALL_LOOKUP_TIMEOUT_S`). This catches names the collection answer could not be matched to (face names are matched by `exact_many` itself). Never fuzzy.
5. Tokens and other non-game objects are refused (`is_game_card`).
6. Names still unresolved get `_shorthand_names`: only a single unambiguous legend shorthand from autocomplete is accepted (`Ragavan` -> `Ragavan, Nimble Pilferer`), `suggest_game_card(..., shorthand_only=True)`, budget `BULK_SHORTHAND_BUDGET` = 40 Scryfall requests, at most the first 25 unresolved names. Nothing else is guessed.
7. The whole resolution is capped by `DECKLIST_RESOLVE_TIMEOUT_S` = 45. On the timeout the Scryfall backoff starts and the names resolved up to then (disk hits, seeded from `exact_cached` before the collection request so a timeout inside that request keeps them; finished batches; finished exact lookups; `cards` is filled as results arrive) are kept, the rest are searched as typed. On any other exception the result is `{}` and every name is searched as typed.

`ResolvedName` (`optimizer.py`): `search_name` (the name shops list it under, `shop_listed_name`), `targets` (accepted offer names: card names, printed names Scryfall already returned, front face, plus the typed name for an exact match), `extra_names` (the full `A // B` when `search_name` is a front face; searched as an extra query per shop), `more_targets` (async callable `CardCompareService._printed_names`: printed names in other languages through `ScryfallClient.printed_names`, at most 3 result pages and 8 s, disk cached; empty while Scryfall is backing off; started as a task when the card's shop search starts, but awaited AFTER that search inside the same per-card `_search`, so a cold lookup can delay that card's filtering and progress event by up to 8 s (it does not hold the concurrency slot); a failure only logs a warning and English names are used).

Scryfall budgets and throttling, summarised (there is no "per minute" Scryfall budget in the code; the only per-minute limits are on our own endpoints, section 5):

| What | Limit | Symbol |
|---|---|---|
| Per-process spacing of any Scryfall call | 0.1 s (about 10 requests/s) | `scryfall.py` `MIN_REQUEST_INTERVAL_S`, `_throttle` |
| Per-host concurrency for `api.scryfall.com` | `http_client.host_slot` semaphore | `http_client.py` |
| Check: per-name requests after the batch | 25 names | `CHECK_FALLBACK_BUDGET` |
| Check: suggestion requests | 20 per request | `CHECK_SUGGESTION_BUDGET` |
| Optimize: per-name exact lookups | 25 names | `DECKLIST_RESOLVE_FALLBACK_BUDGET` |
| Both: per-name lookups of one list queued at once | 8 | `service.LIST_LOOKUP_CONCURRENCY` |
| Optimize: shorthand guesses | 40 requests | `BULK_SHORTHAND_BUDGET` |
| Whole-step timeouts | 45 s (check and optimize resolution) | `CHECK_TIMEOUT_S`, `DECKLIST_RESOLVE_TIMEOUT_S` |

Caching (`scryfall.py`): cards found by `resolve` / `exact_many` are cached on disk as JSON under `CZ_MTG_SCRYFALL_CACHE` (default `~/.cache/cz-mtg-compare/scryfall/`), files expire by mtime (cards and printed names 30 days, printings `PRINTS_CACHE_TTL_S` 7 days; `exact_cached` still returns stale files while Scryfall is down; a daily prune deletes old files). Not-found results are kept in memory only (`_misses`, `MISS_CACHE_MAX` = 5000, `MISS_CACHE_TTL_S` = 3600 s) so anonymous clients cannot grow the cache directory. `exact_many` does not cache misses; `popular_containing` and `autocomplete` are not cached. Failures are never cached on disk (a failed printed-names lookup is remembered in memory for `FAILURE_MEMORY_TTL_S` = 300 s). Fuzzy hits (the check's typo path) are stored on disk only under the canonical name; the typed text goes into an in-memory alias map.

## 4. Optimizer (`optimizer.py`)

### Inputs

`DecklistOptimizer.optimize(decklist_text, in_stock_only=True, include_non_playable=False, shops=None, exclude_shops=None, strategy="cheapest", on_progress=None, min_condition=None, resolve_names=None) -> DecklistOptimization`.

- `min_condition`: coerced to `Condition`; `Condition.UNKNOWN` raises `ValueError("min_condition must be one of NM, EX, GD, LP, PL, HP")`. The web schema only allows `NM|EX|GD|LP|PL|HP` or `null` (422 otherwise).
- `shops=[]` means all shops here (`shop_filter == []` -> `None`), unlike `Aggregator.search_with_status`, where an empty list selects no shops. The web layer passes the plan-adjusted shop list (`reservation.effective_shops`; `empty_means_all=True`).
- `unique_decklist_entries(text)` parses, merges entries case-insensitively (quantities summed; first-seen casing and section kept) and enforces the unique-card cap: `_max_unique_cards()` reads `CZ_MTG_MAX_UNIQUE_CARDS`; unset or empty silently gives `DEFAULT_MAX_UNIQUE_CARDS` = 100, a non-integer or `<= 0` value logs a warning and falls back to it (this env var never fails startup).

### Pipeline

1. Parse + dedupe (above). An empty list gives an empty result without error (`test_empty_decklist_returns_empty_optimization`); an over-cap list raises.
2. Resolve names (if `resolve_names` given): one call for all distinct names (section 3).
3. Merge name variants of one card (`_merge_same_card`): entries whose resolved key `(search_name.lower(), extra_names lowercased)` is equal are merged (`Fire // Ice` and `Fire/Ice`, `Delver of Secrets // Insectile Aberration` and `Delver of Secrets`); quantities are summed, the first entry keeps its name and section, the others are remembered as aliases. Unresolved names merge only with an identical lowercased typed name. Differently resolved cards never merge. `unique_cards` in the result counts merged cards; progress `total` and `done` still count every typed name.
4. Fan out one `Aggregator.search_with_status` per merged card under an `asyncio.Semaphore` of `_max_concurrent_cards()` (see below). Query: `SearchQuery(name=search_name or typed name, in_stock_only, include_non_playable)`, `extra_names` from the resolution. Each search itself fans out to all selected shops in parallel (per-shop timeout `aggregator.py` `PER_SHOP_TIMEOUT_S` = 20 s; shop results cached `CACHE_TTL_S` = 600 s per shop, name, edition and `in_stock_only`; a partial result cut short by an adapter's soft deadline is cached `PARTIAL_CACHE_TTL_S` = 60 s; circuit breaker per shop, see the aggregator documentation). Both passes send `count_faults=card is not None or resolve_names is None`: a failure of an unresolved entry does not count toward a shop's circuit breaker, successes count.
5. Per card, after its search (still inside `_search`): record per-shop status; filter offers (below); call `on_progress` once per typed name (aliases included).
6. Retry pass (`optimize`, after every card has been searched): every card whose result for some shop was `error` with code `adapter_error` or `unavailable` (`RETRY_CODES`), where that shop returned `success` for at least one card of this run, is searched once more for exactly those shops (`search_with_status(..., shops=<those shops>, exclude_shops=<same>, extra_names=<same>, cache_only=<current slow_shops>)`), under the same semaphore, cards in parallel, as explicit cancellable tasks (`_retry`). When a 429 pause held back requests to one of those shops, the pass first waits until the longest such pause of at most `RETRY_PAUSE_MAX_S` = 20 s has ended (`Aggregator.pause_remaining`); a longer pause is not waited out. `timeout` is never retried, a shop in `slow_shops` at that moment is not retried (it would only produce a cache-only `timeout` row that overwrites the real code), and a shop that never answered in this run is not retried (it is probably down, and retrying would double the load on it). The retried offers go through the same per-card filtering as the main pass (`_filter_offers`) and are added to that card's offers. No progress events are emitted (the `card` events already reached done == total); one INFO line ("failed for some cards but answered for others") states the number of cards and shops. Why: a short outage of our own network fails the cards that happen to be in flight; the shop answers right after.
7. Allocate stock (cheapest split), compute shop bundles, optionally run the fewest-shops search, build the shopping plan.

### Concurrency

`MAX_CONCURRENT_CARDS` = 6, overridable with `CZ_MTG_OPTIMIZE_CONCURRENCY` (`OPTIMIZE_CONCURRENCY_ENV`), read when the `DecklistOptimizer` is constructed (`_max_concurrent_cards()`); an invalid or non-positive value raises `ValueError("CZ_MTG_OPTIMIZE_CONCURRENCY must be a positive integer")` at construction. Rationale (comment in `optimizer.py`): each card search fans out to every enabled shop; without the outer cap a 100-card deck enqueued hundreds of requests behind the per-host semaphore and most timed out waiting in the queue; with the cap the requests in flight are about six times the number of shops. The semaphore covers only the aggregator search, not the name filtering afterwards. It is a rolling window, not strict waves (a new card starts as soon as a slot frees), but each card finishes only when its slowest shop answers (see section 8).

Slow-shop cutoff (`SLOW_SHOP_TIMEOUTS` = 2): the optimizer counts, per shop, the cards whose `ShopSearchResult` came back as `error` with code `timeout`. That code comes from the aggregator's outer `PER_SHOP_TIMEOUT_S` = 20 s (the circuit breaker treats it as neutral, so it never opens for it) and from a `TimeoutError` of the adapter. httpx's `ReadTimeout` (`adapter_error` with `aggregator.READ_TIMEOUT_MESSAGE`) counts too, but read timeouts of card searches that overlapped count as one, because one stall of our own network hits every request in flight; those cards stay retryable. Connect timeouts, other errors and `unavailable` do not count. When a shop reaches the threshold it is appended to the run-local `slow_shops` list (logged once at INFO) and every card search started afterwards passes it in `search_with_status(..., cache_only=...)`: the shop is answered from the aggregator cache when every sub-query of that card is cached (the cache is shared by all users, so popular cards often are), and otherwise not asked; the aggregator then returns an `error` row with code `timeout` (message `Shop skipped after repeated timeouts`), which the optimizer records like any timeout, so `shop_status` reports the shop as `error` with those cards in `failed_cards`. Searches already in flight keep the shop. A card the shop was not asked about counts as not covered in its `per_shop_bundles` entry, exactly like a card it failed on. The state lives in one `optimize` call: the next list asks the shop again. Measured on 2026-12-12 with a 92-card Commander list: Manaleak (up to two search pages plus up to six product pages per card, three connections per host) timed out for 86 cards, and because each card waits for its slowest shop the run took 312 s; with the cutoff the same list took 143 s (Manaleak dropped after 36 cards, two of them timeouts). What remains is the throughput of the slowest shops that do answer within 20 s: untap (up to six result pages per card, median 4.8 s per card) and Manaleak until it is dropped (median 12 s). Lowering that floor means either fewer requests per card in those adapters or dropping shops that answer slowly but correctly, which trades coverage for speed (an owner decision).

Tasks are created explicitly; if one raises, or the optimize is cancelled, all siblings are cancelled and awaited before re-raising (`except BaseException` around `asyncio.gather`), so shop requests stop.

### Offer filtering per card

In `_filter_offers` (used by `_search` and the retry pass `_retry`), in order:

1. Name identity. Resolved card: keep offers where `offer_matches(o.card_name, targets)` (normalized equality after stripping shop decorations; `targets` plus the lazily fetched printed names). Unresolved card (only when `resolve_names` was given): `_filter_unresolved(offers, typed)`: offers whose `unresolved_match_kind` is `exact` win; without any exact offer, `shorthand` offers (`Ragavan` for `Ragavan, Nimble Pilferer`) count only when they are all the same card, otherwise (`Jace`) none; token products never match (words `token`, `spielstein`, `jeton`, `gettone`, `ficha`, `zeton`, or a back face from `_TOKEN_BACK_FACES` behind the typed front face).
2. Tournament-illegal printings are dropped (`filters.py` `is_tournament_illegal`): editions matching `Collectors' Edition` / `International Collectors' Edition` (whole-string anchored, so `Commander: ...: Collector's Edition` stays), `30th Anniversary Edition`, containing `world championship deck` or `pro tour collector set`; set codes `CED`, `CEI`, `30A`, `PTC`, `WC97` ... `WC04`, `WCD`; and card names containing `(world championship deck)`. Black-bordered `World Championship Promos` stay eligible. `search_card` and compare still list these printings.
3. `min_condition`: drops offers worse than the limit and offers with condition `?` (rank 6 > any limit).
4. Non-playable products (Art Series, oversized, helper/tip/checklist cards, spindown) are removed inside the aggregator (`filters.filter_playable`) unless `include_non_playable=True`.

The resulting count is the `offers` number of the progress event.

### Allocation (cheapest split)

Ranking of one card's offers (`_offer_score`): price ascending, then exact stock before unknown stock, then condition (`_CONDITION_RANK`: NM 0, EX 1, GD 2, LP 3, PL 4, HP 5, unknown 6), then non-foil before foil.

`_slots(offers, in_stock_only)` turns a card's offers into supply slots (identical offers by `_offer_key` = shop, url, shop_ref, edition, set_code, condition, language, foil, price collapse into one):

| Offer | Slots |
|---|---|
| `stock_exact` and `stock_qty > 0` | primary slot, cap = `stock_qty` |
| `stock_exact` false (shop only says "in stock") | primary slot, cap = `max(stock_qty, 1)`; plus an `overflow` slot with no cap |
| `stock_exact` and `stock_qty == 0` and `in_stock_only` false | `overflow_zero` slot, no cap (last resort) |
| exact stock 0 with `in_stock_only` true | dropped |

Slot order is primary (by score), then overflow, then overflow_zero. `_take` walks the slots until the quantity is met, tracking shared stock per `_offer_key` in a `used` dict; copies of one offer are merged into one `Allocation`. Cards are processed most constrained first (`_constrained_order`: fewest distinct offers, then least total supply) so shared stock (two spellings of one card, or one offer listed for two entries) goes to the card with no alternative, independent of line order. A card can be split over several offers and shops. `CardPick`:

- `allocations` (offer, quantity, `subtotal_czk`), cheapest first; `missing_quantity` = copies no slot could supply; `missing` = nothing allocated at all;
- `chosen` = first allocation's offer, `chosen_total_czk` = sum of subtotals (kept for compatibility);
- `alternatives`: the five best offers of the card by `_offer_score` (after the filters above), whatever was allocated.

Money: all CZK totals are `round(x, 2)` (`_money`); the consolidation budget is not truncated (`_budget_limit` = `baseline * (100 + tolerance) / 100 + 1e-9`).

`cheapest_split_total_czk` is the sum of `chosen_total_czk` and is always filled; `cheapest_split_missing` lists the names of picks with nothing allocated (partially covered picks only show `missing_quantity`).

### Strategy `cheapest`

The allocation above is the result: `picks` = baseline picks, `consolidated_total_czk` = `null`. It minimises the price of each card independently (a greedy split, subject to shared stock), ignores shipping and may fragment the order across many shops.

### Strategy `fewest_shops`

`_build_fewest_shops_picks`, run in a worker thread (`asyncio.to_thread`; CPU bound; a `threading.Event` stops it when the optimize is cancelled).

- Definition: the plan with the fewest distinct shops among plans whose total stays within `tolerance_pct` of the cheapest-split total. Tolerance: `DEFAULT_CONSOLIDATE_TOLERANCE_PCT` = 10, env `CZ_MTG_CONSOLIDATE_TOLERANCE_PCT` (`CONSOLIDATE_TOLERANCE_ENV`); non-integer or `<= 0` values log a warning and fall back to 10. The value is read on every optimize call. `tests/test_optimizer_tolerance.py` pins the default and the fallbacks.
- Algorithm: the shops that have at least one slot become bit positions (`contributing_shops`). For every non-empty subset (bitmask) of at most `MAX_SUBSET_SHOPS` = 12 shops, each card (in constrained order) is allocated from, in order: primary slots of shops in the subset, primary slots of the other shops, overflow slots of shops in the subset, overflow slots of the others. A candidate is rejected as soon as its running total exceeds the budget or it misses more copies than the baseline (`missing > baseline_missing`). Among surviving candidates the minimum of the key `(missing_copies, number_of_distinct_shops_used, total_rounded)` wins; so first fewest missing copies, then fewest shops, then lowest total. The plan never buys fewer copies than the cheapest split.
- More than 12 contributing shops: shops are ranked by the baseline value of the cards they fully cover (`(-value, -covered_cards, cost)`, tie by shop id) and only the best 12 are enumerated; the rest still serve as overflow targets (bit 0).
- Shared stock: only when some offer feeds several entries (`shared`) is the `used` dict kept across cards; otherwise it is reset per card (faster).
- Fallback: if no candidate fits (or there are no contributing shops, or the baseline total is `<= 0`) the baseline picks and total are returned unchanged (`consolidated_total_czk` equals the cheapest split total). A cancelled search returns the baseline too.
- Result: `picks` from the winning mask (alternatives copied from the baseline picks), `consolidated_total_czk` = the winner's rounded total.

### Shop bundles (`per_shop_bundles`)

Strategy independent. For every active shop (`aggregator.shop_ids` filtered by `shops` / `exclude_shops`; shops with zero coverage are included, shops excluded are not) each card is allocated from that shop's **primary** slots only, with stock shared across the cards of that shop. A card counts as covered only if the shop supplies the full quantity (unknown-stock offers count `max(stock_qty, 1)`); otherwise it is in `missing_cards`. `total_czk` sums covered cards; `coverage_pct = covered / max(unique_cards, 1) * 100` rounded to 1 decimal. Sorted by highest coverage, then lowest total.

### Shopping plan

`_build_shopping_plan(picks)`: one `ShoppingLine` per allocation (`quantity`, `name` (the pick's typed name), `edition`, `condition`, `foil`, `language`, `stock_exact`, `unit_price_czk`, `subtotal_czk`, `url`, `unit_price_native`, `currency`), grouped per shop into `ShoppingGroup` (`items_count`, `cards_count`, `subtotal_czk`). Lines: cheapest first, then name. Groups: descending subtotal, then card count, then shop id. Native display: `unit_price_native` is `offer.price_native` only when `offer.currency != "CZK"`, else `null`; `currency` defaults to `"CZK"`; `unit_price_czk` is always the CZK conversion used for all totals.

### `shop_status`

Per card the optimizer inspects each shop's `ShopSearchResult` and keeps the error code of each failing shop per card (the `SearchError.code`: `timeout`, `adapter_error` or `unavailable`). The retry pass (section 4, Pipeline) then replaces it: a card whose retry succeeded no longer counts as failed for that shop, one that failed again counts once with the retry's code. After the run, computed from this final state, for every shop that answered at least once (order of first answer): `status` = `unavailable` if any card's code was `unavailable` (circuit breaker skipped the shop), else `error` if any card failed, else `success`; `failed_cards` = number of failed cards. A shop skipped by the slow-shop cutoff (section 4, Concurrency) has a `timeout` code for every skipped card. Shops not queried (excluded, not in the plan) are absent. Note a shop can be `success` for a card even when all of its offers were filtered out by name; only errors count. Use it to explain why two runs differ.

### Result shape (`DecklistOptimization`, abridged)

```json
{
  "total_cards": 6, "unique_cards": 2, "parser_errors": [],
  "strategy": "cheapest",
  "picks": [{
    "name": "Lightning Bolt", "quantity": 4, "section": "main",
    "allocations": [{"offer": {"shop": "cernyrytir", "card_name": "Lightning Bolt", "price_czk": 50.0, "stock_qty": 3, "stock_exact": true, "url": "...", "...": "..."}, "quantity": 3, "subtotal_czk": 150.0}],
    "missing_quantity": 1, "chosen": {"...": "first allocation's offer"}, "chosen_total_czk": 150.0,
    "alternatives": [], "missing": false
  }],
  "cheapest_split_total_czk": 150.0, "cheapest_split_missing": [],
  "consolidated_total_czk": null,
  "shopping_plan": [{"shop": "cernyrytir", "items_count": 1, "cards_count": 3, "subtotal_czk": 150.0,
    "lines": [{"quantity": 3, "name": "Lightning Bolt", "edition": "X", "condition": "NM", "foil": false, "language": null,
               "stock_exact": true, "unit_price_czk": 50.0, "subtotal_czk": 150.0, "url": "...", "unit_price_native": null, "currency": "CZK"}]}],
  "per_shop_bundles": [{"shop": "cernyrytir", "covered_cards": 1, "missing_cards": ["Counterspell"], "total_czk": 150.0, "coverage_pct": 50.0}],
  "shop_status": [{"shop": "cernyrytir", "status": "success", "failed_cards": 0}]
}
```

The `Offer` model is in `models.py` (`shop`, `card_name`, `edition`, `set_code`, `condition` in `NM|EX|GD|LP|PL|HP|?`, `language`, `foil`, `price_czk`, `price_native`, `currency`, `stock_qty`, `stock_exact`, `url`, `shop_ref`, `fetched_at`). The result models are pydantic classes in `optimizer.py` (`Allocation`, `CardPick`, `ShopBundle`, `ShoppingLine`, `ShoppingGroup`, `ShopRunStatus`, `DecklistOptimization`); they are also the HTTP response model (`response_model=DecklistOptimization`), so a renamed field is an API change. Field documentation in the HTTP contract: shopping plan lines and `shop_status` in `docs/web-search-contract.md` ("Bulk shopping plan lines", "`shop_status` of a bulk result"); all other result fields are documented here and in the models' comments.

## 5. HTTP endpoints for optimizing

Both endpoints take `OptimizeDecklistRequest` (`web/schemas.py`): `decklist` (1 to 100 000 chars), `in_stock_only` (default true), `include_non_playable` (default false), `shops` (list of `ShopId` or null), `exclude_shops`, `strategy` (`cheapest` default | `fewest_shops`), `min_condition`. CSRF and cookie auth apply as for any POST. Rate limit: both share the bucket `optimize` with `CZ_MTG_RATE_OPTIMIZE_PER_MINUTE` (default 3 per client IP per minute, in-memory per process; the separate `check` bucket uses the same limit value); over it a plain `429 {"detail": "Too many requests"}` with `Retry-After`.

### `POST /v1/decklists/optimize`

Order of work in `optimize_decklist`:

1. `quota.bulk_precheck` (401 / 402 `plan_required` / 503 before parsing).
2. `_unique_entries(payload.decklist)`: the unique-card cap (`CZ_MTG_MAX_UNIQUE_CARDS`) is checked here, before the quota gate, exactly as on the check and stream routes: a refusal is a 400 that spends no attempt and takes no run slot.
3. Quota disabled: `run(payload.shops)` directly (`quota.bulk_precheck` already ran `deny_bulk`); no attempt cap, no running guard, no charge.
4. Quota enabled: `_decklist_quota_key` parses the list once (so a total-card-cap `DecklistError` is a 400 before anything is counted), then `quota.gate(kind="decklist", key=..., label=..., run=run, chargeable=lambda _r: True, shops=payload.shops, empty_means_all=True, cards=unique, exclusive=True)`:
   - `reserve(..., attempt=True)`: 401 (anonymous), 402 `plan_required`, `bulk_too_large` (`cards` > plan cap), `shop_locked` reported as `plan_required`, `quota_exceeded` (unless free repeat), 429 `attempts_exceeded`. The attempt is counted here, before any shop is queried.
   - exclusive run slot (`acquire_run`): a second concurrent list of the same subject gets `429 optimize_running` (`Retry-After: 5`) and its attempt is given back.
   - `run(effective_shops)` calls `svc.optimize_decklist`; any exception propagates and nothing is charged.
   - `charge(...)` after a successful run. `chargeable` is always true here: a bulk list is charged on every successful run, even if it found no offers or was empty (single cards, in contrast, are charged only when they returned at least one offer). A free repeat (`reservation.exists`) or a client that is already disconnected is not charged.
   - the response body is the `DecklistOptimization` itself; `charged` / quota are not part of the plain endpoint body.

`run` maps `ValueError` to `DecklistError` (so cap messages reach the caller) but re-raises `pydantic.ValidationError` untouched (generic `400 invalid request`).

### `POST /v1/decklists/optimize/stream`

Same request, same access rules, but the answer is NDJSON (`media_type="application/x-ndjson"`, headers `Cache-Control: no-store`, `X-Accel-Buffering: no`; one compact JSON object per line, `ensure_ascii=False`, built by `_ndjson`). Reverse proxies must not buffer it.

Everything that can be decided before streaming is a normal JSON response, in this order: `bulk_precheck` (401/402/503, which also runs `deny_bulk` when the quota is disabled); `_unique_entries` (400 for caps, also before quota is touched); `quota.reserve(..., attempt=True, cards=unique, shops=..., empty_means_all=True)` (402 `plan_required` / `bulk_too_large` / `quota_exceeded`, 429 `attempts_exceeded`); `quota.acquire_run` (429 `optimize_running`; `running_response` gives the attempt back). 422 comes from request validation.

Events, in order (the web contract's example is in `docs/web-search-contract.md`; this table is the complete field list):

| Event | Fields | When |
|---|---|---|
| `start` | `total` (number of distinct typed names after case-insensitive dedupe, before variant merging), `cards` (those names, list order, first spelling) | first line, as soon as the stream opens |
| `card` | `done`, `total`, `name`, `offers` | after each card's search and filtering; one per typed name (merged variants emit one event each, with the same `offers`); arrive in completion order, not list order; `done` counts up to `total` |
| `result` | `data` (a full `DecklistOptimization`, identical to the non-stream body), `quota` (the `charged`-shaped quota object, or `null` when quota is disabled), `charged` (bool, `false` for free repeats and when quota is disabled) | last line on success |
| `error` | `detail: "search failed"` | the optimize task failed or was cancelled; nothing charged |
| `error` | `code: "quota_exceeded"`, `quota` | budget used up by a parallel request between reserve and charge; nothing charged |
| `error` | `detail: "search temporarily unavailable"` (or whatever `charge` answered other than 402) | quota store failure at charge time |

Example (from `tests/test_web_decklist_stream.py`):

```
{"event":"start","total":2,"cards":["Lightning Bolt","Counterspell"]}
{"event":"card","done":1,"total":2,"name":"Lightning Bolt","offers":1}
{"event":"card","done":2,"total":2,"name":"Counterspell","offers":1}
{"event":"result","data":{"...":"DecklistOptimization"},"quota":{"plan":"free","charged":true,"used":1,"...":"..."},"charged":true}
```

Mechanics (`events()` generator): the optimizer runs as an `asyncio` task; `on_progress` puts `card` dicts into an `asyncio.Queue`; a done-callback puts a `None` sentinel. A failure inside the task is logged by exception type only (the client sees only `search failed`); an exception text such as a `ValidationError` never reaches the stream.

Charging in the stream:

- The attempt (in-memory daily counter) is counted at `reserve`, i.e. at start, and is **not** given back on failure or disconnect (only on the `optimize_running` conflict).
- The unit (database row) is inserted by `quota.charge` just before the `result` event, only on success, inside `anyio.CancelScope(shield=True)` so a cancel between commit and the follow-up count cannot leave an orphan row. If the client is already gone at that point (`quota._disconnected`), the row is refunded and the stream ends silently. If the generator is cancelled or closed after the charge but before `result` was handed out, the `except BaseException` refunds it. A charge that finds the daily budget used up (`402`) is turned into the `error` event with `code`/`quota`.
- A free repeat (same list key today) yields `charged: false`.
- Like the plain endpoint, the stream charges even when no card had offers.

Cancellation and disconnect: the response class is `_SlotReleasingStreamingResponse` (`web/app.py`), which calls `release_slot` (idempotent) in a `finally` around the whole ASGI call. It exists because the `finally` of `events()` never runs when the client disconnects before the generator starts (the slot would then stay taken for `RUN_SLOT_MAX_AGE_S`); whichever of the two runs first releases it. The `finally` of `events()` releases the run slot (`quota.release_run`) and, if the task is still running, cancels it and awaits it; the optimizer's `except BaseException` then cancels all per-card tasks and the `fewest_shops` thread, which cancels the in-flight shop requests. `tests/test_web_decklist_stream.py` covers a client cancel and a raw ASGI `http.disconnect` (both leave `adapter.cancelled == 2` and no `SearchUsage` rows).

One running list per subject: `RunningGuard` in `web/quota.py` (per process, in memory, keyed by the quota subject). A slot older than `RUN_SLOT_MAX_AGE_S` = 900 s counts as stale and may be taken over, so a stuck run cannot lock a user out for longer than 15 minutes. The flip side, accepted as is: a search that is still running after 900 s no longer holds its slot, so the same subject can start a second list. The guard is only used when quota is enabled (`reservation` exists); with `CZ_MTG_QUOTA_ENABLED=false` nothing limits concurrent lists of one user except the rate limit.

Timeouts: the stream and the plain endpoint have no overall deadline. Time is bounded per shop request (`PER_SHOP_TIMEOUT_S` 20 s hard, up to `TRIAL_WAIT_S` + `PER_SHOP_TIMEOUT_S` (about 40 s) for a shop in half-open state whose trial must be waited for, adapters' `SOFT_DEADLINE_S` 10 s soft), by the 45 s name resolution step and by the run-slot age of 900 s. A 92-card list therefore legitimately runs for minutes (section 8); reverse proxies need a matching read timeout. Not verified: `docs/production.md` does not state a proxy timeout for this endpoint; check the deployed proxy config.

### Which doc holds what

- HTTP status codes, quota object shapes, rate-limit and attempts denials, `check` response semantics, stream event examples, shopping line fields and `shop_status`: `docs/web-search-contract.md` ("Bulk shopping plan lines", "Request limits", "Daily search quota", "`shop_status` of a bulk result").
- Everything about how these are produced, the parser grammar, result fields (`picks`, `allocations`, `per_shop_bundles`, ...), algorithms and constants: this document.
- Tiers, plan caps (`bulk_max_cards`), env vars of the quota: `docs/billing.md`.

## 6. Failure behaviour summary

| Situation | Check | Optimize / stream |
|---|---|---|
| Scryfall collection request fails | all names `ok` unverified (`card` = typed name), backoff 45 s; never 502 | names resolved from cache and finished batches only, rest searched as typed; backoff 45 s |
| Scryfall fails in the suggestion path | names `ok` unverified; backoff 45 s | not used (shorthand guesses silently skipped) |
| Scryfall backing off | names cached on disk (`exact_cached`) are verified `ok`; the rest `ok` unverified; no Scryfall request | no Scryfall requests; cached cards still resolve |
| Name unknown to Scryfall | `unknown` (or suggestion) | searched as typed, only offers that plainly carry the name |
| Token-only name | never `ok`; suggestion or `unknown` | not resolved; shorthand guess if unambiguous, else typed-name filter that drops token products |
| One shop fails or is skipped by the breaker | n/a | the shop is asked once more after the first pass when it answered for other cards (not for `timeout`); if it still fails: `shop_status` entry, offers of other shops still used |
| All shops fail for a card | n/a | each shop that answered for other cards is asked once more; if all still fail the card is `missing` |
| Optimizer raises | n/a | non-stream: 4xx/5xx by exception type; stream: `error` event `search failed`, nothing charged |

## Gotchas

- Outage scenario (why the retry pass and the breaker's waiting, late-success and local-outage rules exist): our own outbound network was unreachable for about 20 s, every shop and Scryfall request raised a connect timeout, and the breakers of all selected shops opened during one list search. Requests still in flight succeeded right after, but their results were ignored while open; the same list searched again later found nothing, because the first card became the half-open trial at every shop and every other card searched while it was in flight was skipped as `unavailable` (the whole list finished within that one request). Now such connect failures do not count when no shop answered (several shops), a late success closes the breaker, concurrent cards wait for the trial, and the cards that failed are searched once more.
- A name of 121 to 300 characters passes the line cap (300) but is rejected by the parser as `line N: name too long` (in `unparsed` for the check, `parser_errors` for optimize and stream); the other items of the list are searched normally. Not verified: how the web client presents `unparsed` before searching (private repo).
- The parser, the check, the unique-card cap and the optimizer each parse the list again (`unique_decklist_entries`, `_decklist_quota_key`, `parse_decklist` in the optimizer); all must keep agreeing on dedupe (`name.lower()`) and on the quota key (`normalize_name`, not merged per name).
- The unique-card cap is enforced before `reserve` on all three routes (`_unique_entries`); `run` of the plain route and `optimize_decklist` check it again, harmlessly.
- Bulk lists are charged on every successful run, even when no offers were found (accepted behaviour); single-card searches are charged only when they returned at least one offer. The `quota.py` docstring now says so.
- The check route calls `scryfall.exact_many` and `scryfall.resolve` itself, but wraps them: it looks at the service backoff first, treats Scryfall errors as "unverified" and starts the backoff on a failure, so (unlike a card search) a failing Scryfall gives all-`ok` answers, which a client may misread as verified.
- `DecklistCheckEntry.status == "ok"` can mean "not verified" (budget spent, Scryfall failing, name past the 25-name fallback budget, collection miss outside the budget). `card` equals the typed name in those cases, which is the only visible hint.
- `fewest_shops` minimises missing copies first, then shops, then price (the `_build_fewest_shops_picks` docstring states the key). It also needs `baseline_total > 0`; an all-missing list returns the baseline, and with more than 12 contributing shops the baseline is also returned when no enumerated subset fits.
- `shop_status` lists every shop that answered at least once, including shops that errored (status `error` or `unavailable`).
- `shopping_plan[].lines[].name` is the typed name of the first spelling, not the shop's listing name (`offer.card_name` is on `picks[].allocations[].offer`).
- `CardPick.section` is informational: commander, sideboard and maybeboard cards are bought like main-deck cards.
- Sorting and tie-breaking use plain floats for prices; totals are rounded only for output, with the budget computed from the rounded baseline.
- `RunningGuard`, the attempts counter and the rate limiter are per process. Several worker processes multiply the effective limits (`docs/production.md` describes a single `uvicorn` process).
- The `MAX_CONCURRENT_CARDS` comment in `optimizer.py` now says the requests in flight are six times the number of enabled shops (15 by default); that is why per-shop pacing exists in `http_client.py` (`EXPLORATORY-TESTING-3.md` R3-12).

## 7. Documentation consistency

The first version of this document listed five discrepancies with `README.md`, `docs/web-search-contract.md` and code comments. They are fixed: the bulk history label is `Seznam: N karet, M kusů` everywhere, the README names `CZ_MTG_RATE_OPTIMIZE_PER_MINUTE` as the limit of `/optimize`, `/optimize/stream` and `/check`, the optimizer runs up to `MAX_CONCURRENT_CARDS` cards at once (README "How it works"), the `quota.py` docstring and the contract say that a bulk list is charged on every successful run, and the `_build_fewest_shops_picks` docstring names the comparison key and both fallback cases. Remaining mismatch to know about: the web client keeps its own copy of some list parsing for the check UI (private repo).

## 8. Performance notes

Where time goes:

- Each card search waits for its slowest shop. The hard cap is `PER_SHOP_TIMEOUT_S` = 20 s (up to `TRIAL_WAIT_S` + `PER_SHOP_TIMEOUT_S`, about 40 s, for a shop in half-open state whose trial must be waited for); adapters with several requests per card (page-by-page results, per-product detail fetches) stop starting new requests after `adapters/base.py` `SOFT_DEADLINE_S` = 10 s (`Deadline`) and return what they have (partial result, cached only 60 s). Without that, a timed-out shop lost everything it had already fetched.
- The 6-card window (`MAX_CONCURRENT_CARDS`) times the per-host concurrency limit and the per-shop pacing in `http_client.py` (`host_slot`, `_pace`) bound the request rate; a shop that is slow per request (QA: one shop at about 5 s per result page, 3 connections) dominates the run.
- Cached shop results (10 minutes) make a repeat of the same list fast; finished cards survive an interrupted run for that long.
- Name resolution is one collection request per 75 names plus bounded per-name lookups, a few seconds at most for a cold cache; printed-name lookups run alongside the shop searches.
- `fewest_shops` costs at most `2^12 - 1` subset evaluations in a worker thread, after all searches have finished; it does not delay progress events.

Measurements from the QA rounds (`EXPLORATORY-TESTING-3.md`, 2026-12-07/08, live shops, one machine; they are measurements, not guarantees, and depend on the shops' state that day):

| Run | Result |
|---|---|
| 1 card (`Counterspell`), cold | 17 s (slowest shop 17.3 s; others under 2.7 s) |
| 16 distinct cards (42 pieces), before the soft deadline fix | about 65 s, two shops answered for only part of the cards |
| 26 distinct cards (Modern, 71 pieces) | 79 s cold, 40 s with warm cache |
| 92 distinct cards (Commander, 104 pieces), before the fixes | 318 s; first card finished after 23 s; four shops dropped out partway (rate limiting and timeouts) |
| Same Commander list after per-shop pacing, `Retry-After` handling, 10 s soft deadline and a burst-tolerant circuit breaker | 248 s; those four shops no longer tripped the breaker |
| Same list with `CZ_MTG_OPTIMIZE_CONCURRENCY=10` | 186 s, but the slowest shop missed 64 cards and the plan was 1 470 CZK dearer; the default stayed 6 |

Measured 2026-12-12 (one live run each, 92-card Commander list, 15 default shops, Play-in already disabled, Magic Store unreachable from the test machine): 312 s without the slow-shop cutoff (Manaleak timed out for 86 cards), 143 s with it; the remaining time is the throughput of untap (median 4.8 s per card) and of Manaleak until the cutoff. The measuring script wrapped each adapter's `search` with a timer; it is not in the repository. Earlier timings after commit bb5b68a were not re-measured; a new measurement needs a live run (`tests/test_optimizer.py` `test_optimizer_handles_full_commander_deck_live` is the `live`-marked regression test, and the QA harness lives next to `EXPLORATORY-TESTING-3.md` in `qa-round3/`). The QA notes name a further speed-up idea (a per-shop queue instead of card windows, or a faster query for the slowest shop) that is not implemented.

## Changing this safely

Parser (new quantity or tag syntax, new section keyword):
- Edit `decklist.py` (`_LINE_RE`, `_TAG_RE`, `_split_items`, `_SECTION_KEYWORDS`; the name-length rule uses `models.MAX_NAME_LENGTH`). Add cases to `tests/test_decklist_parser.py` (grammar) and, for anything touching regexes or whitespace, `tests/test_decklist_names_security.py` (timing); the name-length cases are in `tests/test_review_web.py`. Update the grammar notes in `README.md` ("Decklist syntax") and `docs/web-search-contract.md` ("Request limits"). Mind that the quota key (`web/app.py` `_decklist_quota_key`) is derived from parsed entries: changing how a line parses changes which lists count as "the same list" today. The web client has its own copy of some parsing for the check UI (private repo; keep them aligned, QA item R3-3).

Caps and limits:
- Total pieces: `MAX_TOTAL_CARDS` in `decklist.py`; line length: `MAX_LINE_LENGTH`; unique cards: `DEFAULT_MAX_UNIQUE_CARDS` / `CZ_MTG_MAX_UNIQUE_CARDS` in `optimizer.py` (tests: `tests/test_optimizer_limits.py`); plan cap: `web/plans.py` `bulk_max_cards` (quota ticket). Update the README configuration table.

Name check behaviour:
- Constants and flow live in `web/app.py` (`CHECK_*`, `check_decklist`) and `service.py` (`suggest_game_card`, `_suggestion_candidates`, `is_plausible_suggestion`). Tests: `tests/test_web_decklist_check.py` (stubs Scryfall HTTP via `httpx` mocks; `env_for`, `collection`, `card` helpers). Keep the contract text in `docs/web-search-contract.md` and the README paragraph on `POST /v1/decklists/check` in step.

Name resolution in bulk and offer filtering:
- `service.py` `_resolve_decklist_names`, `_resolved_names`, `_shorthand_names`; `name_match.py` (`offer_matches`, `unresolved_match_kind`); `optimizer.py` `_filter_unresolved`, `_merge_same_card`. Tests: `tests/test_optimizer_allocation.py` (resolver and backoff cases), `tests/test_optimizer_unresolved_and_status.py`, `tests/test_optimizer_merge_and_native.py`, `tests/test_name_match.py`.

Allocation, strategies, result fields:
- `optimizer.py` (`_slots`, `_take`, `_constrained_order`, `_build_fewest_shops_picks`, `_build_shop_bundles`, `_build_shopping_plan`). Tests: `tests/test_optimizer.py` (basic plans, strategy defaults), `tests/test_optimizer_allocation.py` (stock, overflow, shared stock, min condition, subset cap), `tests/test_optimizer_tolerance.py`. A new result field must be added to the pydantic models (they are the API schema), to `docs/web-search-contract.md` if it is public, to the MCP tool docstring in `server.py` `optimize_decklist`, and to the web client (private repo). Excluding another printing type: `filters.py` `_ILLEGAL_EDITION_FULL` / `_ILLEGAL_EDITION_PARTS` / `_ILLEGAL_SET_CODES` with tests in `tests/test_filters.py`.
- Concurrency default: `MAX_CONCURRENT_CARDS` / `CZ_MTG_OPTIMIZE_CONCURRENCY`; changing it changes shop load and which shops hit rate limits (see section 8); re-measure on live shops first.

Streaming and charging:
- `web/app.py` `optimize_decklist_stream` and `web/quota.py` (`reserve`, `charge`, `RunningGuard`). Tests: `tests/test_web_decklist_stream.py` (events, denials before streaming, error event, both disconnect paths, quota race, history label, `min_condition`, no-quota mode). Any new event type or field must be added to `docs/web-search-contract.md` and to the table in section 5 here, and the web client (private repo) must tolerate unknown event types before the backend starts sending them. Keep the refund-on-disconnect logic (shielded charge, refund in `except BaseException`) intact: it is what guarantees a lost client is never charged.
