# Web card search contract

The web comparison endpoint returns the cards and the outcome of each shop
request together. A shop result is scoped to that single request; it is not
read from the shared `list_shops` last-call snapshot.

## Search result

`GET /v1/cards/compare` returns:

```json
{
  "query": {
    "name": "Lightning Bolt",
    "edition": null,
    "in_stock_only": true,
    "include_non_playable": false
  },
  "status": "partial",
  "offers": [],
  "shops": [
    {
      "shop": "najada",
      "status": "success",
      "offer_count": 0,
      "duration_ms": 18,
      "error": null
    },
    {
      "shop": "blacklotus",
      "status": "error",
      "offer_count": 0,
      "duration_ms": 20001,
      "error": {"code": "timeout", "message": "Shop request timed out"}
    }
  ],
  "duration_ms": 20004
}
```

The top-level `status` is one of:

- `success`: at least one offer, every queried shop succeeded.
- `partial`: some queried shops failed and some succeeded.
- `no_results`: every queried shop succeeded but produced no visible offers.
- `failed`: every queried shop failed (also when every selected shop was skipped).

A shop the circuit breaker skipped is listed with error code `unavailable`
but does not count as queried, so it never turns `success` into `partial`.
- `no_shops`: no configured shops were selected (including explicit `shops=[]`).

Per-shop `status` is `success` or `error`; `offer_count` counts offers that
remain after the default non-playable-card filter and the exact-name filter
(see below), so a shop whose offers were all filtered out is `success` with
`offer_count` 0. `duration_ms` measures that
shop's request including cache lookup. Error codes are stable public categories
(`timeout`: the shop did not answer in time, `adapter_error`: the request
failed or was held back after the shop asked us to slow down, or `unavailable`:
the shop's circuit breaker is open and it was not contacted); public messages are generic and must not expose
exception detail, credentials, tracebacks, or upstream URLs.

## Cross-site requests

`GET /v1/cards/compare` and `GET /v1/cards/search` answer `403 {"detail":
"cross-site request"}` when `Sec-Fetch-Site` is present and is neither
`same-origin` nor `none`. Such a request costs no quota and queries no shop.
Clients that send no such header are served.

## Selection behavior

- Omitted `shops` / `shops=None` selects every currently configured adapter.
- An explicit empty `shops=[]` selects no adapters. This prevents an accidental
  all-shop request when a UI has zero shops selected.
- A nonempty `shops` list is an allow-list; `exclude_shops` is applied after it.
- The legacy service `search_card` / `Aggregator.search` keeps its historical
  behavior where an empty list is treated like no allow-list (all configured
  adapters). The new status-bearing `compare_card` / `search_with_status` uses
  the safer explicit-empty behavior above.
- `name` is trimmed, must contain a non-whitespace character, and is limited to
  120 characters (`models.MAX_NAME_LENGTH`, also reported as
  `search.max_name_length` by `GET /v1/config`). `edition` is trimmed and
  limited to 120 characters; blank edition is treated as omitted. A `name`
  (or `edition`) over 120 characters is rejected with 422 by the HTTP layer
  before any shop request, on every card route (`/v1/cards/search`, `compare`,
  `lookup`, `prints`, `autocomplete`).
- Unknown shop ids in `shops` are rejected with 422; clients should only send
  ids from the catalog. A known id whose adapter is not enabled (for example
  from an old shared link) is accepted and ignored: when no enabled shop is
  left the compare status is `no_shops`.

## Static shop catalog

`GET /v1/shops/catalog` returns one entry per supported shop id with
`shop`, `label`, ISO `country`, ISO `currency`, `home_url`, `enabled`, and `notice`.
`notice` is `"long_term_unavailable"` for a shop that is paused for a long time
(currently `bazaarofmagic`, `magicstore`, `axionnow` and `threeforone`) while it is not enabled, otherwise
`null`; an operator who enables the shop gets `null`. Clients may show such a
shop greyed out instead of hiding it. Disabled shops without a notice (for
example `spellenwinkel`, which has no Magic singles) can be hidden.
Shops added in code before their catalog metadata appear with `label` set to
the shop id, `country` `EU`, `currency` `EUR` and an empty `home_url`;
clients must tolerate unknown ISO country codes.
`enabled` reflects whether the adapter is configured at startup, including
credential-gated or environment-disabled adapters. It is not a health signal;
query health belongs in each compare result.

## Exact-name filtering

Shops search by substring or fuzzy match, so compare (and `search_card`) look
the requested `name` up on Scryfall (exact match, then a fuzzy match when
there is no exact one, both inside one 5 s budget, concurrently with the
shop searches). When it is an exact card name, only offers whose
`card_name` equals that card are returned; shop decorations are ignored:
`(...)` / `[...]` groups anywhere and a trailing ` - ...` or ` | ...` tail
(`Tundra (GD)` and `Tundra - Promo Pack` match `Tundra`, `Tundra Wolves` and
`Zootopia - Tundratown` do not). Names are compared case-, diacritic- and
whitespace-insensitively, with `/` and `//` treated alike. Accepted names are
the canonical name, the front-face name for the layouts listed below, and the
card's printed names in other languages (at most 3 Scryfall result pages,
8 s). A shop emptied by the filter stays `success` with `offer_count` 0; the
top-level `status` becomes `no_results` when nothing is left. If the name is
not an exact card name (partial, misspelt), is a token or other non-game
object, or Scryfall fails (including its backoff), only offers that plainly
carry the typed name are kept (same rule as the bulk search: name or front
face equal to the typed name with decorations and punctuation ignored, or
legend shorthand `Ragavan` for `Ragavan, Nimble Pilferer` when no offer is
equal; token products never), with `offer_count` and `status` recomputed as
above. `lightning` returns only offers named `Lightning`, not `Chain Lightning`;
an exact name Scryfall failed to resolve still returns its own offers. If only
the printed-names lookup fails, English names are used (the failure is
remembered for 5 minutes and answered with an empty set meanwhile). `query.name` is unchanged.

## Edition filtering

`edition` is not sent to the shops: their edition texts differ for the same
set, so compare searches without it (sharing the shop cache with plain
searches) and then keeps matching offers, recomputing per-shop `offer_count`
and the overall `status` exactly like the name filter (`no_results` when
nothing is left). Matching is case- and accent-insensitive on words:
`&` = `and`, punctuation and apostrophes are spaces, `first`..`tenth` =
`1st`..`10th`, `3th` = `3rd`, `Revised` = `3rd`, and the words `edition`,
`the`, `magic`, `mtg` are ignored. An offer matches when the requested words
are a contiguous run of its edition words, or its `set_code` equals the
requested text or the code of a printing of the resolved card whose set name
equals the requested edition (Scryfall printings, cached, 3 s limit; on
failure or an unresolved card only the words are compared). So `Revised
Edition` matches `Revised`, `Revised - 3th Edition`, `3rd Edition` and set code
`3ED`, not `Fourth Edition` or `Unlimited Edition`; `Strixhaven Mystical
Archive` matches `Strixhaven: Mystical Archive`; `Commander Legends` does not
match `Commander 2021`. Offer editions are also normalized on every offer:
´ ’ ‘ ` become `'` and a trailing ` Extras` becomes `: Extras`. The filter checks names only, so a card of another
game with an identical name is not detected.

## Multi-face card names

Autocomplete returns full `Front // Back` names, but most shops list
transforming and modal double-faced cards (and adventures, flip cards,
reversible cards, double-faced tokens) under the front-face name only, while
split and aftermath cards are listed under the full name. When the requested
`name` contains ` // `, compare looks the card up on Scryfall (exact match,
5 s timeout) and, if its layout is one of `transform`, `modal_dfc`,
`double_faced_token`, `reversible_card`, `flip` or `adventure`, queries every
shop with both the full name and the front-face name. Offers are merged and
de-duplicated (same shop, url, shop_ref, edition, set_code, condition,
language, foil and price). Split/aftermath layouts, unknown cards and any
Scryfall failure use the single query with the name as sent; plain names get no
extra query (their exact lookup only feeds the name filter above).

Each shop still has exactly one `shops[]` row: `offer_count` is the merged
count, `duration_ms` the slowest sub-query, and `status` is `error` only if
every sub-query for that shop failed. `query.name` echoes what the client sent.

## Card-name autocomplete

`GET /v1/cards/autocomplete?q=<partial name>` returns

```json
{"suggestions": ["Lightning Bolt", "Lightning Axe"]}
```

with at most 10 English card names from Scryfall's autocomplete (double-faced
and split cards use their full `Front // Back` name). `q` must be 2–120
characters (otherwise 422); a query that is shorter than 2 characters after
trimming returns an empty list without calling Scryfall. Upstream failures
return 502 `{"detail": "Autocomplete unavailable"}` without upstream detail.
Results are not cached server-side. The endpoint shares the `search`
rate-limit bucket with compare, search and lookup, so clients should debounce
keystrokes and cache suggestions locally.

## Card lookup

`GET /v1/cards/lookup?name=<name>&exact=<bool>` returns the card info or
`null`. `name` must be 1-120 characters (otherwise 422). A Scryfall error or
timeout answers `502 {"detail": "Lookup unavailable"}` without upstream
detail and starts the backoff. During the backoff a name cached on disk is
still answered; any other name gets the 502. The endpoint shares the `search` rate-limit bucket.

## Card images

`POST /v1/cards/images` with body `{"names": ["Lightning Bolt", "Sol Ring"]}`
returns one image address per card, for showing a whole list at once:

```json
{"images": [
  {"name": "Lightning Bolt", "card": "Lightning Bolt",
   "image_url": "https://cards.scryfall.io/normal/...jpg"}
]}
```

`names` holds 1-100 names of 1-120 characters each, counted after trimming
(otherwise 422). Duplicates that differ only in case are collapsed. `images`
keeps the request order; `name` is the first spelling asked (trimmed), `card`
the name shops list the card under, and the image of a double-faced card is its
front face. Only exact names are matched (case-insensitive): a name that is
unknown, is a token or other non-game object, or has no image is left out, and
`images` may be empty. The name of one face (`Delver of Secrets`) finds the
card just as the full `A // B` name does.

No login and no quota: nothing is reserved or charged. While Scryfall is backing
off, or when it fails or takes too long, the answer is still `200` with what the
disk cache has. A caller with a session cookie sends `X-CSRF-Token` as for
other POSTs. The endpoint has its own rate-limit bucket `images`
(`CZ_MTG_RATE_IMAGES_PER_MINUTE`, default 30).

## Card printings

`GET /v1/cards/prints?name=<exact card name>` returns the paper printings of a
card from Scryfall, one entry per set, newest release first:

```json
{"prints": [
  {"set_code": "2X2", "set_name": "Double Masters 2022", "collector_number": "117",
   "released_at": "2022-07-08",
   "image_url": "https://cards.scryfall.io/normal/...jpg",
   "thumb_url": "https://cards.scryfall.io/small/...jpg"}
]}
```

`set_code` is upper-case. `image_url` / `thumb_url` are Scryfall's `normal` /
`small` images (the front face for double-faced cards) and may be `null`, as
may `released_at` and `collector_number`. When a set has several printings the
one with the lowest collector number (the regular printing) is kept. `name` must be 1-120 characters (otherwise
422); a blank name returns `{"prints": []}` without calling Scryfall, as does a
card Scryfall does not know. Upstream failures or timeouts return 502
`{"detail": "Prints unavailable"}` without upstream detail. Non-empty results are cached on disk for 7 days; an empty result is not
written to disk (it is remembered in memory for an hour), and failures are
never cached. The
endpoint is not quota-charged and shares the `search` rate-limit bucket.

## Public config

`GET /v1/config` returns feature availability, never secrets: `beta` (boolean,
true exactly when `CZ_MTG_BETA_FREE_PREMIUM` is on; the web shows an "open beta"
bar from it), `auth`, `feedback`, `billing` and `search`
(`free`, `quota_enabled`, `max_name_length`).

## Exchange rate and language

`GET /v1/fx` returns `{"eur_czk": <CZK per 1 EUR>}` from the Czech National Bank,
or `null` when no real rate is known; a client then stays in CZK. Converted
prices are for display only: ordering and the cheapest offer use `price_czk`.

Endpoints that send a mail or send the browser back to the site take an optional
`?lang=en` (sign-up, verification resend, forgotten password, checkout, portal,
Google sign-in start). English links lead to `/en/...`; the mailed ones are
`/en/auth.html?action=verify&token=...` and `/en/auth.html?action=reset&token=...`.
The default is Czech with the links `/verify?token=...` and `/reset?token=...`.

## Saved lists

A signed-in user with a verified e-mail can save card lists (the same text the
bulk search takes) under a name, up to 20 per account. Nothing is searched or
watched in the background; the web opens a list and searches it again.

All routes need a session: no session answers `401 {"detail": "authentication
required"}`; an unverified e-mail answers `403 {"detail": "email not verified",
"code": "email_unverified"}`. `POST`, `PATCH` and `DELETE` need the CSRF header
like every write. Responses are `no-store`.

- `GET /v1/lists` -> `200 {"lists": [{"id", "name", "cards", "pieces",
  "updated_at"}], "max_lists": 20}`, most recently updated first.
- `POST /v1/lists` with `{"name", "text"}` -> `201 {"id", "name", "text",
  "cards", "pieces", "created_at", "updated_at"}`. `409 {"detail":
  "list_limit"}` when the user already has 20.
- `GET /v1/lists/{id}` -> `200` with the same full item.
- `PATCH /v1/lists/{id}` with `name` and/or `text` (at least one) -> `200` with
  the full item; `updated_at` is bumped.
- `DELETE /v1/lists/{id}` -> `204`.

A missing list and a list of another user both answer `404 {"detail": "not
found"}`. Field validation answers `422` with the API's sanitized body
(`{"detail": [{"loc", "msg", "type"}]}`, no `input`): `name` is stripped and
must have 1 to 80 characters without control characters (C0, DEL, bidi
embedding/override/isolate); `text` 1 to 100000 characters without NUL. After
that the text is parsed: no card found answers `422 {"detail": "no_cards"}`;
over the parser's total-card cap `422 {"detail": "too_many_cards"}`; more
distinct cards than the bulk search accepts (100 by default) `422 {"detail":
"too_many_unique_cards"}` (limits of the user's plan are only checked when the
list is searched). `POST` and `PATCH` are rate limited per client address
(10 per minute by default, `429` with `Retry-After`). `cards` is the number of distinct cards (names equal
ignoring case merge, as in the bulk search) and `pieces` the total quantity;
lines the parser cannot read do not prevent saving. `text` is stored exactly as
sent. Timestamps are ISO 8601 with `Z`, with microseconds when non-zero, like the rest of the API's stored timestamps (the account export uses the same text). Writes are serialized per user inside the single web process, so the limit of 20 holds under concurrent requests. The account export lists them as
`saved_lists` (`name`, `text`, `created_at`, `updated_at`).

## Bulk shopping plan lines

Each line of `shopping_plan[].lines[]` (`POST /v1/decklists/optimize` and the
`result` event of `.../optimize/stream`) carries `quantity`, `name`, `edition`,
`condition`, `foil`, `language`, `stock_exact`, `unit_price_czk`, `subtotal_czk`,
`url` and, for foreign shops, the shop's own price:

- `currency`: ISO code of the offer (`"CZK"`, `"EUR"`, `"GBP"`, `"PLN"`, `"DKK"`).
  Default `"CZK"`.
- `unit_price_native`: the unit price in `currency` as the shop shows it
  (`2.5` with `currency: "EUR"` next to `unit_price_czk: 61`). `null` for CZK offers.

Typed names that resolve to the same Scryfall card (`Delver of Secrets // Insectile
Aberration` and `Delver of Secrets`, `Fire // Ice` and `Fire/Ice`) are one pick with
the summed quantity under the first typed name, and `unique_cards` counts the merged
cards. The stream still reports one `card` progress event per originally listed name
(the `start` event's `cards`), so `done` reaches `total`.

## Request limits

The `decklist` field of `POST /v1/decklists/optimize`, `.../optimize/stream` and
`.../check` may be at most 100,000 characters; longer bodies answer `422`.
The three decklist endpoints answer the list-independent denials (`401`
anonymous, `402 plan_required`) before the list is parsed, so a rejected caller
never costs parser time. After whitespace is collapsed, a line longer than 300
characters is not parsed; it is reported as `line N: line too long` in
`unparsed` / `errors`. An item whose card name is longer than 120 characters
is reported as `line N: name too long` (in `unparsed` for check,
`parser_errors` for optimize); it never fails the rest of the list.

Decklist syntax notes: Arena exports start with an `About` section (`About` /
`Name <deck name>`); every line up to the next section header is ignored (not a
card, not an error). A `Companion` section is bought like the sideboard.
Section headers are case-insensitive with an optional trailing colon. Trailing
tags of Archidekt / Moxfield exports are stripped before matching, repeatedly:
`[Category]`, `^Tag,#hex^` and whitespace-preceded `#word` / `#!word`, also
after the set / collector number / `*F*` chunk (`1x Counterspell [Interaction]
^Have,#37d67a^`, `2 Brainstorm #!Cantrip`).

A `ValueError` raised outside decklist parsing answers `400 {"detail": "invalid
request"}`; only decklist errors (card cap, unique-card cap) return their text.
`POST /v1/auth/verify/request` sends at most one mail per 120 seconds and 5 per
rolling 24 hours per user; a throttled call answers `202 {"sent": true}` like a
successful one but issues no token and sends no mail.

## Daily search quota

See [`billing.md`](billing.md) for tiers and configuration (search history is
deleted after 90 days). When quota is
enabled (`GET /v1/config` -> `search.quota_enabled: true`):

- `GET /v1/cards/compare` adds a `quota` object (always present; `null` when
  quota is disabled):

  ```json
  "quota": {"plan": "free", "authenticated": true, "email_verified": true,
            "limit": 10, "used": 2, "remaining": 8,
            "resets_at": "2026-12-01T23:00:00Z", "charged": true,
            "shops": ["cernyrytir", "rishada", "mtgspot"]}
  ```

  `charged` is `false` for a free repeat (same card, same quota day) and for
  results that were not charged. `plan` is `anonymous` (no login or unverified
  email), `free` or `premium`; `email_verified` is `null` when not
  authenticated; `resets_at` is the next local midnight in UTC; `shops` lists
  the caller's allowed shop ids (`null` = all). Shop access: compare, search
  and bulk search search only (requested shops, or all) intersected with
  `shops`; locked shops are dropped silently. `shops` given, non-empty and
  entirely locked answers `402 {"detail": "shop not available on this plan",
  "code": "plan_required", "quota": {...}}` without searching or charging.
- A search is charged only when it returned at least one offer (card searches; a bulk
  list is charged on every successful run, even when no card had an offer,
  see below). Repeating a
  card the same day with other parameters (edition, stock toggle, shops) is
  free, and `Front // Back` equals `Front`. A request the client aborted
  (disconnected) before the server charged it is not charged (best effort).
- When the allowance is used up, compare and `GET /v1/cards/search` answer
  `402` without contacting any shop:

  ```json
  {"detail": "daily search limit reached", "code": "quota_exceeded",
   "quota": {"plan": "anonymous", "authenticated": false, "email_verified": null,
             "limit": 2, "used": 2, "remaining": 0, "resets_at": "2026-12-01T23:00:00Z",
             "shops": ["cernyrytir"]}}
  ```

  (the 402 `quota` has no `charged`). The legacy `/v1/cards/search` list body
  has no `quota` field.
- Attempts cap: every card search (`/v1/cards/compare`, `/v1/cards/search`)
  and bulk search (`/v1/decklists/optimize`, `/optimize/stream`) counts one
  attempt per quota subject and quota day before any shop is queried, charged
  or not (free repeats and searches without offers included;
  `/v1/decklists/check` does not count). Over `CZ_MTG_QUOTA_ANON_ATTEMPTS_PER_DAY`
  (anonymous, default 20) or `CZ_MTG_QUOTA_ATTEMPTS_PER_DAY` (default 300):

  ```json
  {"detail": "too many searches today", "code": "attempts_exceeded"}
  ```

  with status `429` and `Retry-After` = seconds until `resets_at`. A `402`
  (plan, card cap, charged limit) is checked first and wins. In memory per
  process; off when the quota is disabled.
- One running bulk search per quota subject across `/v1/decklists/optimize` and
  `/optimize/stream`; a second concurrent one answers `429`
  `{"detail": "a list search is already running", "code": "optimize_running"}`
  with `Retry-After: 5`. The slot is freed when the search finishes, fails or
  the client disconnects, including a disconnect before the stream starts
  (a slot not freed is released by a 900 s timeout). Like the attempts denial it is a plain JSON response
  sent before any stream starts.
- At most 3 bulk searches run at once in the process. A further one answers
  `429 {"detail": "too many list searches are running"}` with `Retry-After: 15`
  and no `code`; the attempt is not counted.
- `POST /v1/decklists/optimize` (bulk search): `401` without login,
  `402 {"detail": "plan required", "code": "plan_required", "quota": {...}}`
  on plans with no bulk searches, `402 {"detail": "bulk search too large for
  this plan", "code": "bulk_too_large", "max_cards": N, "quota": {...}}` when
  the list has more distinct card names than the plan allows (checked after
  parsing, before the daily limit; the unique-card cap `400` is likewise
  checked before the quota gate on the plain, stream and check routes), `402` with `code: "quota_exceeded"` when
  used up (`quota` is the unified daily counter shared with card searches).
  One bulk search costs one unit of the same `daily_searches` budget, charged on
  every successful run even when no card had an offer; one unit is one
  distinct card list (names and quantities); other strategy/shops on the same
  list is free. The list accepts several
  items per line (`;`, or `,` followed by whitespace and a digit), quantities
  `5`, `5x`, `5 x`, `5×`, `5ks`, `5 ks`, `5krát`, `5 krát` (case-insensitive)
  and items without a quantity (count 1); `Jace, the Mind Sculptor` and
  `Borrowing 100,000 Arrows` stay single names.
- `POST /v1/decklists/optimize/stream`: same body, auth, CSRF, rate-limit
  bucket (`optimize`) and quota rules as `/v1/decklists/optimize`, but the
  answer is a progress stream. Every pre-run denial (`400` parse error or unique-card cap, `401`,
  `402` `plan_required` / `bulk_too_large` / `quota_exceeded`, `422`, `503`)
  is a normal JSON response sent before any stream starts, identical to the
  non-stream endpoint. On success: `200`, `Content-Type: application/x-ndjson`,
  `Cache-Control: no-store`, `X-Accel-Buffering: no`, one JSON object per line:

  ```json
  {"event":"start","total":2,"cards":["Lightning Bolt","Counterspell"]}
  {"event":"card","done":1,"total":2,"name":"Lightning Bolt","offers":7}
  {"event":"card","done":2,"total":2,"name":"Counterspell","offers":3}
  {"event":"result","data":{...DecklistOptimization...},"quota":{...},"charged":true}
  ```

  `card` events arrive in completion order (not list order). `result.data` is
  the same body as the non-stream endpoint, including `shop_status` (below); `quota` has the `charged` shape of
  `/v1/cards/compare` (`null` when the quota is disabled). The usage is
  charged just before `result`; a repeat of the same list is free
  (`charged: false`). Failures end the stream with a final line instead of
  `result`: `{"event":"error","detail":"search failed"}` (optimizer failure,
  nothing charged), `{"event":"error","code":"quota_exceeded","quota":{...}}`
  (budget used up by a parallel request while this one ran, nothing charged)
  or `{"event":"error","detail":"search temporarily unavailable"}` (quota store
  failure). If the client disconnects, the in-flight shop searches are
  cancelled and nothing is charged. Read it with `fetch` and a
  `ReadableStream` (not `EventSource`: it is a POST with `X-CSRF-Token`).
  Reverse proxies must not buffer the response; `X-Accel-Buffering: no` is set
  for nginx. Cards are searched `CZ_MTG_OPTIMIZE_CONCURRENCY` (default 6) at a
  time.
- `POST /v1/decklists/check`: verify the card names of a bulk list before
  searching. Body `{"decklist": "<text>"}` (same parser as optimize; the total is
  capped at 1000 cards, the distinct-card cap `CZ_MTG_MAX_UNIQUE_CARDS` applies).
  Same access as the bulk search: `401` for anonymous callers, `402`
  `plan_required` without bulk rights, `400` for a parse error, `422`, `503`,
  all sent as for the optimize endpoints. It is denied for budget or access
  reasons exactly when the search of the same list would be: with the daily
  budget used up, `402 quota_exceeded` unless that list was already searched
  today (a free repeat passes). The plan's card cap (`bulk_too_large`) is not
  checked here, the search enforces it. It never charges: no usage is recorded
  and `/v1/quota` does not change. CSRF as for the other POSTs; rate limit
  bucket `check` (own bucket, the `CZ_MTG_RATE_OPTIMIZE_PER_MINUTE` limit),
  separate from `search` and `optimize`. Answer `200`:

  ```json
  {"entries": [{"name": "soulring", "count": 5, "status": "suggestion", "card": "Sol Ring", "confident": true}],
   "unparsed": ["line 3: could not parse '(not a card)'"]}
  ```

  `entries` are the distinct cards in list order (merged case-insensitively as
  in the optimizer, `name` is the first spelling, `count` the summed quantity).
  `status` is `ok` (the name exists, `card` is the canonical Scryfall name, or
  it could not be verified, see below), `suggestion` (no usable exact match;
  `card` is a fuzzy hit or an autocomplete completion) or `unknown` (`card` is
  `null`). A token or other non-game object (`Ragavan`, `Jace` resolve to
  tokens) is never `ok` and never a suggestion. `card` is the name shops list the card under: the front
  face for double-faced, adventure and flip cards, `A // B` for split cards.
  A fuzzy match is only a `suggestion` when it contains the typed name or is
  at least 70 % similar to it; an unrelated match (`sol rng` → `Oathsworn
  Giant`) is not offered. For a name with no usable hit (a token, a typo, a
  too-short name) Scryfall autocomplete of the typed text supplies the
  suggestion, preferring a single legend shorthand (`Ragavan` → `Ragavan,
  Nimble Pilferer`; several, as for `Jace`, are ambiguous and give none), then
  names containing the typed text (whole words first), then similar names; each
  candidate must resolve to a game card. When that is empty, autocomplete of
  the first `max(4, len/2)` characters is tried and the most similar plausible
  completion wins (`Thoughtsieze` → `Thoughtseize`, `sol rnig` → `Sol Ring`).
  If nothing qualifies the name is `unknown`.

  Every `suggestion` carries `confident` (`ok` / `unknown` entries: `null`).
  It is `true` for a legend shorthand (the card name starts with the typed
  text plus a comma: `Ragavan` → `Ragavan, Nimble Pilferer`) or a typo fix
  (difflib similarity of the normalized names, also against the front face, at
  least 0.85: `Thoughtsieze` → `Thoughtseize`); otherwise `false`. Clients
  pre-select only confident suggestions. Popularity rule: for a not confident
  suggestion whose card name contains the typed text (at least 3 characters,
  a shorthand such as `Bolt` or `Goyf`, not a typo), the check asks Scryfall
  `GET /cards/search` with `q=name:"<typed>" game:paper`, `order=edhrec`,
  `unique=cards` and suggests the first game card whose name contains the typed
  text (`Bolt` → `Lightning Bolt`, still `confident: false`). This costs one
  unit of the suggestion budget; on a failure the earlier suggestion stays.
  A name longer than 120 characters never reaches the check (the parser reports
  `name too long` in `unparsed`). At most 25
  names per request that the batch missed get per-name lookups (list order); the
  remaining misses are returned as `ok` with `card` equal to the typed name
  (unverified). Suggestion lookups share a budget of 20 Scryfall requests per
  check; once it is spent, or an autocomplete/candidate request fails (which
  also pauses Scryfall lookups for 45 s) or Scryfall is already backing off,
  the affected names are `ok` with `card` equal to the typed name
  (unverified), never `unknown`. `unparsed` holds the parser's messages (e.g.
  `line 3: could not parse '...'`), not raw lines, the same strings as
  `parser_errors` of the optimize result.
  Lookup: the exact-name disk cache, then one Scryfall `cards/collection`
  call per 75 names (hits are cached), then `cards/named` exact and fuzzy for
  the rest, then `cards/autocomplete` for names without a usable hit. The
  check never answers `502`: when Scryfall fails, times out (45 s overall) or
  is backing off, names cached on disk are still verified, and the names without a verdict are `ok` with `card` equal to
  the typed name (unverified) and a failure starts the 45 s Scryfall pause.
- `GET /v1/quota` returns the same fields as `quota` (without `charged`) plus
  `"decklists": {"limit", "used", "remaining", "max_cards"}` (legacy shape:
  `limit`/`used`/`remaining` mirror the unified counter, so card and bulk uses
  both count; `max_cards` is the plan's cap per bulk search); `Cache-Control:
  no-store`. With quota disabled `limit`, `remaining`, `max_cards` and `shops`
  are `null`.
- `GET /v1/account/searches?limit=50` (1-200, login required) lists charged
  first searches of each card per day, and bulk searches (label `Seznam: N karet, M kusů`, N distinct cards and M pieces, Czech plurals as in `Seznam: 1 karta, 1 kus`): `{"searches": [{"name", "searched_at", "kind"}]}` (`kind` is `"card"` or
  `"decklist"`; clients must not turn a `decklist` item into a card search),
  newest first.
- If the quota store is unavailable, searches fail closed with
  `503 {"detail": "search temporarily unavailable"}`.

### `shop_status` of a bulk result

`DecklistOptimization` (`POST /v1/decklists/optimize` and the stream `result.data`)
carries `shop_status`: one `{"shop", "status", "failed_cards"}` per shop queried
during the run. `status` is `unavailable` when the shop's circuit breaker
skipped it for at least one card, else `error` when it failed for at least one
card, else `success`; `failed_cards` counts cards for which it errored or was
unavailable, as the list stands after one retry: a shop that failed for a card but answered for others is asked about that card once more after the first pass (never after a timeout), and a card whose retry succeeded no longer counts. A shop that timed out for two cards of a list
is not asked about the cards started afterwards (only cached answers are used);
those cards count as failed too, so `failed_cards` can include cards the shop
was never asked about. Use it to tell why totals differ between runs.
