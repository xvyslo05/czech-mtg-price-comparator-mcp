# Chaos Cards (UK, GBP) - adapter plan: BLOCKED, no adapter built

Status 2026-11-26: not implementable with an ordinary HTTP client. No adapter,
tests or fixtures were created.

## Evidence (plain curl, one request per URL)

| URL | User-Agent | Result |
|---|---|---|
| `https://www.chaoscards.co.uk/` | project UA (`cz-mtg-compare-mcp/0.1 ...`) | HTTP 403, 5528 bytes, title "Just a moment..." |
| `https://www.chaoscards.co.uk/` | Chrome 124 on macOS, `Accept-Language: en-GB` | HTTP 403, 5698 bytes, same challenge page |
| `/shop/card-games/magic-the-gathering/singles-magic` | Chrome 124 | HTTP 403, header `cf-mitigated: challenge`, `server: cloudflare` |
| `/search?q=lightning+bolt` | Chrome 124 | HTTP 403, same challenge |
| `/robots.txt` | Chrome 124 | HTTP 200 (only path served) |

The 403 body is the Cloudflare managed challenge (`cType: 'managed'`, script from
`challenges.cloudflare.com`, `critical-ch` client-hint request). Passing it needs
JavaScript execution and a clearance cookie, so it is a JS challenge, not a UA
check. Per task rules no bypass was attempted (no headless browser, proxies or
cookie forging).

## Other findings

- `robots.txt` (seen): `Crawl-delay:3`, and `Disallow:/search/` (also `/quickbuy/`,
  `/basket`, `/acts...`). The shop's own search route is therefore disallowed for
  crawlers even if the challenge were solved; category browsing is not disallowed
  but is also challenged.
- The site search form action, query parameter, and any JSON/autocomplete endpoint
  could not be read: every HTML response was the challenge page. Listing/detail
  fields (title format, "Only N left", stock count, condition text) remain only
  as described in `europe-gap-survey-2026-11.md`, secondhand; they are NOT
  verified by this recon.

## Recommendation

Drop Chaos Cards from the build list unless the shop offers a sanctioned feed
(affiliate/product feed, partner API, `sitemap.xml` is untested because it is
behind the same challenge) or whitelists the project's client. Re-test with plain
curl if the Cloudflare rule changes; the first check is a 200 on the singles
category with the project UA.
