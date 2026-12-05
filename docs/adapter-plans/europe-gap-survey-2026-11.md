# European shop gap survey — 2026-11-26

This is a live public-surface recheck of the unimplemented candidates called out
in `docs/adapter-plans/README.md`. No accounts, carts, CAPTCHA, or bypasses were
used. Pages and search-engine-rendered public listings were inspected on
2026-11-26. This note records what was directly observable; in particular, it
does not assume a platform from URL shape alone.

## Recommendation

1. **Arcana Inn (Romania, RON) — best next candidate to finish recon.** The
   `/collections/singles-mtg` collection is readable and paginated server-side,
   advertises roughly 4,755 MTG singles, and exposes card title, collector
   number, foil marker, price, and a stable product link in collection tiles.
   The store FAQ says singles default to NM. This is a credible lightweight
   adapter target, but name-search mechanics were not captured: a direct
   `/search?q=...` request was inaccessible in the available public-page fetcher
   and product-detail fetches missed its cache. Do not start an adapter until
   the shop's search request/response (or a bounded collection filtering
   strategy) is confirmed.

2. **Chaos Cards (UK, GBP) — strongest fallback once the search path is
   captured.** Its public MTG singles category has about 29,000 products and
   visibly paginates 24 at a time; listing tiles show a card/variant/set title,
   price, and stock quantity or “in stock”. Individual pages expose product
   code, price, stock state/count, and a “Mint / near mint” condition statement.
   However, category pages mix variants and have many pages, and this survey did
   not recover the name-search request or a machine-readable endpoint. An
   adapter that walks the whole category for every query is not viable.

**Outpost Game Centers (Belgium, EUR) is a high-value watchlist item, not yet a
build recommendation.** The rebuilt `web.outpost.be` surface advertises
157,967 MTG singles and provides price, set/collector number, foil, and stock
state in rendered listings. Its help pages describe filters for condition,
foil, card text, type, rarity, and colour. However, direct page fetches for the
singles listing returned HTTP 403 in the available web fetcher. The indexable
rendered page therefore does not establish that the project's HTTP client can
read it, and no search API was captured.

## Candidate findings

### Arcana Inn — Romania, RON

- Collection: <https://arcanainn.ro/collections/singles-mtg>
- English collection: <https://arcanainn.ro/en/collections/singles-mtg>
- Observed listing: 4,755 products; 199 pages, 24 product tiles on the first
  page. The collection facet reports those products as in stock.
- Sample tile fields: `Bellowing Bruiser // Beat a Path`, collector number
  `121`, `Foil` where applicable, and `2,49 lei`; product links use a stable
  handle under `/products/`.
- FAQ: <https://arcanainn.ro/pages/faq> says singles are Near Mint unless
  otherwise specified. It also describes a real-stock catalog.
- The category page has a search input and says customers can find cards by
  name, but the request URL/network call was not observable. Direct attempts to
  open `/search?q=lightning+bolt` and a product `.js` endpoint were not
  accessible through the page fetcher. These are unverified paths, not observed
  APIs.
- Initial fit: good presentation and an already-targeted singles collection;
  likely manageable result volume. Needs name-query behavior and stock quantity
  semantics. Search discovery is the exact implementation blocker.

### The Guild Hall — Romania, RON

- TCG category: <https://shop.guildhall.ro/tcg>
- TCG page describes the assortment as boosters, decks, and collector sets;
  inspected current examples are sealed booster packs, commander decks,
  bundles, and accessories. Its overall catalog is presented as 5,480 products.
- Searches for individual MTG card listings did not surface any; examples like
  Sol Ring occur inside sealed product descriptions. No singles category or
  singles listing was found.
- **Do not build** unless a singles catalog appears later. Current evidence
  supports the earlier “no singles” classification.

### Outpost Game Centers — Belgium, EUR

- Listing: <https://web.outpost.be/magic-the-gathering/singles>
- Search-indexed page advertises 157,967 listings and exposes rendered examples
  with prices, set and collector number, foil status, and “Out of stock” where
  unavailable. Some in-stock cards have an add-to-cart control; no interaction
  was performed.
- Help pages: <https://web.outpost.be/help/card-conditions> and
  <https://web.outpost.be/help/filter-magic-singles> describe condition grades
  and the available filters.
- Direct open of the singles page returned **403 Forbidden** from the
  available public-page fetcher. The public search result is not proof that an
  ordinary HTTP client can access the page. Search request/API, quantity, and
  project-client reachability remain unknown. This is the concrete blocker.

### Chaos Cards — United Kingdom, GBP

- Category: <https://www.chaoscards.co.uk/shop/card-games/magic-the-gathering/singles-magic>
- Observed category pages report 29,169–29,463 products depending on the
  crawl; 24 products per page and 1,216+ pages. Titles include name, treatment,
  collector number/set and “Magic the Gathering Single Card”. In-stock tiles
  show “Only N left” or no quantity badge; out-of-stock items are filterable.
- Example detail: <https://www.chaoscards.co.uk/prod/singles-magic/stingscourger-foil-planar-chaos-107165-magic-the-gathering-single-card>
  shows code `MTG-[062]-PLC-107f`, `£1.25`, `1 in stock now`, and the shop's
  Mint / near-mint condition statement. Another public result shows an item
  marked out of stock.
- The listing page includes filters by edition/set, rarity, and colour. The
  product catalog is server-rendered in search results, but direct fetches of
  the category timed out in this survey and no name-search parameter/API was
  captured. Thus current evidence supports public data availability, not
  reliable `httpx` reachability or a practical query route.
- This is the most promising former dropped UK candidate because the catalog
  itself is clearly live and queryable by categories; next recon should capture
  the shop's own name-search form request and test the project User-Agent before
  implementation.

### Other previously dropped sources

| Shop | Current public evidence | Disposition |
|---|---|---|
| Distrito Zero (Spain) | Search results now expose <https://distritozero.es/categoria/cartas-sueltas-500>, a `CARTAS SUELTAS` category page, but its crawl is 5 months old and says “No hay productos” (no products). Direct domain access was blocked by robots.txt in the available public fetch interface. | Still not a viable live adapter target from current evidence: the only visible category has no products, and its live state could not be verified. |
| Fantasia Store (Italy) | Current targeted searches did not return a verifiable singles listing or endpoint. | No evidence that the previous block changed; do not build from old notes alone. |
| Games Island (Germany) | Domain was blocked by robots.txt in the available public search/fetch interface; only unrelated event material appeared. | Keep dropped; no current singles/API evidence. |
| Parkage (France) | No current targeted search result established a public MTG singles listing or accessible endpoint. | No reason to reopen without a live sample. |

## Short implementation queue

1. Complete a focused search-form/API capture for Arcana Inn. If it provides
   name-based product results with the same title/price/stock fields, it is the
   smallest and clearest integration from this survey.
2. Capture Chaos Cards' name-search query and verify ordinary HTTP access. If
   the route returns bounded matching results, it offers excellent catalog
   breadth and useful stock/condition metadata.
3. Re-test Outpost with the actual project client only if the HTTP 403 is
   resolved or the shop exposes a public JSON/search route.

No implementation or code change is implied by this survey. Multi-currency
handling is already in the current README, so new adapters should use the
existing native-currency fields/rate resolver rather than the July plan's
interim per-shop FX variables.
