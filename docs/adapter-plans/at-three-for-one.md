# Three for One Trading (AT, EUR, Shopify) - adapter contract

> Status: built, **disabled by default since 2026-12-26**: the shop answers product
> pages with HTTP 429 (`Retry-After: 60`) to our client on the first request, and
> the suggest endpoint alone has no per-variant price, condition or foil.
> Re-enable after the shop agrees. See [`../dev/adapters.md`](../dev/adapters.md).

Adapter: `src/cz_mtg_compare/adapters/threeforone.py` (`ThreeForOneAdapter`, shop_id `threeforone`).
Fixtures: `tests/fixtures/threeforone_*` (captured 2026-11-26 with the then project UA `cz-mtg-compare-mcp/0.1`; the current agent is `CardTutor/<version> (+<contact>)`).

## Endpoints

1. `GET https://shop.threeforonetrading.com/search/suggest.json?q=<name>&resources[type]=product&resources[limit]=10`
   -> `resources.results.products[]` with `type`, `title`, `handle`, `available` (any variant), `tags`,
   `price` (decimal EUR string, = cheapest variant), `variants: []` (always empty, so detail fetch is needed).
2. `GET /products/<handle>.js` -> `variants[]` with `id`, `option1`, `option2`, `price` (integer **cents**), `available`.

At most 6 detail fetches per search, concurrent through `host_slot`. A failed detail fetch is dropped, others kept.

## Filtering

- Keep `type == "MTG Singles"` only. Seen other types: `MTG Sealed Product`, `PTCG Singles`.
- Drop graded slabs: tag `Graded` or title matching `CGC|PSA|BGS|... <digit>` (seen "CGC 9", "BGS 9").
- Name match: query substring of parsed card name; optional edition substring of parsed edition.
- `in_stock_only`: suggest `available == true` pre-filter, then per-variant `available`.

## Mapping

Title shapes seen: `Name - Set`; `[FOIL] Name - Set - English - NM`; `Name - Variant (0410) - Set - English - NM`;
`Name - Set - German`; `Name (Modern Frame) - Set`.

| Offer field | Source |
|---|---|
| card_name | first ` - ` part, trailing `( ... )` stripped |
| edition | last remaining part after popping trailing condition and language tokens (None when only a name) |
| condition | variant `option2` (`Regular / NM` shape); else leading token of `option1` when `EX - 37971`; else title suffix (`... - English - EX`) |
| foil | `foil` in `option1`, or title prefix `[FOIL]` |
| language | title language token, else a language tag (`English`) |
| price | `price` cents / 100 EUR; `price_czk = round(eur * fx.rate_to_czk("EUR"))`; `price_native`, `currency="EUR"` |
| stock_qty | `available` true -> 1 else 0 (boolean only) |
| url | `/products/<handle>` (suggest query string dropped) |
| shop_ref | variant id |

Variant shapes seen: `Regular / NM|EX|GD|LP|PL` (option1 finish, option2 condition, sku `CEI-0162-EN-NM`);
`EX - 37971` (condition - sku, single option); `Default Title` (single copy, condition in product title).

## Risks

- Server rate limit: after ~25 requests in a few minutes the host answered `429` body `local_rate_limited`,
  `Retry-After: 60`, on `.js` (and a later burst of 3 concurrent fetches). The adapter does not retry; a 429 yields
  no offers for that product. Keep bursts small (detail cap is 6).
- Language is only known for rows whose title/tags carry it; foreign-language rows use a title suffix only (`- German`).
- `set_code` not exposed (titles carry set names only), so it stays None.
- Vintage / high-end focus; modern staples are sparse. Many duplicate single-copy listings per card (separate handles).
- Condition `HP`/`MP` tokens parsed but `MP` is in the normalize map (`mp` -> PL); not seen in captures.
