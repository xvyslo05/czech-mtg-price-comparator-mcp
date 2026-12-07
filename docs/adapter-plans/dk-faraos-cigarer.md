# Faraos Cigarer (DK) adapter contract

Shop: https://www.faraos.dk (Angular SPA). `shop_id = "faraos"`, currency DKK.
Code: `src/cz_mtg_compare/adapters/faraos.py`. Fixtures: `tests/fixtures/faraos_*` (real
responses captured 2026-11-26; `searchListSelection`, `htmlDocument`, `menuIds` top-level keys removed).

## Request
`POST https://shopws.faraos.dk/api/1/items/filtered`, JSON body copied from the bundle's search-dialog
call (`main.*.js`: `inSearchDialog:true, sortOrder:5, page:1, ...`). Works with the project UA, no auth.
- Search string shorter than 3 chars is not searched by the SPA; adapter returns [] for it.
- Pagination: `subPage` (0-based) is the infinite-scroll index; `page` stays 1. 8 items per subPage.
  "lightning bolt": 8, 8, 3, then 0. Adapter fetches subPage 0; when it is full (8 items) it fetches the remaining subPages concurrently, hard cap 3 subPages (lowered from 6 on 2026-11-26: "Sol Ring" took 3–10 s per subPage and hit the 20 s per-shop timeout).
  The search is fuzzy: non-MTG rows (jewellery, comics) and other card names appear; filtered locally.

## Mapping
- Keep items with `menuPath` starting `/games/kortspil/magicenkeltkort/`; `displayName` must contain the queried name.
- One Offer per `usedConditions[]` row (every MTG single seen has `status.isUsed: true`).
- card_name = `displayName`; edition = `displayName2` (+ ` (<note>)` for row `note`: Showcase, Alt Art, Surge Foil...).
- price: `usedConditions[].price.price` (float DKK). The item-level `status.normalPrice` is a
  "from" price and differs from the rows (Revised: 10 vs rows 15/20), so it is not used.
- VAT: bundle labels totals "Heraf moms" (of which VAT) in DKK; row `vat.price` is 0.0. Prices treated as consumer prices
  (VAT inclusive / margin scheme).
- stock: row `available` (equals the `Online` inventory in all 104 captured MTG rows; the bundle caps basket count at
  `available` for used games). Can be negative (-1, -2 seen): clamped to 0. Other locations (kobenhavn, lyngby, odense,
  aarhus) are physical stores, not used.
- condition `name`: Near Mint, Slightly Played (may carry a trailing newline), Moderately Played, Heavily Played,
  casing varies (`moderately played`). Mapped by `normalize_condition`: NM, LP, PL, HP.
- foil: row `foil` bool. language: row `language` was null in every row seen -> `None`.
- set_code: not provided -> None. shop_ref: row `barcode`.
- url: `https://www.faraos.dk` + `menuPath` + `/` + `itemPath`, from the Angular route
  `games/:path2/:path3/:path4/:path5/:itemPath` and the bundle's own `menuPath + "/" + itemPath` links.

## Risks / unverified
- Undocumented API from the Angular bundle; body schema may change on deploy.
- Product URL could not be rendered: the server returns the SPA shell with HTTP 200 for any path
  (existing and non-existing alike), so the route is derived from bundle code only.
- Language is never populated; English is assumed by the shop's "Engelsk" version filter but not by row data.
- Only 3 subPages (24 items) fetched; a very broad name could be truncated. Result ordering is the shop's relevance order.
- Whether `price` includes VAT is inferred from the "Heraf moms" labels, not from an explicit field.
