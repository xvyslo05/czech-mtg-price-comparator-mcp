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

- `success`: at least one offer, all selected shops succeeded.
- `partial`: some selected shops failed and some succeeded.
- `no_results`: all selected shops succeeded but produced no visible offers.
- `failed`: every selected shop failed.
- `no_shops`: no configured shops were selected (including explicit `shops=[]`).

Per-shop `status` is `success` or `error`; `offer_count` counts offers that
remain after the default non-playable-card filter. `duration_ms` measures that
shop's request including cache lookup. Error codes are stable public categories
(`timeout` or `adapter_error`); public messages are generic and must not expose
exception detail, credentials, tracebacks, or upstream URLs.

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
  120 characters. `edition` is trimmed and limited to 120 characters; blank
  edition is treated as omitted. Over-long `name` or `edition` is rejected
  with 422 by the HTTP layer before any shop request.
- Unknown shop ids in `shops` are rejected with 422; clients should only send
  ids from the catalog.

## Static shop catalog

`GET /v1/shops/catalog` returns one entry per supported shop id with
`shop`, `label`, ISO `country`, ISO `currency`, `home_url`, and `enabled`.
Shops added in code before their catalog metadata appear with `label` set to
the shop id, `country` `EU`, `currency` `EUR` and an empty `home_url`;
clients must tolerate unknown ISO country codes.
`enabled` reflects whether the adapter is configured at startup, including
credential-gated or environment-disabled adapters. It is not a health signal;
query health belongs in each compare result.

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
Scryfall failure use the single query with the name as sent; plain names never
trigger a Scryfall call.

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
