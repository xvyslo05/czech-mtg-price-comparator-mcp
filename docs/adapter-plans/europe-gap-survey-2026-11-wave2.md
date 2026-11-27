# European shop gap survey, wave 2 - 2026-11-26

Scope: shops not already implemented, not in `README.md` "Not planned", not in
`europe-gap-survey-2026-11.md`, and not assigned to other agents (Arcana Inn, Chaos Cards,
Outpost, Playin/Magic Bazar).

Method: plain `curl`, no accounts, no bypass attempts, <= ~10 requests per shop. Two UAs per
shop where noted: `cz-mtg-compare-mcp/0.1` ("simple UA") and a Chrome-style UA ("browser UA").
Every claim below was seen in a real response on 2026-11-26 unless marked **unverified**.

Honest summary: the web-search tool was nearly useless for locating shops (returned only
Miniature Market / CardTrader / eBay pages), so most candidates came from the seed list plus
guessed domains. Many seed names resolve to nothing, to a non-singles shop, or to a
Cloudflare wall. Only four shops pass all of: own stock, real MTG singles, working plain-HTTP
name search. Coverage of the country gaps remains thin (no viable ES, PT, FI, NO, HU, SK,
Baltics, IE, CH, BE, NL, PL, IT, or further DE shop found).

## (a) Viable candidates, ranked

| # | Shop | Country | Cur | Platform | MTG singles size | Verified search URL | Fields seen | Effort | Main risk |
|---|------|---------|-----|----------|------------------|---------------------|-------------|--------|-----------|
| 1 | Three for One Trading (`shop.threeforonetrading.com`) | AT (Vienna) | EUR (`Shopify.currency` = EUR) | Shopify | 3,414 in collection `singles-all`; 3,052 in `in-stock` (collections.json) | `https://shop.threeforonetrading.com/search/suggest.json?q=lightning+bolt&resources%5Blimit%5D=10` (200, JSON, simple UA and browser UA) | title, price (EUR, string in suggest / cents in .js), `type` = "MTG Singles", `available`, handle/url; `/products/<handle>.js` gives per-condition variants (`Regular / NM`, EX, GD, LP, PL), per-variant price + `available`, sku (`CEI-0162-EN-NM`), tags (language, rarity, colour, finish) | S (0.5-1d) | Old School / vintage / high-end foil focus, so modern-staple coverage is sparse; also lists graded slabs ("CGC 9") and Pokemon in the same index (filter on `type`); availability is boolean, no quantity |
| 2 | Faraos Cigarer / Faraos Webshop (`www.faraos.dk`) | DK (Copenhagen, Lyngby stores) | DKK **unverified** (prices 8.0 / 10.0, Danish site, "kr" inferred) | Custom Angular SPA over JSON API `https://shopws.faraos.dk/api/1` | not determined; category `/games/kortspil/magicenkeltkort` ("Magic Enkeltkort") exists | `POST https://shopws.faraos.dk/api/1/items/filtered` with JSON body (see sketch #2); `searchString:"lightning bolt"` returned 8 items, 200 `application/json`, simple UA and browser UA | `displayName`, `displayName2` (= set name), `itemNumber`, `menuPath` (contains set + colour), `status.stock`, `status.inventories[]` (per location: Online / københavn / lyngby), `status.isSoldOut`, `status.normalPrice.price`, `usedConditions[]` (name "Moderately Played", `foil`, `language`, `price`, `available`, per-condition `inventories`); detail: `GET /items/byitemnumber/<n>` adds collector number, rarity, type in `htmlDescription` | M (1-1.5d) | JSON API is undocumented (extracted from the Angular bundle `main.*.js`, so the body schema can change on deploy); new/foil/condition modelling lives in `usedConditions` and `status`; many Lightning Bolt rows were sold out; currency unconfirmed |
| 3 | Manaleak (`www.manaleak.com`) | UK | GBP (`priceCurrency` = GBP in product-page microdata) | OpenCart (image CDN `cdn.ionsuite.com`) | not shown; "Lightning Bolt" returned 58 rows, "counterspell" 105, "sol ring" 128 | `https://www.manaleak.com/index.php?route=product/search&search=lightning%20bolt&limit=100` (200, server-rendered HTML, simple UA and browser UA) | per row: name, price, in-stock flag (`product-list-item outofstock` class + "Out Of Stock" label), product_id link; detail page: schema.org Offer (price, NewCondition, Availability), set link in description | M (1d) | Result rows do not show set or foil in the name (the listing only has name + price; set only via description link / detail page); many rows are out of stock (sol ring: 0 of 100 in stock, counterspell: 7 of 100, llanowar elves: 14 of 45); quantity not seen; pagination at 100 per page |
| 4 | MTGMintCard (`www.mtgmintcard.com`) | unverified (priced in USD; ships from? not determined) | USD (`$57.99`, `$7.99` seen) | Zen Cart (`zenid` cookie), behind CloudFront | not determined; "lightning bolt" returned ~90 name matches on one page | `https://www.mtgmintcard.com/mtg/singles/search?keywords=lightning+bolt&ed=0&action=normal_search` - **200 only with the browser UA**; the simple UA gets **HTTP 202 with an empty body** | server-rendered table: name, type line, language (ENG/JP), finish (Regular / Foil / Foil Variants), edition icon + title, condition (NM), price, a per-row qty `<select>` (1..N = stock) | M (1d) | UA gate (202 for the project UA; I did not attempt anything beyond swapping the UA header, which the task allows as the second test); USD currency; unknown whether it is a "European" shop at all, so it may not fit the product scope |
| 5 | Dragon's Lair (`dragonslair.se`) | SE | SEK (suggest prices "6.00", "40", "345 kr") | Shopify | handles `cc-<set>-<card>-<id>` with `type` = "Singles" exist; total not determined | `https://dragonslair.se/search/suggest.json?q=lightning+bolt&resources%5Blimit%5D=10` (200, JSON) | title incl. collector number and set code (`Burst Lightning (192) - FDN`), price, `type` "Singles", `available` | S | Weak: every singles row seen across "lightning bolt", "sol ring", "counterspell", "llanowar elves" had `available:false`; no "Lightning Bolt" at all; singles appear to be only recent sets (FDN, TLA, TRC, FRA) with placeholder-looking prices (e.g. "Llanowar Elves (439) Fracture-Foil" = 15316.00) - looks like a Card Companion-fed catalogue ("cc-" handles), not real stock. Watchlist only |

Marketplace noted separately (not a shop adapter):

- **Cardtrader** (`cardtrader.com`, `www.cardtrader.com`): HTML site returns 403 "Just a moment"
  (Cloudflare) to both UAs. The API host `https://api.cardtrader.com/api/v2/info`,
  `/expansions` and `/marketplace/products?blueprint_id=1` all returned **401 `unauthorized`**
  JSON without a token, i.e. the API is reachable over plain HTTP but needs an API token
  (token creation / ToS **unverified**; I did not make an account). Candidate for a separate
  "marketplace via API" adapter, not a single-shop one.

## (b) Rejected candidates (one-line observed reason)

| Candidate | Reason observed |
|-----------|-----------------|
| Alphaspel (SE, `alphaspel.se`) | Custom Django shop; `/search/?q=lightning+bolt` returned only sealed/hobby items (no singles) |
| Fantasiapelit (FI, `fantasiapelit.com`) | Search (`index.php?main=ai&...&etsittava=lightning+bolt`) returned "Mitään ei löytynyt" (0 results); comics/boardgames shop |
| Poromagia (FI) | Cloudflare "Just a moment" 403 to both UAs on homepage |
| Outland (NO) | Cloudflare "Just a moment" 403 to both UAs |
| Dragons Lair DK (`dragonslair.dk`) | HTTP 526 (Cloudflare origin cert error) to both UAs |
| Cardcosmos (DE, `cardcosmos.de`) | Shopify, but Magic collection (`magic-the-gathering-karten-kaufen`, 849) is sealed product / graded; suggest for "lightning bolt" and "sol ring" returned only sealed, Pokemon, sleeves |
| Spielraum Wien (AT, `spielraum.at`) | Oxid shop; search URL returned 403 "Forbidden" |
| Metropolis Center (ES, `metropolis-center.com`) | PrestaShop; homepage OK (redirects to `/es/`) but `/es/busqueda?controller=search&s=...` returns 403 to both UAs; catalogue shown is Warhammer-type |
| Dracotienda (ES, `dracotienda.com`) | PrestaShop, search works (200), but "lightning bolt" returned Warhammer / RPG items only, no MTG singles |
| Magic Barcelona (ES, `magicbarcelona.com`) | WooCommerce; Store API route 404; `?s=...&post_type=product` returned 0 product loops |
| Metagame.hu (HU) | Has a `magic-the-gathering-singles` category, but it is Apache Wicket stateful (`wicket/bookmarkable/...`); the singles page and set pages contain no server-rendered product rows ("0 termék"); `?productSearch=` ignored. Possibly workable via the Wicket AJAX channel, **unverified**; not a plain-GET adapter |
| Veselý drak (SK, `veselydrak.sk`) | `/hledat.php?hledat=lightning+bolt` returned 0 hits; MTG section is sealed only |
| iHRYsko (SK) | Homepage is a generic board-game store (Lightspeed); not probed further, no singles section seen |
| Nedermagic (NL, `nedermagic.nl`) | Page title says singles shop but banner says "De winkel is momenteel gesloten" (shop closed) |
| Magicers (NL, `magicers.nl`) | Homepage 302 -> `/home` returns an empty body to the simple UA; browser UA gets 302 with 0 bytes; nothing usable seen (inconclusive, **unverified** whether it sells singles) |
| Big Orbit Cards, Troll Trader, Patriot Games (UK) | Cloudflare "Just a moment" 403 to both UAs |
| Packratt (UK) | Next.js; "lightning bolt" search gave "0 products"; sealed/Pokemon focus |
| Cardhaus (`cardhaus.com`) | BigCommerce, board-game/CCG store; not tested further (not clearly European; no singles evidence gathered) |
| Kartomaniak (PL) | Pokemon/One Piece/Lorcana shop; search `/pl/s?q=lightning+bolt` returned no Magic cards |
| Flamberg (PL, `flamberg.com.pl`) | Warhammer/miniatures shop; `flamberg.pl` is a convention site |
| magic-singles.com | Shopify, but it is a Wizards merch/artist-proof store, not singles |
| TCG Center NL, Spellenrijk NL, Kaartenkoning NL, mtgsingles.com, cardmarkt.de | Cloudflare challenge / 403 to both UAs |
| Cardmarket / magiccardmarket.eu | 403 Cloudflare to simple UA (already implemented in the project; noted only because it blocks the simple UA) |
| Cardkingdom.eu | HTTP 503 "temporarily unavailable" |
| Webhallen (SE), Spelexperten (SE), Zacatrus (ES), Games Island (DE) | Homepage OK but general game retailers; no MTG singles section found in the probes made (Games Island already on the rejected list) |
| CardZone (BE), Cards & Games (DE), Card Bazaar (HU), TCG.no, Fantasyworld.se, TCGshop.it | CardZone "new site coming soon" (vending machines); Cards & Games is a trade fair; Card Bazaar is a wedding-cards shop; TCG.no is "site for sale"; fantasyworld.se / magic-shop.nl return a parked-domain placeholder; tcgshop.it (WooCommerce) Store API returned an empty body for the search |
| Seed names whose guessed domains did not connect (DNS/connection failure, curl code 000) | three-for-one-trading.de, miracle-games.com, faraos-webshop.dk, itacagames.com, templeofdeceit.com, harlequins-gameshop.co.uk, remetebarlang.hu, sklepgoblin.pl, magicland.ch, mtg-shop.de, mtgstore.de, hareruya.eu, gatheringpoint.pt and ~80 other guessed hosts. This only means the guessed hostname is wrong; shop existence is **unverified** either way (Miracle Games, Magicland, Spielraum alternatives, Harlequins, Itaca, Temple of Deceit, Remetebarlang, Sklep Goblin, Gathering Point remain unresolved) |

## (c) Top recommendations to build next

Only four shops are really viable; Dragon's Lair SE and MTGMintCard are listed to complete
a top six but are not recommended without caveats. Order: 1, 2, 3, then 4 (if USD / UA gate
acceptable), then 5/6 as watchlist.

### 1. Three for One Trading (AT, EUR, Shopify)

1. Endpoint: `GET https://shop.threeforonetrading.com/search/suggest.json?q=<name>&resources[limit]=10`.
2. Parse `resources.results.products[]`; keep only `type == "MTG Singles"` (the index also holds Pokemon singles, sealed, graded).
3. For each hit fetch `GET /products/<handle>.js` (query string on `url` stripped): `variants[]` are `<finish> / <cond>` (`Regular / NM`, `EX`, `GD`, `LP`, `PL`), each with `price` in cents and `available`.
4. Mapping: tags give language ("English"), rarity, colour; set is inside the title (`Lightning Bolt - Beta`); graded slabs carry "CGC 9" / "PSA 10" in the title - skip or flag. Condition codes include EX/GD, which need a mapping table.
5. Caveats: stock is boolean only; EUR (add via the existing multi-currency resolver); older/vintage-heavy catalogue; polite delay between the .js fetches.

### 2. Faraos Cigarer / Faraos Webshop (DK, DKK unverified, JSON API)

1. Endpoint: `POST https://shopws.faraos.dk/api/1/items/filtered`, `Content-Type: application/json`, body copied from the site's own search call: `{"inSearchDialog":true,"searchString":"<name>","tag":null,"sortOrder":5,"subPage":0,"page":1,"currentMenuId":null,"filter":null,"filterContextLevel":null,"filterId":null,"filterParameter":null,"filterValue":null,"fromNewsMenu":false,"fromOnSaleMenu":false,"htmlDocumentId":null,"menuIdLevel1":null,"menuIdLevel2":null,"menuIdLevel3":null,"menuIdLevel4":null,"menuLevel":0,"onlyFreeFreight":false,"publicWishlistId":null,"searchListGroupId":null,"showFavorites":false,"showWishList":false,"supplierName":null}` (200 with both UAs).
2. Parse `items[]`; keep rows whose `menuPath` starts with `/games/kortspil/magicenkeltkort/`; `displayName` = card name, `displayName2` = set name; `status.isSoldOut` and `status.stock` for availability.
3. Prices: `status.normalPrice.price` (float); per-condition rows live in `usedConditions[]` (`name`, `foil`, `language`, `price.price`, `available`, `inventories`); detail via `GET /items/byitemnumber/<itemNumber>` (collector number, rarity in `htmlDescription`).
4. Mapping caveats: the same card/set appears as separate items for colour sub-menus; `isUsed:true` rows are the real singles; confirm currency (almost surely DKK) and that `status.normalPrice` is the sale price (shop shows 8.0 vs 10.0 for MP copy). Per-store stock (Online / København / Lyngby) is available if "online" stock only is wanted.
5. Risk: undocumented API taken from the Angular bundle (`wsShopUrl="https://shopws.faraos.dk/api/1"`); schema may change; no auth seen.

### 3. Manaleak (UK, GBP, OpenCart)

1. Endpoint: `GET https://www.manaleak.com/index.php?route=product/search&search=<name>&limit=100` (server-rendered; "Showing 1 to 100 of 128 (2 Pages)" footer for pagination via `&page=N`).
2. Parse `div.product-list-item` blocks: name in `div.name a`, price in `div.price`, stock = absence of the `outofstock` class on the block (and absence of the "Out Of Stock" label), link `route=product/product&product_id=N`.
3. The listing does not carry the set or foil flag; set is a link in `div.description`; foil appears in the title for some rows ("Hadoken - Lightning Bolt - Foil"). A detail fetch exposes schema.org Offer (price, GBP, availability).
4. Caveats: many rows are out of stock, so filter early; names for Secret Lair drops are the drop name plus card name; quantity not seen (unverified).
5. Risk: moderate - no anti-bot seen; HTML selectors specific to the Journal2 theme.

### 4. MTGMintCard (USD, Zen Cart; UA gated)

1. Endpoint: `GET https://www.mtgmintcard.com/mtg/singles/search?keywords=<name>&ed=0&action=normal_search` - requires a browser-like UA (simple UA gets 202/empty).
2. Parse `table#container1 tr#product_list_content`: name in `div.card-name b`, language/finish labels in `span.lv-spec`, edition `img title`, condition cell, price cell (`$7.99`), and the per-row qty `<select>` options for stock.
3. Mapping: variants "Regular / Foil / Foil Variants", `ENG` / `JP`; Japanese alternate names appear in the same result list (e.g. "Vivi's Thunder Magic (Lightning Bolt)") and must be matched to the Oracle name.
4. Caveats: USD; "Not Tournament Legal" Collector's Edition rows included; ordering is price-descending default; infinite-scroll pagination (`jquery.infinitescroll`) - paging parameter not captured (**unverified**).
5. Risk: UA gate and unclear geographic fit - confirm with the owner whether a US-currency store belongs in a "European" comparator before building.

### 5. Dragon's Lair SE (SEK, Shopify) - watchlist, not recommended yet

1. Endpoint: `GET https://dragonslair.se/search/suggest.json?q=<name>&resources[limit]=10`; keep `type == "Singles"`.
2. Titles encode `Name (collector#) - SETCODE` and `Surge-Foil` / `Fracture-Foil` finishes.
3. Blocker: in every probe all singles were `available:false` and prices looked synthetic; re-check weekly for real stock before spending any effort.
4. Mapping would need set-code to set-name and collector-number parsing.
5. Effort S once real stock is confirmed.

### 6. Cardtrader API (marketplace, not a shop) - watchlist

1. Endpoint family `https://api.cardtrader.com/api/v2/...` answered 401 JSON `unauthorized` without a token; the web site itself is behind Cloudflare.
2. Likely requires a (free?) API token and compliance with its terms - **unverified**.
3. Would give multi-seller EU prices (the largest single coverage gain for ES / PT / IT / PL gaps) via blueprint lookups, but it is a different design (marketplace offers, many sellers per card), not a one-shop adapter.
4. Recommend a separate decision on whether a token-based integration is in scope.
5. No effort estimate (not investigated beyond the 401 probes).
