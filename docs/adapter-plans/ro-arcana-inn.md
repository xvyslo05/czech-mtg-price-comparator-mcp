# Adapter plan: Arcana Inn (arcanainn)

Status: implemented in `src/cz_mtg_compare/adapters/arcanainn.py` and registered in `build_default_adapters` (enabled by default). Recon 2026-11-26; the text below is the historical recon log (the User-Agent named in it is the old `cz-mtg-compare-mcp/0.1`; the current agent is `CardTutor/<version> (+<contact>)`).

## Verdict

Workable, but the catalog is thin on staples. Shopify storefront, unauthenticated JSON, no anti-bot
(Cloudflare passes the project UA `cz-mtg-compare-mcp/0.1 ...` with 200). Live searches for
"Lightning Bolt" and "Sol Ring" return zero offers because those cards are not in the shop's
catalog (Shopify search returned only fuzzy hits such as "Lightning Axe"; `/search?q=lightning+bolt&type=product`
HTML listed no Lightning Bolt either; `/products/lightning-bolt-141.js` is 404). First 250 products of
`/collections/singles-mtg/products.json` were 246x 2.49 RON, rest 2.75 / 3.35 / 4.70 / 18.14. Looks like
a bulk/low-value-heavy singles catalog.

## Endpoint (one request per search)

```
GET https://arcanainn.ro/search/suggest.json?q=<name>&resources[type]=product&resources[limit]=10
```
Seen: HTTP 200, `content-type: application/json`, `search-engine: shopify_search`, `powered-by: Shopify`,
`cart_currency=RON` cookie. `resources.results.products[]` keys seen: `available, body, handle, id, price,
price_min, price_max, tags, title, type, url, variants, vendor`. `variants` is always `[]`; not needed.
Limit 10 per request (Shopify cap); search is fuzzy/relevance ranked, so the adapter filters by
case-insensitive substring of the cleaned card name.

Not usable: `/products/<handle>.js` works (200) but adds nothing beyond suggest (single variant "Default Title").
`/collections/singles-mtg/products.json?limit=250` works but is a catalog crawl (4,755 products) - not used.

## Mapping

| Offer | Source (seen) |
|---|---|
| card_name | `title` minus trailing collector number and optional ` Foil`, e.g. `Plasma Bolt 152 Foil` -> `Plasma Bolt` |
| edition | `body` HTML `<li>Set Name: Edge of Eternities</li>` (also present as a tag) |
| set_code | None (not exposed) |
| foil | tag `foil` (non-foil products carry tag `normal`) or title suffix ` Foil`; foil is a separate product/handle |
| condition | NM constant: FAQ (`/pages/faq`) says singles are Near Mint unless stated otherwise; no condition field exists |
| language | None (not exposed) |
| price_native / currency | `price` decimal string in RON major units (`"2.49"`); confirmed RON by `Shopify.currency = {"active":"RON"}`, JSON-LD `priceCurrency: "RON"` |
| price_czk | RON x rate |
| stock_qty | `available` bool -> 1/0 (binary; `inventory_quantity` not exposed) |
| url | `https://arcanainn.ro/products/<handle>` |
| shop_ref | None (variant ids only on `.js`) |

Skip non-MTG: require `type == "Singles"` and tag `mtg` (shop also sells Pokemon, sealed).

## FX

At the time of the recon `fx.py` had no RON, so the adapter treated a rate of exactly 1.0 as "unknown" and used
`DEFAULT_RON_TO_CZK = 4.6`. Since then `fx.STATIC_DEFAULTS` has `"RON": 4.6` and `fx.ENV_VARS` has
`"RON": "CZ_MTG_RON_TO_CZK"`; the sentinel `_resolve_static_ron` is still in `arcanainn.py` as a harmless guard.
`_fetch_cnb` requires every `STATIC_DEFAULTS` code in the CNB sheet; RON is present (CNB sheet listed
`Rumunsko|leu|1|RON|4,577` on 2026-11-26).

## Risks / unverified

- Catalog lacks most staples; expect mostly empty results for popular cards.
- Search ranking is fuzzy and capped at 10; a name with many hits could push the exact card out (not observed).
- Condition NM and language are assumptions from the FAQ / absence of fields.
- Unavailable products: suggest appeared to list only available items (all seen were `available: true`); unverified.
- No Cloudflare challenge seen at a few dozen requests; behaviour at volume unknown.
- Site also has an English view (`English` toggle in header) - not probed.
