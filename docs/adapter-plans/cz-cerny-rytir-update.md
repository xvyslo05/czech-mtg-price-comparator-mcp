# Cerny rytir storefront migration (verified 2026-11-26)

The legacy PHP site (`www.cernyrytir.cz/index.php3?akce=3`) is gone. `cernyrytir.cz` is a Vue/Quasar SPA (bundle `/assets/index-BL4eqmMX.js`) backed by a JSON API at `https://eshop-api.cernyrytir.eu/`. The adapter (`src/cz_mtg_compare/adapters/cernyrytir.py`) now searches that API.

## Search contract (verified live, anonymous)

- `POST https://eshop-api.cernyrytir.eu/api/public/card/list?eshop_mode=STANDARD`
  - `eshop_mode`: `STANDARD` (shop) or `BUYOUT` (buy-list, unused).
  - Headers: `Content-Type: application/json`. No `Authorization` (the SPA adds `Bearer <keycloak token>` only when logged in; anonymous works).
  - Body (SPA default filter `xD` + pagination; mirrors `CernyRytirAdapter._request_body`):
    `{"extendedFilter": {"cardName": "...", "inStockOnly": bool, "foil": {regular,foil,etched: false}, "rarity": {...false}, "condition": {nm,lp,pl: false}, "color": {...false}, "price": {"min":0,"max":0}, "typeLine": {...false}}, "pagination": {"page":1,"rowsPerPage":100,"rowsNumber":0,"sortBy":"NAME","descending":false}}`
  - Sort values: `NAME`, `PRICE`, `LATEST` (+ `descending`). Empty body returns HTTP 500.
  - `rowsPerPage` accepts arbitrary values (SPA offers 12/24/36/48/0=all); the adapter uses 100.
- Matching is fuzzy: `rowsNumber` for "Lightning Bolt" is 436 (Ball Lightning, Lightning Elemental, ...). With `sortBy=NAME`, exact-substring matches come first (72 of 436), then the fuzzy tail. The adapter pages until a page contains a non-matching row (cap 5 pages) and filters by `query.name in name`. Same holds with `inStockOnly=true`.
- Response: `{"list": [card...], "pagination": {page, rowsPerPage, rowsNumber, ...}}`. One card = one printing; `internalCards[]` = sellable variants (condition/foil/language).
  - card: `name`, `calculatedName` ("KHC-U Sol Ring" = `<SET>-<rarity> <name>`), `cardEditionName`, `language`, `eshopCardId {mtgCardId, internalCardsFoil}`, `collectorNumber`, `scryfallId`, `rarity`, ...
  - internalCard: `productUid` (UUID), `foil` (REGULAR/FOIL/ETCHED), `condition` (NM/LP/PL), `language`, `priceSell`, `priceSellDiscounted` (CZK), `availEshopQty` (e-shop stock), `availStoreQty` (physical store stock, not orderable online), `presale`, `emptyStockMode`, `imageUri`, `imageUuid`.
- Mapping: price = `priceSellDiscounted` (fallback `priceSell`), stock = `availEshopQty`, set code = prefix of `calculatedName`, etched counts as foil, trailing collector-number suffix such as `(1638★)` is stripped from the name, `shop_ref` = `productUid`.
- Product URL (SPA route `MTG_DETAIL_PAGE`): `https://cernyrytir.cz/mtg/detail/<mtgCardId>/<REGULAR|FOIL|ETCHED>?c_uid=<productUid>`. Detail API: `GET /api/public/card/<mtgCardId>/<FOIL>?eshop_mode=STANDARD&eshop_lang=CZ` (200 anonymous).
- Other: `GET api/public/search/autocomplete?query=&eshop_lang=CZ`, `api/public/card/filter-metadata?eshop_mode=`, `api/public/cisel/card-edition/list`.
- Placeholder prices (9999 and other large values) appear on out-of-stock rows; they are dropped by the in-stock filter.
- Fixture: `tests/fixtures/cernyrytir_api_lightning_bolt.json` (real response, page 1, 100 of 436 rows).

## Account features (NOT migrated, unverified live)

Found in the bundle, not exercised:

- Auth is Keycloak (`keycloak-js`): server `https://login.cernyrytir.eu`, realm `cerny_rytir_prod`, public client `eshop-web`. The SPA uses the browser authorization-code flow with PKCE S256 (token endpoint call `grant_type=authorization_code`, `code_verifier`) and then sends `Authorization: Bearer <access_token>` to the API. Whether the direct password grant is enabled for `eshop-web` cannot be known without a real login attempt, so login was not ported.
- Basket (all Bearer token, `eshop_lang=CZ`, `basket_sort=<?>`; value of `basket_sort` not determined):
  - `POST api/public/basket/get?eshop_lang=&basket_sort=&reserve=` body `{basketUid, basketType}`
  - `POST api/public/basket/item/insert?basket_sort=` body `{basketUid, basketType, productUid, quantity, eshopLang}`
  - `POST api/public/basket/item/update?eshop_lang=&basket_sort=`, `DELETE api/public/basket/item/delete?...` (JSON body), `DELETE api/public/basket/<uid>/delete`, `POST api/public/basket/update`, `POST api/public/basket/finalize`
  - `basketType` enum: STANDARD, BUYOUT, CARDMARKET, MANAGER. `basketUid` is kept in browser localStorage; how an anonymous or first basket is created is unknown. Item payload keys for update/delete unknown.
- Wishlist: `POST api/public/product/wantlist/insert?eshop_lang=` `{productUid}`, `api/public/product/avail-info/*`.

Conclusion: ambiguous (Keycloak browser flow, unknown basket bootstrap). The legacy PHP login/cart code was dead against the new site and has been removed.

## Dead legacy code (removed 2026-11-26)

Removed from `cernyrytir.py`: `_parse`, `_parse_group`, `_extract_carovy_kod_for_pridat`, `_split_name_suffix`, `_result_url`, `_request_url`, `login`/`_login_locked`/`_ensure_auth`, `_get_decoded`, `add_to_cart`, `view_cart`, `clear_cart`, `_parse_cart_*`, constants `BASE`, `SEARCH_PATH`, `LOGIN_URL`, `CART_*`, and the instance auth state. Fixtures `cernyrytir_lightning_bolt.html`, `cernyrytir_counterspell_logged_in.html`, `cernyrytir_cart_one_item.html` and the legacy tests were removed with it. `supports_login`/`supports_cart` are now `False`, so the base class raises `AccountFeatureNotSupported`; `base_url` is `https://cernyrytir.cz`.
