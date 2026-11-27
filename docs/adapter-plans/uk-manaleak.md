# Manaleak adapter contract (UK, GBP, OpenCart / Journal theme)

Verified 2026-11-26 against live responses; fixtures in `tests/fixtures/manaleak_*`.

## Endpoint
- `GET https://www.manaleak.com/index.php?route=product/search&search=<name>&category_id=416&sub_category=true&limit=100[&page=N]`
- Server-rendered HTML, 200 with the project UA. No auth, cart or cookies.
- `category_id=416` ("Magic the Gathering Singles") + `sub_category=true` excludes sealed/accessories/other games: "booster" 34 rows unrestricted vs 7 restricted. Secret Lair, The List and promos stay included (identical counts for lightning bolt / sol ring).
- Pagination: footer `Showing 1 to 100 of 128 (2 Pages)`; `&page=2`. Adapter reads at most `MAX_PAGES = 2` pages (200 rows). Needed: in-stock "Sol Ring - Foil" is only on page 2.
- No results: `<p class="text-empty">There is no product that matches the search criteria.</p>` -> `[]`. Neither product rows nor that marker -> `RuntimeError("manaleak search layout changed ...")`.

## Listing row mapping (`div.product-list-item`)
- name/title: `div.name a`; `product_id` from its href.
- foil: title suffix ` - Foil` (stripped). Variant text stays in `card_name`, e.g. `Lightning Bolt (Borderless)`, `(JP Alternate Art)`, `(Foil Etched)`, `(083)`; Secret Lair rows carry the drop name (`Hadoken - Lightning Bolt`).
- edition: text of first link in `div.description` (set / category name). `set_code` not exposed -> None. Language not exposed -> None.
- price: `div.price`, `£12.00`, no VAT wording anywhere (assumed consumer price incl. VAT; unverified). Thousands comma handled. GBP -> CZK via `fx.rate_to_czk("GBP")`.
- stock: `outofstock` class on the row -> `stock_qty` 0, else 1.
- The site search also matches descriptions (e.g. "Annul" for "counterspell"; 69 of 100 rows matched by name), so rows are filtered by name substring.

## Condition / quantity (product page, bounded)
- Listing price is the **Mint/Near Mint** price, but the in-stock flag means *any* condition in stock. Example: Counterspell - Foil (product 62605): listing £21.79 in stock, yet NM is `Out of Stock`; only Light Play (£19.61) Qty:2.
- Product page `select option` text: `Mint/Near Mint (£12.00) - Qty:2`, `Light Play (£10.80) - Out of Stock`, plus Played, Heavy Play, Damaged. Prices differ per condition (90/80/70/60% seen on Sol Ring - Foil). Quantities are exact.
- Adapter fetches product pages for the first `MAX_DETAIL_FETCHES = 6` in-stock rows (concurrent, `host_slot`) and emits one offer per in-stock condition (NM/LP/PL/HP; Damaged -> UNKNOWN) with exact qty and price. On fetch error / no options the listing offer stays (condition UNKNOWN, qty 1, NM price).
- Shop states Mint/Near Mint as top grade in its condition selector; no separate FAQ default needed.

## Risks / unverified
- In-stock rows beyond the 6th keep condition UNKNOWN, qty 1, and the NM price (may be above the real cheapest in-stock grade).
- Broad names ("Island") truncate at 200 rows (2 pages); sort order of results not controlled.
- Journal2-theme selectors (`product-list-item`, `div.name`, `div.price`, `div.option-select select`).
- VAT treatment and shipping not checked. Per-row `Damaged` mapped to UNKNOWN deliberately.
