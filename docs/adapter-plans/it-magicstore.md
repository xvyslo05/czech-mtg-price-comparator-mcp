# Adapter plan: Magic Store (magicstore)

> Status: **rewritten 2026-12-11** for the shop's new WordPress + WooCommerce
> site (theme Woostify). The old custom-PHP site (`ricerca.php?q=...&id_cat=9`)
> now returns 404; the previous plan and fixtures described it and are obsolete.

All facts below were verified live on 2026-12-11 with the project's honest
User-Agent (`CardTutor/...`), one request per 3 s.

## 1. Identity

- `shop_id`: `magicstore`; canonical host `https://www.magicstore.it`; currency EUR.
- Italian hobby/TCG retailer. Sells Magic, Yu-Gi-Oh!, Pokemon, One Piece,
  Warhammer, books. The category "Carte Singole" (~33 000 products, all games)
  contains the sub-category "Magic the Gathering" (slug `magic-single`);
  MTG sets are categories too.
- `robots.txt` allows search and `/wp-json/`; it disallows `/wp-admin/`
  (except `admin-ajax.php`), `?add-to-cart=` and the Filter Everything params
  (`_category`, `_stock_status`, `_tag`, `min_price`, `max_price`, `srch`).
  The adapter uses none of them and never builds a cart URL.

## 2. Data model

- One WooCommerce **variable product per printing** (set). Title is the
  *Italian* printed name ("Anello Solare"); the English name is in the search
  row (`span.meta-custom-englishName`, with "(V.n)" for alternate arts), the set
  in `span.meta-custom-set` ("Commander: Marvel Super Heroes <n.214>", Italian
  or English set names), rarity in `span.meta-custom-rarity`.
- Row classes carry the categories (`product_cat-carte-singole` +
  `product_cat-magic-single` = Magic single), `post-<id>` and `instock` /
  `outofstock`. Variable products show no price in the row.
- **Variations** = condition x language x foil (+ IsAltered, Firmata). Attributes
  are machine slugs in the variation permalink query:
  `attribute_pa_condition` (mt, nm, ex, gd, lp, pl, po),
  `attribute_pa_language` (english, italian, ..., simplified_chinese),
  `attribute_pa_isfoil` (yes/no), `attribute_pa_isaltered`, `attribute_pa_issigned`.
  Several variations may share the same attributes (separate stock lots/SKUs
  with different prices; sold-out lots stay listed with "Esaurito").
- Prices: integer minor units in the Store API (`"228"` = 2.28 EUR,
  `currency_minor_unit` 2). The shop is B2C, the displayed price is the final
  one (taxable products; see open questions).
- Stock: `is_in_stock` plus `stock_availability.text` "14 disponibili";
  `low_stock_remaining` is only sometimes present.

## 3. Endpoints and the choice

| Endpoint | Finds English name | Per-variation price/stock | Verdict |
| --- | --- | --- | --- |
| HTML `/?s=<name>&post_type=product` | yes (searches the excerpt that holds the English name) | no | **used** for matching + set + printing ids |
| Store API `/wp-json/wc/store/v1/products?search=<name>` | **no**: title only, so "Counterspell"/"Sol Ring"/"Lightning Bolt" give `[]`; only Italian titles ("Contromagia", "Anello Solare") hit | not in the list (`variations` has ids + attributes only) | rejected as search |
| Store API `...products?type=variation&parent=<id,id,...>&per_page=100` | n/a | **yes** (price, stock text, permalink with attributes), multiple parents in one request | **used** for offers |

`admin-ajax.php` was not needed. Why 0 results earlier: the Store API search
does not look at the English name that lives in the short description.

## 4. Pipeline and request budget

1. `GET /?s=<English name>&post_type=product` (about 1 MB HTML, 50 rows per page,
   in-stock printings first). Rows are kept when category classes mark a Magic
   single and the English name (or, without one, the Italian title) equals a
   known name of the queried card (Scryfall English name plus printed names in every language, `lang:any`;
   the lookup is bounded to `SCRYFALL_TIMEOUT_S` = 6 s and falls back to the typed name). A full page with matches and an `a.next` link is followed, at most
   3 pages, under the soft deadline.
2. `GET /wp-json/wc/store/v1/products?type=variation&parent=<ids>&per_page=100`
   for the matched printings (only in-stock rows unless `in_stock_only=False`;
   at most 50 parents; further pages via `X-WP-TotalPages`, at most 3).

Typical cost: **2 requests** (1 when no matched printing is in stock).
Sol Ring: 30 printings, 18 variations. The soft deadline (`Deadline`) guards
further pages; the shared `host_slot` is used for every request.

## 5. Mapping to `Offer`

- `card_name` = English name of the row without "(V.n)"; `edition` = set name
  without the collector number (Italian for older sets); `set_code` None.
- `condition` via `normalize_condition` (MT -> NM, PO -> HP); `language` from the
  slug (EN, IT, ZHS...); `foil` from `isfoil`.
- `price_native` EUR, `price_czk` via the EUR rate; `stock_qty` from the stock
  text (1 with `stock_exact=False` when in stock without a number).
- `url` = variation permalink (`.../?attribute_pa_condition=nm&...`), `shop_ref`
  = variation id. Altered and signed variations, zero prices and non-site URLs
  are dropped. Display-only cards go through `filter_playable`.

## 6. Open questions

- VAT: prices are shown as final consumer prices; the page does not state
  "IVA inclusa" in the data we read, so Italian 22 % VAT included is assumed.
- Only NM was seen in live data so far; the other condition slugs are mapped
  from the attribute list and covered by unit tests only.
- Per-host pacing: `http_client._load_host_intervals` now defaults `magicstore.it` to 0.5 s between request
  starts (`CZ_MTG_HOST_MIN_INTERVAL` overrides); the HTML page is about 1 MB.
- Italian-only set names are not mapped to English ones, so `edition` filters
  must match the shop's label.
