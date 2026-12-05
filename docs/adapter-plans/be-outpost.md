# Adapter plan: Outpost Game Centers (Belgium, EUR) - BLOCKED

Date: 2026-11-26. Verdict: **not buildable**. `web.outpost.be` is protected by a Cloudflare WAF block (not a JS challenge or
CAPTCHA) that rejected every ordinary-client request I made. No bypass was attempted (no headless browser, proxy or forged cookies).

## Evidence (plain `curl`, from the project's environment)

| Request | UA | Result |
|---|---|---|
| `GET /magic-the-gathering/singles` | project UA `cz-mtg-compare-mcp/0.1 (+https://github.com/your-org/cz-mtg-compare-mcp)` | 403, 5213 B |
| same | Chrome 130 macOS UA | 403, 5213 B |
| `GET /`, `/help/card-conditions`, `/sitemap.xml`, `/magic-the-gathering/singles?q=lightning+bolt` | Chrome UA + `Accept`/`Accept-Language` | 403, 5574 B each |
| `GET /robots.txt` | Chrome UA | 200, 2676 B (only path served) |

403 body is Cloudflare's block page: `<title>Attention Required! | Cloudflare</title>`, `<h1>Sorry, you have been blocked</h1>`,
`cf-error-details` markup; response headers `server: cloudflare`, `cf-ray` present. Even `/` is blocked, so it is a site-wide
rule (probably bot-score/IP reputation), not something fixable by a header. Consequently the search route, JSON API host,
Algolia/Meilisearch/Typesense keys, pagination and field names could **not** be observed; nothing about the rebuilt site's
data layer is verified beyond the survey's search-engine-indexed claims (157,967 listings; price, set/collector number, foil, stock state).

## Not verified

Search request, API host, fields (name, set, collector number, foil, condition, language, price, quantity, product URL),
pagination, help-page content (blocked too).

## Revisit if

The block is lifted (e.g. shop whitelists the client or the site is reached from a different network), or the shop publishes a
feed/API. Re-test with the project UA first: `curl -sI -A "$UA" https://web.outpost.be/magic-the-gathering/singles`.
No code, fixtures or tests were created for this shop.
