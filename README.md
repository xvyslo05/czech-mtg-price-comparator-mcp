# cz-mtg-compare-mcp

A **Model Context Protocol** server that lets Claude (or any other MCP client) compare **Magic: The Gathering** single-card prices across six Czech shops and fourteen other European shop ids, plus the opt-in Cardmarket (21 shop ids total). 12 are enabled by default; eight are disabled by default (Magic Madhouse, JK Entertainment, Bazaar of Magic, Spellenwinkel, Play-in, Magic Store, Axion Now and Three for One Trading). Ask Claude what something costs — it queries every enabled shop in parallel and returns one normalized, CZK-converted, price-sorted list.

```
You:    Find me the cheapest in-stock Lightning Bolt across the Czech shops.

Claude: (calls search_card)
        → 31 offers found:
          • tolarie:    35 Kč  NM  Battle for Baldur's Gate Extras
          • najada:     49 Kč  NM  Commander Legends: BfBG Extras (Showcase)
          • cernyrytir: 59 Kč  LP  4th Edition (4ED)
          ...
        Cheapest copy is on tolarie.cz at 35 Kč.
```

---

## Table of contents

- [What this is](#what-this-is)
- [Supported shops](#supported-shops)
- [What you can ask Claude](#what-you-can-ask-claude)
- [Setup](#setup) — `uvx`, `pipx`, plain `pip`, or local clone
- [Verify it's working](#verify-its-working)
- [Optional: enable Cardmarket](#optional-enable-cardmarket)
- [Optional: account features (login + cart)](#optional-account-features-login--cart)
- [Configuration reference](#configuration-reference)
- [Troubleshooting](#troubleshooting)
- [How it works under the hood](#how-it-works-under-the-hood)
- [HTTP API (experimental)](#http-api-experimental)
- [Limitations](#limitations)
- [Development](#development)
- [Repo layout](#repo-layout)

---

## What this is

This is an MCP server. MCP is the protocol Claude Desktop (and other clients) use to call external tools. Once configured, Claude can:

- **Search a single card** across six Czech shops plus shops in the UK, Poland, France, Germany, Romania, and Denmark.
- **Optimize a Commander/Standard/Modern decklist** — paste the list in chat, get back either the cheapest cross-shop split (default) or a plan that consolidates into the fewest distinct shops (`strategy="fewest_shops"`, within a 10% price tolerance), plus each shop's solo total.
- **Resolve card names** through Scryfall (canonical name, set/collector#, oracle text, multilingual printed names).
- **Fall back to Cardmarket** for European pricing when CZ shops don't carry a card (optional, requires API credentials).
- **(Web) Save card lists** — on the Card Tutor website a signed-in user with a verified e-mail can save up to 20 named card lists, rename or change them, open one to search it again, and delete it (HTTP API: `/v1/lists`, see below). No background price watching yet.
- **(Optional) Log into a shop and manage your cart** for shops where account features are implemented. Currently: `najada` / `blacklotus` / `tolarie` / `rishada` (full — login + add/view/clear cart) and `untap` (login only). Černý rytíř login/cart is currently disabled (see [Limitations](#limitations)). See [Account features](#optional-account-features-login--cart). Credentials may be plain strings *or* `op://...` 1Password references.

It does **not** place orders or send notifications — cart contents must still be checked out manually on each shop's website.

---

## Supported shops

| Shop                 | Mechanism                              | Covered fields                                |
|----------------------|----------------------------------------|------------------------------------------------|
| `tolarie.cz`         | HTML scrape (server-rendered rows)     | name, edition, condition, foil, stock, price |
| `najada.cz` / `najada.games` | JSON API (`wizardshop.cz`)     | name, edition, set code, condition, language, foil, stock count, price |
| `blacklotus.cz`      | HTML scrape (Shoptet) + detail-page enrichment | name, edition, condition, foil, stock, price |
| `cernyrytir.cz`      | JSON API (`eshop-api.cernyrytir.eu`, anonymous `POST /api/public/card/list`) | name, edition, set code, condition, foil, stock, price |
| `rishada.cz`         | HTML scrape (custom-PHP, tabular)      | name, edition, condition, foil (incl. judge / etched), stock, price |
| `untap.cz`           | HTML scrape (Prestashop)               | name, edition, set code, condition + foil from product reference, stock, price |
| `axionnow.com`       | Shopify JSON (`suggest.json` + per-product `.js`) | name, edition, set code, condition, foil, binary stock, price (GBP→CZK). **Disabled by default** since 2026-12-26 (the shop answers our product requests with HTTP 429) |
| `mtgspot.pl`         | JSON API (`gateway.mtgspot.pl`)        | name, edition, condition, language, foil, stock count, price (PLN→CZK) |
| `boutique.magiccorporation.com` | HTML scrape (Laravel variant forms) | name, edition, NM condition, language (VO/VF), foil, stock count, price (EUR→CZK) |
| `jk-entertainment.de` | HTML scrape (Shopware GA4 dataLayer + aligned product DOM) — **disabled by default** (shop dropped MTG singles) | name, edition, condition, language, foil, stock count, price (EUR→CZK); default variant per listing |
| `bazaarofmagic.eu`   | HTML scrape (Bazaar Games singles tiles) + optional JSON-LD detail | name, edition, NM condition, foil, binary stock, price (EUR→CZK). **Disabled by default** since 2026-12-11 (Cloudflare answers 429 to our honest `User-Agent` after the first request) |
| `spellenwinkel.nl`   | Shared Bazaar Games HTML adapter       | singles fields as above; no MTG singles catalog, so searches legitimately return no offers. **Disabled by default** since 2026-12-11 (same 429 finding) |
| `trader-online.de`   | HTML scrape (OXID single-card tiles)    | name, edition, set code, NM-default condition, language, foil, binary stock, price (EUR→CZK); buylist rows excluded |
| `magicmadhouse.co.uk` | BigCommerce BODL JSON island + optional variant enrichment — **disabled by default** (Cloudflare blocks the client's TLS fingerprint, every search errors) | name, edition, set code, condition when enriched, language, foil, stock, price (GBP→CZK). See [Limitations](#limitations) |
| `magicstore.it`      | WooCommerce: HTML site search (matches the English name) + Store API variations | English and Italian name, edition, condition, language, foil, stock count, price (EUR→CZK); rewritten 2026-12-11 for the shop's new site. **Disabled by default** since 2026-12-21 (the shop answers our server with HTTP 403) |
| `arcanainn.ro`       | Shopify JSON (`suggest.json`)          | name, edition, foil, binary stock, price (RON→CZK); NM assumed |
| `shop.threeforonetrading.com` | Shopify JSON (`suggest.json` + per-product `.js`) | name, edition, condition, foil, boolean stock, price (EUR→CZK). **Disabled by default** since 2026-12-26 (the shop answers our product requests with HTTP 429) |
| `faraos.dk`          | JSON API (`shopws.faraos.dk`)          | name, edition, condition, foil, stock, price (DKK→CZK) |
| `manaleak.com`       | HTML scrape (OpenCart) + bounded detail-page fetches | name, edition, condition, foil, stock, price (GBP→CZK) |
| `play-in.com`        | Next.js server action + detail pages | name, edition, condition, language, foil, stock, price (EUR→CZK). **Disabled by default** since 2026-12-12 (the shop's terms of sale, section 19.1, restrict automated access) |
| `cardmarket.com`     | OAuth1 API (opt-in, **untested live**) | aggregate priceGuide (TREND/AVG/LOW + foil), EUR→CZK — see [Cardmarket section](#optional-enable-cardmarket) |

---

## What you can ask Claude

Once installed, you can talk to Claude in plain Czech or English. Some examples that work well:

> "Najdi mi nejlevnější Lightning Bolt skladem napříč českými obchody."
>
> "How much would this Commander deck cost from each shop separately, and what's the cheapest if I buy across all of them?"  *(then paste the decklist)*
>
> "Show me all foil printings of Sol Ring available right now and where they are."
>
> "Lookup Atraxa, Praetors' Voice on Scryfall and tell me which sets it's printed in."
>
> "Compare prices for the cards in this Pioneer deck — but only from najada and tolarie."
>
> "Compare Lightning Bolt across the Czech shops, MTGSpot, and the other European stores."
>
> "I'd rather place fewer separate orders — optimize this decklist to use the fewest shops possible, even if it costs a bit more."
>
> "Log into najada and add 4× Lightning Bolt at the cheapest price into my cart." *(requires `CZ_MTG_NAJADA_USER` / `_PASS` env vars; see [Account features](#optional-account-features-login--cart))*
>
> "Show me what's currently in my najada cart."

Claude picks the right tool, calls it, and summarises the result.

---

## Setup

You don't need to clone the repo. Pick one of the install methods below, paste the matching JSON into Claude Desktop's config, restart Claude — done. Method **D** is for users who *do* want to clone (development, running unreleased commits).

### Prerequisites

| Requirement       | How to check                          |
|-------------------|---------------------------------------|
| Claude Desktop    | https://claude.ai/download            |
| Python 3.11+      | `python3 --version`                   |
| One of: `uvx`, `pipx`, plain `pip`, or a local clone | see below |

If your `python3` is 3.10 or older, install a newer one: `brew install python@3.12` on macOS, or [python.org](https://www.python.org/downloads/) on any platform.

### Install method A — `uvx` (recommended)

`uv` is a fast Python package manager. `uvx` runs Python apps in isolated environments and caches them. **No clone, no venv, no manual install** — uvx fetches the package and caches it on first run.

**1. Install uv** (one-liner):

```bash
# macOS / Linux
curl -LsSf https://astral.sh/uv/install.sh | sh

# Windows PowerShell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

**2. Find uvx's absolute path** — Claude Desktop doesn't always inherit your shell's `PATH`, so you must give it the full path:

```bash
# macOS / Linux
which uvx
# → /Users/you/.local/bin/uvx   (or /opt/homebrew/bin/uvx)

# Windows PowerShell
(Get-Command uvx).Source
```

**3. Add this to Claude Desktop's config** (see the [config-file location table](#step-add-to-claude-desktops-config-file) below):

```json
{
  "mcpServers": {
    "cz-mtg-compare": {
      "command": "/ABSOLUTE/PATH/TO/uvx",
      "args": ["cz-mtg-compare-mcp"]
    }
  }
}
```

The first time Claude Desktop starts the server, uvx fetches the package from PyPI and installs it (a few seconds). Subsequent starts are instant.

To **upgrade** later, run `uvx --refresh-package cz-mtg-compare-mcp cz-mtg-compare-mcp` once.

### Install method B — `pipx`

`pipx` installs Python apps in isolated venvs and exposes their console scripts on your `PATH`.

**1. Install pipx** (https://pipx.pypa.io/stable/installation/):

```bash
# macOS
brew install pipx && pipx ensurepath

# Linux
python3 -m pip install --user pipx && python3 -m pipx ensurepath

# Windows
python -m pip install --user pipx
python -m pipx ensurepath
```

Reopen your terminal so `PATH` updates take effect.

**2. Install the server**:

```bash
pipx install cz-mtg-compare-mcp
```

**3. Find the absolute path of the installed binary**:

```bash
# macOS / Linux
which cz-mtg-compare-mcp
# → /Users/you/.local/bin/cz-mtg-compare-mcp

# Windows PowerShell
(Get-Command cz-mtg-compare-mcp).Source
```

**4. Add this to Claude Desktop's config**:

```json
{
  "mcpServers": {
    "cz-mtg-compare": {
      "command": "/ABSOLUTE/PATH/TO/cz-mtg-compare-mcp",
      "args": []
    }
  }
}
```

To **upgrade** later: `pipx upgrade cz-mtg-compare-mcp`.

### Install method C — plain `pip`

If you don't want extra tooling, install with system pip and point Claude at the script directly.

```bash
python3 -m pip install --user cz-mtg-compare-mcp

# Find the script
python3 -c "import sysconfig; print(sysconfig.get_path('scripts'))"
# → /Users/you/Library/Python/3.12/bin     (macOS)
# → /home/you/.local/bin                   (Linux)
# → C:\Users\you\AppData\Roaming\Python\Python312\Scripts   (Windows)
```

The full path to the script is `<that-directory>/cz-mtg-compare-mcp`. Then add to Claude Desktop's config:

```json
{
  "mcpServers": {
    "cz-mtg-compare": {
      "command": "/ABSOLUTE/PATH/TO/cz-mtg-compare-mcp",
      "args": []
    }
  }
}
```

To **upgrade** later: `python3 -m pip install --user --upgrade cz-mtg-compare-mcp`.

### Install method D — from a local clone (development / unreleased changes)

Use this when you've cloned the repo and want to run the server from your working copy — useful for developing on the server, testing PRs, or running an unreleased commit.

```bash
git clone https://github.com/cardtutor/czech-mtg-price-comparator-mcp.git
cd czech-mtg-price-comparator-mcp
python3 -m venv .venv
source .venv/bin/activate          # macOS / Linux
# .venv\Scripts\activate           # Windows PowerShell
pip install -e .
```

Then point Claude Desktop at the in-venv interpreter:

```json
{
  "mcpServers": {
    "cz-mtg-compare": {
      "command": "/absolute/path/to/repo/.venv/bin/python",
      "args": ["-m", "cz_mtg_compare"]
    }
  }
}
```

Edits to the source take effect on the next Claude Desktop restart — no rebuild needed thanks to `-e` (editable install).

### Step: add to Claude Desktop's config file

The config file lives at:

| OS       | Path                                                          |
|----------|---------------------------------------------------------------|
| macOS    | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| Windows  | `%APPDATA%\Claude\claude_desktop_config.json`                 |
| Linux    | `~/.config/Claude/claude_desktop_config.json`                 |

If the file doesn't exist yet, create it. If you already have other MCP servers configured, **don't replace the whole file** — add the `"cz-mtg-compare"` entry alongside the existing ones inside the same `"mcpServers"` object.

A complete macOS example using uvx:

```json
{
  "mcpServers": {
    "cz-mtg-compare": {
      "command": "/opt/homebrew/bin/uvx",
      "args": ["cz-mtg-compare-mcp"]
    }
  }
}
```

### Step: restart Claude Desktop

Fully quit Claude Desktop (don't just close the window — use **Cmd+Q** on macOS, or right-click the tray icon → Quit on Windows) and reopen it.

---

## Verify it's working

Open a new chat in Claude Desktop and ask:

> "What MCP tools do you have available?"

You should see at least these tools listed:

- `search_card`
- `optimize_decklist`
- `lookup_card`
- `list_shops`
- `shop_account_capabilities`, `shop_login`, `add_to_cart`, `view_cart`, `clear_cart`, `add_to_watchlist` *(account features — only useful for shops where they're supported; see [the matrix below](#optional-account-features-login--cart))*

Then try a real query:

> "Find Lightning Bolt across all Czech card shops, show me the five cheapest in-stock copies."

Claude will call `search_card`, the server will fan out to every enabled shop in parallel, and Claude will summarise the results.

If something doesn't work, jump to [Troubleshooting](#troubleshooting).

---

## Optional: enable Cardmarket

Cardmarket would give you EU-wide pricing as a fallback for cards Czech shops don't carry. The adapter is implemented and ships with the server, but it's **off by default** and only activates if you provide the four `MKM_*` OAuth1 credentials as environment variables.

> ⚠️ **Untested in production.** As of the last update to this repo, **Cardmarket is not accepting new API access requests** — they've paused signups for the Dedicated App / Personal tier. The adapter was built against their published API spec (request signing verified against the OAuth1 reference, response shape verified against their `/products/find` schema), and unit tests cover the full request/response cycle, but it has not been live-tested end-to-end. If you have an existing Cardmarket API key from before signups were paused, the steps below should work — please open an issue if anything misbehaves.

### 1. Get a Cardmarket dedicated app token (if signups have reopened)

1. Go to https://www.cardmarket.com/en/Magic/Account/API
2. Apply for a **Dedicated App** (Personal/Free tier is enough for read-only price aggregates).
3. After approval, you'll see four values: `App Token`, `App Secret`, `Access Token`, `Access Token Secret`.

### 2. Add them to your Claude Desktop config

Add an `"env"` block alongside `"command"` and `"args"` in your existing entry. With uvx, that looks like:

```json
{
  "mcpServers": {
    "cz-mtg-compare": {
      "command": "/opt/homebrew/bin/uvx",
      "args": ["cz-mtg-compare-mcp"],
      "env": {
        "MKM_APP_TOKEN": "...",
        "MKM_APP_SECRET": "...",
        "MKM_ACCESS_TOKEN": "...",
        "MKM_ACCESS_TOKEN_SECRET": "...",
        "MKM_EUR_TO_CZK": "24.7"
      }
    }
  }
}
```

`MKM_EUR_TO_CZK` is an optional manual override. When omitted, Cardmarket uses the same cached daily CNB EUR rate as the other European adapters (with the static `24.5` fallback). Restart Claude Desktop and Cardmarket offers should start showing up alongside the Czech shops; verify with `list_shops`.

### What the adapter does and doesn't cover

- **Covered**: `/products/find?search=<name>&idGame=1` with OAuth1 HMAC-SHA1 signing, `priceGuide` parsing (TREND / AVG / LOW with LOW fallback), foil variants surfaced as separate offers, EUR→CZK conversion, `set_code` / `edition` filtering, max-results truncation, missing-key tolerance.
- **Not covered**: per-seller article listings (`/articles/{idProduct}` — requires a paid Trader-tier API key, ~€20/year). The Free/Personal tier only exposes aggregate priceGuide data, so cardmarket offers come back without specific condition / language / seller info — `condition` is `UNKNOWN` and `stock_qty` defaults to 1 with `stock_exact=false` (priceGuide implies sellers exist but doesn't quantify them).
- **Behaviour without credentials**: if any of the four `MKM_*` env vars is missing or empty, the adapter is silently dropped from the default adapter list — no startup errors, no failed auth requests, just no `cardmarket` entries in `list_shops`.

---

## Optional: account features (login + cart)

In addition to anonymous price comparison, the server can **log into individual shops on your behalf** and manage the contents of your cart there. Useful when Claude has already picked the cheapest split — instead of clicking through every offer URL manually, you can ask Claude to add them straight into the shop's cart, then check out yourself on the shop's website.

This is **opt-in per shop**. The server has no credentials by default and never tries to log in unless you explicitly configure them.

> ⚠️ **Read this before enabling.** You are storing shop passwords in your local Claude Desktop config (or your 1Password vault). The MCP server will use them to make authenticated requests on your behalf. Use a unique password per shop; consider whether each shop's Terms of Service permit automated cart manipulation; and remember that any `search_card` call made after a successful login goes out with your session cookie attached, so the shop can correlate those searches with your account.

### Per-shop capability matrix

| Shop          | Login | Cart (add / view / clear) | Watchlist |
|---------------|-------|---------------------------|-----------|
| `najada`      | ✅    | ✅                        | ❌ (planned) |
| `blacklotus`  | ✅    | ✅                        | ❌        |
| `tolarie`     | ✅    | ✅                        | ❌ (planned) |
| `untap`       | ✅    | ⛔ disabled (each login starts a fresh checkout — items don't persist) | ❌ |
| `cernyrytir`  | ⛔ disabled (new site uses Keycloak browser login; not ported) | ⛔ disabled | ❌ |
| `rishada`     | ✅    | ✅                        | ❌        |
| `axionnow`    | ❌    | ❌                        | ❌        |
| `mtgspot`     | ❌    | ❌                        | ❌        |
| `magiccorporation` | ❌ | ❌                      | ❌        |
| `jkentertainment` | ❌ | ❌                       | ❌        |
| `bazaarofmagic` | ❌  | ❌                        | ❌        |
| `spellenwinkel` | ❌  | ❌                        | ❌        |
| `traderonline` | ❌   | ❌                        | ❌        |
| `magicmadhouse` | ❌  | ❌                        | ❌        |
| `magicstore` | ❌     | ❌                        | ❌        |
| `arcanainn` | ❌ | ❌ | ❌ |
| `threeforone` | ❌ | ❌ | ❌ |
| `faraos` | ❌ | ❌ | ❌ |
| `manaleak` | ❌ | ❌ | ❌ |
| `playin` | ❌ | ❌ | ❌ |
| `cardmarket`  | ❌    | ❌                        | ❌        |

Each shop's account flow has to be reverse-engineered separately, so the supported set grows shop-by-shop. The `shop_account_capabilities` MCP tool reports this matrix at runtime including whether credentials are currently configured — ask Claude *"which shops can I log into?"*.

### Configuring credentials

Each shop reads its credentials from two env vars, set in your Claude Desktop config under the server's `"env"` block:

```
CZ_MTG_<SHOP>_USER   # username or email (depending on shop)
CZ_MTG_<SHOP>_PASS   # password
```

Shop ids match those used everywhere else (`najada`, `tolarie`, …); the variables are read for any shop id, but only the account-capable shops use them. `CZ_MTG_<SHOP>_PASSWORD` is never read; the web startup guard refuses it anyway. Example using the uvx setup:

```json
{
  "mcpServers": {
    "cz-mtg-compare": {
      "command": "/opt/homebrew/bin/uvx",
      "args": ["cz-mtg-compare-mcp"],
      "env": {
        "CZ_MTG_NAJADA_USER": "alice@example.com",
        "CZ_MTG_NAJADA_PASS": "your-najada-password",
        "CZ_MTG_BLACKLOTUS_USER": "alice@example.com",
        "CZ_MTG_BLACKLOTUS_PASS": "your-blacklotus-password",
        "CZ_MTG_UNTAP_USER": "alice@example.com",
        "CZ_MTG_UNTAP_PASS": "your-untap-password",
        "CZ_MTG_TOLARIE_USER": "alice",
        "CZ_MTG_TOLARIE_PASS": "your-tolarie-password",
        "CZ_MTG_RISHADA_USER": "alice",
        "CZ_MTG_RISHADA_PASS": "your-rishada-password"
      }
    }
  }
}
```

If one var of a pair is set and the other isn't, you'll get an explicit `CredentialError` on the first login attempt for that shop — silent partial-config is rejected. Both vars missing means the shop is just treated as "no credentials" (the read-only search adapter keeps working).

### Using 1Password instead of putting passwords in config

Either env var value may be a **1Password secret reference** of the form `op://Vault/Item/Field`. On first use, the server shells out to the [1Password CLI](https://developer.1password.com/docs/cli) (`op`) to resolve it and caches the result in-process — so each `op read` happens at most once per server run.

```json
{
  "env": {
    "CZ_MTG_NAJADA_USER": "op://Personal/Najada/username",
    "CZ_MTG_NAJADA_PASS": "op://Personal/Najada/password"
  }
}
```

Requirements:

1. The [`op` CLI](https://developer.1password.com/docs/cli/get-started) is installed and on the PATH visible to Claude Desktop. (Same `PATH` caveat as `uvx` — Claude Desktop may not inherit your shell PATH; if `op read` resolution fails, the error message will say so.)
2. You're signed into 1Password (`op signin`) **or** have biometric / system-auth integration enabled so non-interactive `op read` calls succeed.
3. Each `op://` reference resolves to a non-empty value (an empty value is rejected with a clear error).

You can mix the two forms — e.g. literal `_USER` and `op://` `_PASS` — freely.

### What Claude can actually do

Once configured, ask Claude things like:

> "Add four copies of Lightning Bolt from najada into my cart — pick the cheapest in-stock copies."
>
> "What's in my najada cart right now?"
>
> "Empty my najada cart, I'm starting over." *(asks for confirmation; `clear_cart` is destructive)*

Under the hood Claude calls:

- `shop_account_capabilities()` — discover what's supported and what's configured
- `shop_login(shop="najada")` — eager-login if needed; otherwise the cart tools log in lazily
- `add_to_cart(shop, shop_ref, count=N)` — `shop_ref` is the per-shop product/article id that appears on every `Offer` returned by `search_card` / `optimize_decklist`. Pass it through verbatim (it's a UUID for najada, a numeric id for tolarie / rishada). If you don't have a `shop_ref` yet, run `search_card` first. For rishada, `count` is clamped to the row's available stock by the server, so a request for more than is available silently adds the maximum the shop has.
- `view_cart(shop)` — return the shop's current cart contents (when a shop answers with something other than JSON where JSON is expected, an empty `items` list with a `note`)
- `clear_cart(shop)` — delete every item from the shop's cart (returns `{"removed_items": N}`)
- `add_to_watchlist(shop, shop_ref)` — only on shops that support it (none today; placeholder for follow-up PRs)

Sessions live in-process for the lifetime of the MCP server. If the cached token ever expires server-side, the next cart call transparently re-logs in and retries once before surfacing an error — you don't need to call `shop_login` manually.

### Known limitations

- **najada watchlist (`own-wantlist-items` / `own-shopping-list-items`) is not wired up yet** — the endpoints exist but require an authenticated session to inspect the schema, and the nested-product shape is non-trivial. Planned for a follow-up PR.
- **untap cart is disabled even though it works.** untap's Prestashop install starts a brand-new checkout on every login. Items added by this MCP server during a Claude Desktop session disappear the moment the user logs in again (whether through this server or in a browser). The cart code is kept around so a future PR can flip `supports_cart` back on if untap migrates to a session-spanning cart, but exposing it today would just confuse users — the cart-add API call returns success but the cards never materialise on the user's account.
- **Redirects and large responses are refused.** A shop that starts redirecting to another site, or serves a page above 8 MiB, shows as failed until the adapter is updated; login requests do not follow redirects.
- **No checkout.** The server stops at "items are in your cart"; finalizing the order, choosing shipping, paying — all still happens manually on the shop's website. By design.

---

## Configuration reference

| Environment variable          | Purpose                                            | Default |
|-------------------------------|----------------------------------------------------|---------|
| `MKM_APP_TOKEN`               | Cardmarket OAuth1 app token                        | unset (Cardmarket disabled) |
| `MKM_APP_SECRET`              | Cardmarket OAuth1 app secret                       | unset |
| `MKM_ACCESS_TOKEN`            | Cardmarket OAuth1 access token                     | unset |
| `MKM_ACCESS_TOKEN_SECRET`     | Cardmarket OAuth1 access token secret              | unset |
| `MKM_API_BASE`                | Override Cardmarket API base URL                   | `https://api.cardmarket.com/ws/v2.0/output.json` |
| `MKM_EUR_TO_CZK`              | Cardmarket-only manual EUR → CZK override — when set, disables the live CNB rate for Cardmarket | unset (CNB; static fallback `24.5`) |
| `CZ_MTG_EUR_TO_CZK`           | Manual EUR → CZK override — when set, disables the live CNB rate for that currency | unset (CNB; static fallback `24.5`) |
| `CZ_MTG_GBP_TO_CZK`           | Manual GBP → CZK override — when set, disables the live CNB rate for that currency | unset (CNB; static fallback `28.5`) |
| `CZ_MTG_PLN_TO_CZK`           | Manual PLN → CZK override — when set, disables the live CNB rate for that currency | unset (CNB; static fallback `5.8`) |
| `CZ_MTG_RON_TO_CZK`           | Manual RON → CZK override — when set, disables the live CNB rate for that currency | unset (CNB; static fallback `4.6`) |
| `CZ_MTG_DKK_TO_CZK`           | Manual DKK → CZK override — when set, disables the live CNB rate for that currency | unset (CNB; static fallback `3.3`) |
| `CZ_MTG_FX_CACHE`             | Override daily CNB-rate on-disk cache directory    | `~/.cache/cz-mtg-compare/fx/` |
| `CZ_MTG_SCRYFALL_CACHE`       | Override Scryfall on-disk cache directory          | `~/.cache/cz-mtg-compare/scryfall/` |
| `CZ_MTG_DISABLED_SHOPS`       | Comma-separated, case-insensitive list of shop IDs to drop at startup (e.g. `blacklotus,untap`) | unset |
| `CZ_MTG_MAX_UNIQUE_CARDS`     | Hard cap on unique cards per `optimize_decklist` call (one HTTP request per unique card per shop). Invalid / non-positive values are ignored | `100` |
| `CZ_MTG_OPTIMIZE_CONCURRENCY` | How many cards the decklist optimizer searches at once (each fans out to all shops). Positive integer; an invalid value fails startup | `6` |
| `CZ_MTG_CONSOLIDATE_TOLERANCE_PCT` | How much extra (in %) the `fewest_shops` strategy may pay vs. the cheapest-split total in exchange for consolidating into fewer shops. Integer percent; invalid / non-positive values are ignored | `10` |
| `CZ_MTG_SHOP_FAILURE_THRESHOLD` | Consecutive shop-fault searches (transport errors, HTTP 5xx/429) after which a shop's circuit breaker opens and the shop is skipped. Positive integer; an invalid value fails startup | `3` |
| `CZ_MTG_SHOP_COOLDOWN_S` | Seconds an open shop stays skipped before one trial request probes it again. Positive number; an invalid value fails startup | `900` |
| `CZ_MTG_HOST_MIN_INTERVAL` | Minimum seconds between two request starts per shop host, as `host=seconds,host=seconds` (e.g. `axionnow.com=1,untap.cz=0`); a leading `www.` is ignored and `0` turns pacing off for a host. Overrides the defaults: `0.5` s for `axionnow.com`, `shop.threeforonetrading.com` and `magicstore.it`, `0.25` s for `gateway.mtgspot.pl` and `untap.cz`, none elsewhere. An invalid value fails startup | see description |
| `CZ_MTG_NAJADA_USER` / `CZ_MTG_NAJADA_PASS`         | Najada (`wizardshop.cz`) account credentials for login + cart. Literal or `op://...` 1Password reference. See [Account features](#optional-account-features-login--cart) | unset (login disabled for najada) |
| `CZ_MTG_BLACKLOTUS_USER` / `CZ_MTG_BLACKLOTUS_PASS` | Blacklotus account credentials for login + cart | unset (login disabled for blacklotus) |
| `CZ_MTG_UNTAP_USER` / `CZ_MTG_UNTAP_PASS`           | Untap (Prestashop) account credentials for login + cart | unset (login disabled for untap) |
| `CZ_MTG_TOLARIE_USER` / `CZ_MTG_TOLARIE_PASS`       | Tolarie account credentials for login + cart | unset (login disabled for tolarie) |
| `CZ_MTG_CERNYRYTIR_USER` / `CZ_MTG_CERNYRYTIR_PASS` | Černý rytíř account credentials. Currently unused: login/cart is disabled for cernyrytir | unset |
| `CZ_MTG_RISHADA_USER` / `CZ_MTG_RISHADA_PASS`       | Rishada account credentials for login + cart | unset (login disabled for rishada) |
| `CZ_MTG_DATABASE_URL`         | SQLAlchemy URL for the web app's database. Production runs SQLite on one VPS, e.g. `sqlite+aiosqlite:////var/lib/cardtutor/app.db` (WAL mode, 5 s busy timeout and `synchronous=NORMAL` are set on connect). Postgres (`postgresql+asyncpg://user:pass@host/dbname`) stays supported but is unverified. The MCP server doesn't use this. **Required in production** (see the startup guard below) | `sqlite+aiosqlite:///:memory:` (dev / tests only) |
| `CZ_MTG_CONTACT`              | URL or e-mail put into the default `User-Agent` (`CardTutor/<version> (+<contact>)`) sent to every shop and Scryfall (no adapter pretends to be a browser). A value with control characters is ignored | project homepage from `pyproject.toml` |
| `CZ_MTG_DATABASE_ECHO`        | Log all SQL emitted by the web app's engine (debug) | `false` |
| `CZ_MTG_SESSION_COOKIE_NAME`  | Cookie name carrying the opaque session id (the database stores only its SHA-256; existing session ids are rehashed by migration `0009`, and with the switch to `__Host-` names on Secure cookies users sign in once more). An explicit value always wins | `__Host-cz_session` with Secure cookies and no `CZ_MTG_COOKIE_DOMAIN`, else `cz_session` |
| `CZ_MTG_CSRF_COOKIE_NAME`     | Cookie name carrying the CSRF token (readable by JS by design). An explicit value always wins | `__Host-cz_csrf` with Secure cookies and no `CZ_MTG_COOKIE_DOMAIN`, else `cz_csrf` |
| `CZ_MTG_SESSION_TTL_SECONDS`  | Session lifetime in seconds; invalid / non-positive values fall back to the default | `2592000` (30 days) |
| `CZ_MTG_ANON_SESSION_TTL_SECONDS` | Lifetime of sessions without a user (anonymous visitors, OAuth start); the cookie `Max-Age` matches. Login and signup rotate to a full-length session. Positive integer; an invalid value fails startup | `7200` (2 h) |
| `CZ_MTG_COOKIE_SECURE`        | Whether session/CSRF cookies require HTTPS. Set to `false` for local dev over plain HTTP. Only `1`, `true`, `yes`, `on` (any case) count as true: any other set value, including a typo, turns it off | `true` |
| `CZ_MTG_COOKIE_SAMESITE`      | SameSite flag for both cookies. One of `lax`, `strict`, `none`   | `lax` |
| `CZ_MTG_COOKIE_DOMAIN`        | Cookie Domain attribute. Leave unset for host-only cookies       | unset |
| `CZ_MTG_EMAIL_VERIFY_TTL_SECONDS` | Email-verification token lifetime in seconds. Invalid / non-positive values fall back to the default | `86400` (24h) |
| `CZ_MTG_PASSWORD_RESET_TTL_SECONDS` | Password-reset token lifetime in seconds. Invalid / non-positive values fall back to the default | `3600` (1h) |
| `CZ_MTG_SMTP_HOST`            | SMTP server. Mail is sent over SMTP only when this and `CZ_MTG_SMTP_FROM` are both set; otherwise links are logged | unset |
| `CZ_MTG_SMTP_PORT`            | SMTP port. Non-integer values raise at startup | `587` (`465` when security is `ssl`) |
| `CZ_MTG_SMTP_USER`            | SMTP login user; `login` is called only when set | unset |
| `CZ_MTG_SMTP_PASSWORD`        | SMTP login password (never logged)                               | unset |
| `CZ_MTG_SMTP_FROM`            | `From` address of outbound mail                                  | unset |
| `CZ_MTG_SMTP_SECURITY`        | `starttls`, `ssl` (implicit TLS) or `none`; other values raise at startup | `starttls` |
| `CZ_MTG_TRUSTED_PROXIES`      | `cz-mtg-compare-web` only: comma-separated IPs/CIDRs whose `X-Forwarded-For` is trusted for the client address (rate limits). Use `*` only if the app port is not publicly reachable; the proxy must overwrite the header | `127.0.0.1` |
| `CZ_MTG_PUBLIC_BASE_URL`      | Origin used when building links in outbound mail, Google's OAuth redirect URI and Stripe Checkout/Portal return URLs. Required for the web app: it refuses to start when unset (no default; `http://localhost:8080` is only the mail-link fallback when settings objects are injected) | unset |
| `CZ_MTG_RATE_SEARCH_PER_MINUTE` | Web API: per-client-host, per-process limit shared by search / compare / lookup / autocomplete / prints. `GET /v1/auth/csrf` (fetched before every write by the web client) has its own bucket with this limit. `POST /v1/decklists/check` has its own bucket with the `CZ_MTG_RATE_OPTIMIZE_PER_MINUTE` limit. Positive integer; invalid values raise at startup | `60` |
| `CZ_MTG_RATE_AUTH_PER_MINUTE` | Web API: limit shared by login / signup / email verification / password forgot, reset, change / logout / account delete / email verification request and confirm / billing checkout, checkout confirm and portal / feedback, plus the Google sign-in start and callback routes (`GET /v1/auth/oauth/google/start`, `.../callback`); `POST /v1/billing/webhook` is unlimited (Stripe signs it) | `10` |
| `CZ_MTG_RATE_OPTIMIZE_PER_MINUTE` | Web API: limit shared by `/v1/decklists/optimize` and `/optimize/stream` (bucket `optimize`); `POST /v1/decklists/check` has its own bucket with the same limit | `3` |
| `CZ_MTG_RATE_LISTS_PER_MINUTE` | Web API: limit for creating and changing saved lists (`POST /v1/lists`, `PATCH /v1/lists/{id}`; own bucket, each parses up to 100 000 characters). Positive integer; invalid values raise at startup | `10` |
| `CZ_MTG_RATE_IMAGES_PER_MINUTE` | Web API: limit for `POST /v1/cards/images` (own bucket `images`, one request covers up to 100 names). Positive integer; invalid values raise at startup | `30` |
| `CZ_MTG_RATE_META_PER_MINUTE` | Web API: limit shared by the cheap read routes `/v1/quota`, `/v1/auth/me`, `/v1/auth/whoami`, `/v1/account/searches`, `/v1/config`, `/v1/fx`, `/v1/shops`, `/v1/shops/catalog`, `/v1/shops/capabilities`, `/v1/billing/plans`, `/v1/billing/subscription`, and `GET`/`DELETE` of `/v1/lists` and `/v1/lists/{id}` (`/v1/health` is unlimited). Positive integer; invalid values raise at startup | `120` |
| `CZ_MTG_MAX_BODY_BYTES`       | Web API: largest accepted request body; bigger ones get `413 {"detail": "request too large"}` (checked via `Content-Length` and while a chunked body streams). Positive integer; invalid values raise at startup | `524288` |
| `CZ_MTG_RATE_MAX_KEYS`        | Web API: max distinct client keys tracked by the limiter; when full, the least recently used key is evicted (a new client is never rejected for it) | `10000` |
| `CZ_MTG_QUOTA_ENABLED`        | Web API: daily search quota master switch (`false`/`0`/`no`/`off` disable; then no quota counting, no shop restriction and no card cap, but bulk endpoints still need a login (`401`) and a verified e-mail (`402 plan_required`)) | `true` |
| `CZ_MTG_QUOTA_ANON_PER_DAY`   | Web API: units per day without login: distinct cards plus distinct bulk lists (positive integer; invalid values raise at startup) | `2` |
| `CZ_MTG_QUOTA_FREE_PER_DAY`   | Web API: units per day (distinct cards plus distinct bulk lists) for logged-in, email-verified free accounts | `10` |
| `CZ_MTG_QUOTA_ANON_ATTEMPTS_PER_DAY` | Web API: card searches (`/v1/cards/compare`, `/v1/cards/search`) plus bulk searches (`/v1/decklists/optimize`, `/optimize/stream`) an anonymous caller (IP) may start per quota day, whether or not they are charged (free repeats and searches without offers count; `/v1/decklists/check` does not). Over it: `429` `{"detail": "too many searches today", "code": "attempts_exceeded"}` with `Retry-After` until the quota day resets (`402 quota_exceeded` still wins when the charged limit is hit first). In memory, resets on restart, off with `CZ_MTG_QUOTA_ENABLED=false`. Positive integer; an invalid value fails startup | `20` |
| `CZ_MTG_QUOTA_ATTEMPTS_PER_DAY` | Web API: the same attempts cap for logged-in users (per user id) | `300` |
| `CZ_MTG_MAIL_DAILY_BUDGET`    | Web API: verification and password-reset mails the process sends per UTC day. When spent, `POST /v1/auth/signup` answers `503` `{"detail": "signup temporarily unavailable"}` before creating the account; `/v1/auth/verify/request` and `/v1/auth/password/forgot` keep their normal responses but send nothing (a WARNING is logged). In memory, resets on restart. Positive integer | `500` |
| `CZ_MTG_SIGNUP_PER_IP_PER_DAY` | Web API: accounts one client address (same HMAC subject as the quota) may create per UTC day; over it `429` `{"detail": "too many signups"}` with `Retry-After`. In memory, resets on restart. Positive integer | `5` |
| `CZ_MTG_FEEDBACK_PER_SENDER_PER_DAY` | Web API: feedback messages per sender (user id when logged in, else the address subject) per UTC day, checked before the global caps; over it `429` with `Retry-After` until midnight UTC. In memory, resets on restart. Positive integer | `5` |
| `CZ_MTG_QUOTA_ANON_SHOPS`     | Web API: comma-separated shop ids anonymous callers may search (unknown id or empty list raises at startup) | `cernyrytir` |
| `CZ_MTG_QUOTA_FREE_SHOPS`     | Web API: comma-separated shop ids verified free accounts may search (same validation) | `cernyrytir,rishada,mtgspot` |
| `CZ_MTG_BETA_FREE_PREMIUM`    | Web API, open beta switch (`true`/`false`): verified free accounts get Premium's `daily_searches`, all shops and `bulk_max_cards`; the tier stays `free` (name, price, `ads` unchanged). `CZ_MTG_QUOTA_FREE_PER_DAY` / `CZ_MTG_QUOTA_FREE_SHOPS` still win when set. Anonymous and unverified callers are unchanged. `GET /v1/config` reports it as `beta` | `false` |
| `CZ_MTG_QUOTA_TZ`             | Web API: IANA time zone defining the quota day (reset at local midnight) | `Europe/Prague` |
| `CZ_MTG_QUOTA_HASH_SECRET`    | Web API: secret for HMAC-hashing client IPs in anonymous quotas. Required in production (any long random string, same on all workers); unset = random per process | random |
| `CZ_MTG_FEEDBACK_GITHUB_TOKEN` | Web API: GitHub token used to mirror feedback as issues (never logged). The mirror runs only when this and the repo are both set | unset |
| `CZ_MTG_FEEDBACK_GITHUB_REPO` | Web API: `owner/repo` that receives the mirrored issues (label `feedback`); a malformed value raises at startup | unset |
| `CZ_MTG_STRIPE_SECRET_KEY`    | Web API: Stripe secret key; with the webhook secret it enables subscriptions (see [`docs/billing.md`](docs/billing.md)) | unset |
| `CZ_MTG_STRIPE_WEBHOOK_SECRET` | Web API: signing secret (`whsec_...`) of the `/v1/billing/webhook` endpoint | unset |
| `CZ_MTG_BILLING_DEV_FAKE`     | Web API, local development only: fake billing provider. Refused unless `CZ_MTG_PUBLIC_BASE_URL` is explicitly set to `localhost` / `127.0.0.1` / `::1`; ignored when Stripe keys are set | unset |
| `CZ_MTG_OAUTH_GOOGLE_CLIENT_ID`     | OAuth 2.0 client id from Google Cloud Console. When unset, `/v1/auth/oauth/google/start` returns `503` instead of crashing | unset (Google sign-in disabled) |
| `CZ_MTG_OAUTH_GOOGLE_CLIENT_SECRET` | OAuth 2.0 client secret matching the client id above | unset |
| `CZ_MTG_OAUTH_GOOGLE_REDIRECT_URI`  | Override the callback URL (must match a redirect URI registered in the console) | `{PUBLIC_BASE_URL}/v1/auth/oauth/google/callback` |

### Disabling individual shops

Three ways, in increasing scope:

1. **Per-call allow-list**: tell Claude which shops you DO want.
   > "Only check tolarie and najada for this card."

   Claude passes `shops=["tolarie", "najada"]` to `search_card` / `optimize_decklist`.

2. **Per-call deny-list** (opt-out): tell Claude which shops you DON'T want.
   > "Search Lightning Bolt everywhere except blacklotus."

   Claude passes `exclude_shops=["blacklotus"]`. Combines with `shops`: the deny-list is applied AFTER the allow-list, so an explicit deny always wins. Excluded shops also disappear from `per_shop_bundles` in the optimizer's output.

3. **Server-wide opt-out** via env var. Add `CZ_MTG_DISABLED_SHOPS` to your Claude Desktop config — comma-separated, case-insensitive — and those shops are dropped from the default adapter list at startup. Useful if you have a standing reason to never query a particular shop (bad past experience, slow responses, etc.):

   ```json
   {
     "mcpServers": {
       "cz-mtg-compare": {
         "command": "/opt/homebrew/bin/uvx",
         "args": ["cz-mtg-compare-mcp"],
         "env": {
           "CZ_MTG_DISABLED_SHOPS": "blacklotus,untap"
         }
       }
     }
   }
   ```

   Unknown shop names in the env var are silently ignored, so a typo can't brick the server.

---

## Troubleshooting

**Tools don't appear in Claude Desktop after restart.**
- Make sure the path in `command` is **absolute**. Claude Desktop usually doesn't inherit your shell's `PATH`, so a bare `uvx` or `cz-mtg-compare-mcp` will fail to launch.
- Open Claude Desktop's developer tools (macOS: `Cmd+Option+I` while focused on the chat) and check the console for MCP server errors.
- Try running the server manually:
  - uvx: `uvx cz-mtg-compare-mcp`
  - pipx / pip: `cz-mtg-compare-mcp`
  - local clone: `.venv/bin/python -m cz_mtg_compare`

  It should hang waiting for stdin input — that's correct behaviour. Press `Ctrl+C` to exit.

**`ModuleNotFoundError: No module named 'cz_mtg_compare'`.**
- The install didn't complete. Re-run your install command (`pipx install ...` or `python3 -m pip install --user ...`) and confirm it finishes without errors.

**uvx hangs or times out the first time Claude Desktop starts the server.**
- First-time installs take a few seconds while uvx fetches the package + its dependencies from PyPI. Subsequent starts are instant. If it consistently fails, run the manual command above from a terminal to see the underlying error.

**`Event loop is closed` errors during testing.**
- Already handled by `tests/conftest.py`. If you see it elsewhere, the shared `httpx.AsyncClient` was bound to a now-closed loop — call `cz_mtg_compare.http_client.close_client()` between event-loop boundaries.

**One shop's results are missing or stale.**
- Each shop's last-call status is exposed via the `list_shops` tool. Ask Claude:
  > "Run list_shops and tell me if any shop is failing."
- Results are cached for 10 minutes; results older than that get auto-refreshed.

**Cardmarket returns nothing.**
- Run `list_shops` and check if `cardmarket` is included. If it isn't, the credentials weren't loaded — verify the `env` block in your Claude Desktop config and that you fully restarted Claude Desktop (Cmd+Q, not just close window).

**Search returns offers that don't match the card I asked about.**
- Some Czech shops' search engines are loose with substring matching. If you're querying a card with a common word in its name (e.g. "Lightning"), narrow down with `edition=...`. Ask Claude:
  > "Search for Lightning Bolt, but only from the Strixhaven set."

---

## How it works under the hood

```
                          ┌────────────────────┐
   Claude Desktop  ◄────► │  MCP server (stdio)│
                          │  cz_mtg_compare    │
                          └─────────┬──────────┘
                                    │  fans out in parallel
                                    │
           ┌────────────────────────┴────────────────────────┐
           │                                                 │
           ▼                                                 ▼
   Czech adapters                                    European adapters
   tolarie · najada · blacklotus                     mtgspot
   cernyrytir · rishada · untap                      magiccorporation
                                                     traderonline
                                                     arcanainn · faraos · manaleak
           │                                                 │
           └────────────────────────┬────────────────────────┘
                                    │
                              cardmarket (opt-in)
                                    │
                                    ▼
                         normalized Offer[] sorted by price_czk
```

- A single `search_card` call dispatches to every adapter concurrently, with per-host concurrency capped at 3 and a 20-second timeout per shop.
- Per-shop circuit breaker: after `CZ_MTG_SHOP_FAILURE_THRESHOLD` (3) consecutive failed searches a shop is skipped for `CZ_MTG_SHOP_COOLDOWN_S` (15 minutes) and reported in `shops[]` with `error.code="unavailable"` (`/v1/shops` shows it as not ok). Skipped shops do not make a search `partial`; the status is computed over the shops actually queried. After the cooldown one trial request decides: success closes the breaker, failure reopens it (for only 60 seconds when the card name was not confirmed); requests that arrive during the trial wait for it (at most 20 seconds) instead of being skipped. A success resets the failure count, and a late success of a request that was already running when the breaker opened closes it too. Only searches for a card name Scryfall confirmed can count as failures (successes always count), and of those only shop faults: transport errors (connect/read timeouts, protocol errors) and HTTP 5xx or 429. Other 4xx, parse errors and our own 20-second timeout depend on the query or our load, so they are neutral (they neither count nor reset the counter, and a neutral trial just releases it). A search with several name variants counts once: any success wins, else any shop fault. Local outage rule: when a search covers two or more shops and every failure is a transport error (connect or read failure without any HTTP response) while no shop answered at all since the request was sent (checked once the other shops of the search have finished fetching), the cause is more likely our own network than the shops, so those failures do not count toward the breaker. Cache hits never touch the breaker; a search served entirely from cache still works while a shop is open.
- Per-host pacing: besides the 3-connection cap, `CZ_MTG_HOST_MIN_INTERVAL` spaces request starts on the same host (Shopify shops and a few others by default). On HTTP 429 the shared client reads `Retry-After` (seconds or date, 5 s when missing, at most 30 s) and holds new requests to that host until it has passed. The shared client follows at most 5 redirects, only over https and within the same site (a subdomain and its parent count as one), refuses response bodies above 8 MiB and does not log outgoing URLs. A 429 whose host has such a pause does not count toward the circuit breaker, and failures within 5 s of the last counted failure of a shop (one wave of concurrent card searches) count once, so a burst cannot open the breaker by itself; three failures spaced further apart still do.
- Axion Now (disabled by default) uses a bounded two-stage Shopify lookup: predictive search finds at most 10 product handles, then the adapter fetches each handle's `.js` variants under the same per-host concurrency cap.
- Černý rytíř is searched through the shop's JSON API (anonymous `POST https://eshop-api.cernyrytir.eu/api/public/card/list?eshop_mode=STANDARD`); the old PHP storefront and its login/cart code were removed on 2026-11-26. See `docs/adapter-plans/cz-cerny-rytir-update.md`.
- Three for One Trading (disabled by default) uses the same bounded Shopify pattern as Axion Now. Manaleak parses its OpenCart result page and makes a bounded number of detail-page fetches. Play-in uses a Next.js server action plus detail pages.
- Exact-name filtering: shop searches are substring/fuzzy, so when the searched name is an exact Scryfall card name (e.g. `Tundra`), `search_card` and the web compare endpoint keep only offers for that card and drop others whose name merely contains it (`Tundra Wolves`, `Tundra Fumarole`, `Zootopia - Tundratown`). A misspelt name is resolved first (see `GET /v1/cards/compare`): `compare_card` fuzzy-resolves it on Scryfall when the hit is similar enough, searches shops under the canonical name and sets `requested_name` on the result. Name comparison folds the ligatures Æ/æ to `ae` and Œ/œ to `oe` (`Æther Vial` = `Aether Vial`). A shop's decorations are ignored when comparing names: `(...)` / `[...]` groups (`Tundra (GD)`, `Sol Ring (V.3)`) and a trailing ` - ...` / ` | ...` tail (`Tundra - Promo Pack`); the card's printed names in other languages (e.g. `Blitzschlag`) also match. Names Scryfall cannot resolve (partial or misspelt names, a token, a Scryfall outage) keep only offers that plainly carry the typed name, as in the decklist optimizer: `lightning` no longer returns `Chain Lightning` or `Ball Lightning`, while an exact typed name that Scryfall failed to resolve still returns its own offers. The filter works on names only, so another game's card with an identical name cannot be told apart. The decklist optimizer applies the same filter (see below).
- **Central edition filter**: shops word the same set differently (`Revised`, `Revised Edition`, `Revised - 3th Edition`, `Strixhaven: Mystical Archive`), so `search_card` and the web compare endpoint do not pass `edition` to the shops (which also keeps the per-shop cache shared with plain searches) but filter the offers afterwards. The wanted text and each offer's edition are normalized (case and accents folded, `&` = `and`, punctuation and apostrophes read as spaces, `first`..`tenth` = `1st`..`10th`, `3th` = `3rd`, `Revised` = `3rd`, the words `edition`, `the`, `magic`, `mtg` dropped) and an offer matches when the wanted words appear as a contiguous run in its edition, or when its set code equals the wanted text or a set code of that edition among the card's Scryfall printings (cached; if that lookup is slow or fails, only the names are compared). `Revised Edition` therefore matches `Revised`, `3rd Edition` and set code `3ED`, but not `Fourth Edition`; `Commander Legends` does not match `Commander 2021`.
- Multi-face card names: searching a transforming, modal or adventure card by its full `Front // Back` name also queries shops under the front-face name (layout checked via Scryfall) and merges the results; split cards keep the full name, and a Scryfall outage falls back to the name as typed.
- Magic Madhouse defaults to one BigCommerce BODL search-page request. `MagicMadhouseAdapter(enrich_variants=True)` additionally follows at most five matching products and resolves their condition variants through the BigCommerce product-attributes endpoint.
- Foreign-currency adapters resolve EUR, GBP, PLN, RON, and DKK through a 24-hour cached CNB daily rate. Constructor overrides win first, followed by the matching environment override and a fresh in-memory/on-disk CNB rate. When a stale disk rate cannot be refreshed it still beats the static offline fallback. Cardmarket's `MKM_EUR_TO_CZK` remains its highest-priority environment override.
- Each adapter returns normalized `Offer` objects. `price_czk` remains the sortable comparison price; foreign offers additionally expose their original amount and ISO currency in `price_native` and `currency`.
- `price_czk` is CZK with up to 2 decimals (a JSON number, previously an integer); sub-1-CZK prices such as Black Lotus's `0,49 Kč` are kept exactly. Foreign-currency prices are converted and rounded to 2 decimals.
- `stock_qty > 0` means in stock. `stock_exact` (default `true`) is `false` when the shop does not state a quantity and the adapter reports a placeholder `1` (e.g. Untap, Cardmarket price guide, shops exposing only an available/unavailable flag, Black Lotus when the amount is missing) or only a lower bound such as `>4 ks`; treat such an offer's quantity as unknown.
- `language` and `edition` are normalized on every offer: language words and codes become a short uppercase code (`Anglicky`/`English` -> `EN`, `Česky` -> `CS`, `Deutsch` -> `DE`, `Japanese`/`JP` -> `JA`, `CZ` -> `CS`, Chinese -> `ZH` (`ZHS`/`ZHT` when the shop says Simplified/Traditional); unknown values are kept as given), and editions have whitespace collapsed, the space before `:` removed (`Innistrad : Double Feature` -> `Innistrad: Double Feature`), the accent and quote variants ´ ’ ‘ ` written as `'` (`Baldur´s Gate` -> `Baldur's Gate`) and a trailing ` Extras` written as `: Extras` (`Double Masters 2022 Extras` -> `Double Masters 2022: Extras`).
- Black Lotus also sells other card games (Flesh and Blood, Lorcana, Star Wars: Unlimited, Pokémon...). Items whose listing description names a non-Magic game are dropped. Items that name no game and whose SKU does not look like an MTG one (MTG SKUs start with a year) are kept only if the detail page's `item_category` is Magic; if that check cannot run or fails they are dropped. Items without a game in the description and with a year-style SKU (or no SKU) are kept as MTG.
- **Soft deadline**: a shop that needs several requests (untap and Černý rytíř page through results, Manaleak fetches product pages) stops starting new requests 10 s after its search began (`adapters/base.py` `SOFT_DEADLINE_S`, well below the 20 s per-shop timeout) and answers with the offers it already has; unfinished detail fetches are cancelled and those offers keep their listing data (Manaleak: condition unknown). A slow shop thus returns partial results instead of timing out and losing everything.
- **Off-site links**: Black Lotus and Bazaar Games take product links from shop HTML; a link that is not https on the shop's own domain is never fetched server-side, the offer keeps the shop's own URL instead, and detail fetches do not follow redirects.
- **Offer sanity check** (after every adapter call, cached or not): offers with a price of 0 or less are dropped, and so are offers whose `url` is not `https` on the shop's own host (or a subdomain of it; a leading `www.` is ignored). A warning with the count is logged.
- **Bounded detail fetches**: Black Lotus fetches at most 8 detail pages per search (offers without a verified SKU first) and stops at the soft deadline; offers beyond the cap keep their listing data, unverified ones that were not fetched are dropped. Bazaar Games and Magic Madhouse enrichment also stops at the soft deadline and keeps the listing data. Magic Store bounds its Scryfall name lookup to 6 s and falls back to the typed name. A failing later Faraos sub-page keeps the other pages' offers.
- Rishada: when a login fails during a search, the shop is searched anonymously and the login is not retried for 10 minutes.
- Scryfall lookups: a lookup that would have to queue for more than 3 seconds (or to wait that long after a 429) is not sent, each request is limited to 4 seconds, and only a failed or timed-out request pauses lookups (cached cards still resolve meanwhile). Card names have whitespace collapsed and control characters are refused. A misspelt name is stored on disk only under the card's canonical name (the typo maps to it in a bounded in-memory table), and a failed printed-names lookup is remembered for 5 minutes. After a failed CNB rate fetch, stale or static rates are used for at most 1 hour before a retry.
- Per-shop results are cached in-memory for 10 minutes (at most 5,000 entries and 100,000 offers; when full the oldest entries are evicted first). A result the soft deadline cut short (a page not fetched, product fetches dropped) is cached for only 60 seconds, so the next search can complete it.
- One shop failing or timing out **never** kills the query — partial results come back, and the failed shop's error is surfaced through `list_shops`.

The decklist optimizer is a thin layer on top: it parses the deck, fans out one `search_card` per unique card (`CZ_MTG_OPTIMIZE_CONCURRENCY`, default 6, cards at a time; each card's per-host requests are still capped per host and paced, and shops run in parallel), then computes one of two shopping plans:

- **`cheapest` (default)** — per-card greedy split: buy each card from the cheapest in-stock offers across all shops, up to each offer's stock (see *Stock-aware allocation*). Minimizes total CZK; may fragment the order across many shops.
- **`fewest_shops`** — consolidate the order into the smallest number of distinct shops, while staying within 10% of the cheapest-split total (overridable via `CZ_MTG_CONSOLIDATE_TOLERANCE_PCT`). Internally it enumerates every non-empty subset of contributing shops, allocates each card from the offers of the subset's shops first and the remainder from the other shops (overflow), filters to candidates within budget, and returns the plan with the fewest effective shops, ties broken by total.

Both modes return a `shopping_plan` grouped by shop plus a `cheapest_split_total_czk` baseline; `fewest_shops` also populates `consolidated_total_czk` so callers can show the consolidation premium. The subset search order per card is: primary stock of the subset's shops, primary stock of the other shops, then unknown-stock overflow (subset first). It runs in a worker thread. With more than 12 contributing shops it only enumerates the 12 shops covering the most value (sum of the cheapest-split totals of the cards a shop fully covers; ties by card count, then cost); the rest still serve overflow.

- **Stock-aware allocation**: each pick carries `allocations` (`offer`, `quantity`, `subtotal_czk`), cheapest offer first, so a card is split across offers, editions or shops when no single offer has enough stock (4× a card with stock 1 at the cheapest shop buys 1 there and 3 from the next offers). An offer with exact stock (`stock_exact` true) supplies at most its `stock_qty`. A shop that only reports "in stock" (`stock_exact` false) supplies `max(stock_qty, 1)` first and, only after every other offer of the card is used up, any remaining quantity (so 4× at an unknown-stock shop happens only when no exact stock exists, and its line stays `stock_exact: false`); at equal price exact stock wins. With `in_stock_only=false`, an out-of-stock offer is a last-resort supplier too. Copies of one offer are merged into one allocation, identical duplicate offers count once, and stock is shared between entries that list the same offer (e.g. two spellings of one card); the most constrained entry is allocated first, so the result does not depend on line order. Copies no offer can supply are reported as `missing_quantity`. `chosen` (the first allocation's offer) and `chosen_total_czk` (sum of the allocation subtotals) are kept for compatibility; `missing` and `cheapest_split_missing` list only cards with nothing allocated. `shopping_plan` has one line per allocation (`quantity`, `name`, `edition`, `condition`, `foil`, `language`, `stock_exact`, `unit_price_czk`, `subtotal_czk`, `url`, plus `unit_price_native` and `currency` for foreign shops: the shop's own price, `null` and `"CZK"` for CZK offers). Typed names that resolve to the same Scryfall card (`Fire // Ice` and `Fire/Ice`, a double-faced card by front face or full name) are merged into one pick with the summed quantity; progress events still cover every typed name.
- **Money is exact**: every CZK total and subtotal in the response is a decimal rounded to 2 places; the `fewest_shops` budget is not truncated.
- **Per-shop bundles**: for each shop on its own, allocate each card from that shop's offers only. A shop covers a card only when it can supply the full quantity from stock it surely has (unknown-stock shops count `max(stock_qty, 1)`); its total sums those allocations. Strategy-independent — always returned.
- **Tournament-illegal printings are skipped**: the optimizer never picks World Championship Decks (gold border, including `... (World Championship Deck)` names), Collectors' Edition, International Collectors' Edition, 30th Anniversary Edition or Pro Tour Collector Set printings. `search_card` and compare still list them. Normal cards such as `Commander: Star Trek: Collector's Edition` stay eligible.
- **Strict card names**: names Scryfall resolves (collection lookup, then a bounded exact lookup per miss; never fuzzy) are searched under the name shops list (`Æther Vial` → `Aether Vial`) and only offers of that exact card count — `Lightning Bolt` no longer matches `Emeritus of Conflict // Lightning Bolt`. Tokens and other non-game objects are never used. Names that stay unresolved (unknown to Scryfall, a token or other non-game object, or a Scryfall outage, which also pauses lookups for 45 s) are searched as typed and keep only offers whose name or front face equals the typed name (decorations and punctuation ignored; a back face never matches, and for a typed `A // B` the listing `A` counts) or, when no offer is equal, whose name starts with it followed by a comma (`Ragavan` → `Ragavan, Nimble Pilferer`; if several different cards qualify, as for `Jace`, the name is treated as not found); token products (a name with the word `Token`, or its German, French, Italian, Spanish or Czech equivalent such as `Spielstein`, or a back face like `Treasure` / `Schatz` behind the typed front face) are always dropped from list searches, and from a single-card search unless the typed name itself contains a token word (`Goblin Token` finds token products); a name that is only a token on Scryfall (`Ragavan`) is resolved to its card when Scryfall autocomplete has exactly one legend shorthand (`Ragavan, Nimble Pilferer`), nothing else is guessed in a bulk search, so `Jace` never buys `Jace's Ingenuity` and `swords` never buys `Wall of Swords`. Printed names in other languages are fetched per card while its shop search runs, and the typed name of an exact match is accepted too. `picks[].name` and the stream `names` stay the names as typed.
- **Slow shops are dropped for the rest of a list**: a shop that hits the 20 s per-shop timeout for two cards of one decklist is not asked about the remaining cards of that run (answers already in the 10-minute cache are still used); those cards count as timed out for it in `shop_status` and as not covered in its per-shop bundle. Every card waits for its slowest shop, so one shop answering in 20 s used to hold a 92-card list for about five minutes (measured: 312 s before, 143 s with the cutoff). Single-card searches are not affected.
- **Retry pass**: after all cards of a list are searched, each card that a shop failed on (error or breaker skip, not a timeout) is searched once more at that shop, provided the shop answered for at least one other card of the list and was not cut off as too slow. A brief outage thus does not leave holes in the result.
- **`shop_status`**: the result lists every shop queried during the run as `{shop, status, failed_cards}`. `status` is `unavailable` when the shop's circuit breaker skipped it for at least one card, else `error` when it failed for at least one card, else `success`; `failed_cards` counts the cards for which it errored or was unavailable after the retry pass. Totals of two runs differ when different shops answered, so show this next to them. The stream `result` event carries it in `data` too.
- **`min_condition`** (`NM`, `EX`, `GD`, `LP`, `PL` or `HP`; optional, on `optimize_decklist` and both web endpoints): offers in a worse condition and offers of unknown condition (`?`) are ignored. Conditions rank NM > EX > GD > LP > PL > HP (also used to break price ties). Default: any condition.
- **Decklist syntax**: besides the prefix quantities, `Lightning Bolt x4`, `×4` and `4x` give a trailing quantity (only when the item has no leading quantity and it stands in the name, before any `(` or `*`; a bare trailing number is part of the name, `Lightning Bolt (M10) x4` stays 1×), and `SB: 2 Negate` marks one item as sideboard. A `, ` directly after a trailing quantity separates items: `Sol Ring x2, Lightning Bolt x3` is two items. MTG Arena exports work as pasted: the `About` / `Name ...` block is ignored and a `Companion` section is bought as sideboard. Archidekt and Moxfield tags after the name or the set chunk (`[Category]`, `^Tag,#hex^`, `#!Cantrip`) are ignored. Lines longer than 300 characters (after collapsing whitespace) are reported as unparsed.

Each `Offer` includes a `url` you can click through to the shop. Offers from shops that support account features also carry an opaque `shop_ref` (e.g. najada's UUID article id, tolarie's numeric product id) that the cart tools need — but only when produced by a search in the same server session.

### Account features pipeline

The login + cart tools live in `adapters/base.py` (capability flags + `AccountFeatureNotSupported` default impls), `credentials.py` (env-var and 1Password resolution), and each adapter that opts in. The pipeline for an `add_to_cart` call:

1. `server.py` forwards the call to `service.CardCompareService`, which looks up the right adapter by `shop_id`.
2. The adapter checks for an existing auth token / session. If absent, it pulls credentials via `credentials_for(shop_id)` (resolving any `op://` references through the 1Password CLI on first use), hits the shop's login endpoint, and stores the resulting bearer token or session cookie on the adapter instance.
3. It POSTs the cart-add request using the offer's `shop_ref`. On 401 it clears the cached session so the next call triggers a fresh login.
4. The raw shop response (or an error with a clear message) is returned to Claude.

Sessions are per-process; they live as long as the MCP server does and are torn down on restart.

---

## Non-playable cards

Display-only products (Art Series, oversized cards, helper / tip / checklist cards, spindowns) are **excluded by default** because they aren't legal in any constructed Magic format. The filter looks at both card name and edition for any of these markers.

If you specifically want them — e.g. you're price-checking an art print or a collector item — pass `include_non_playable=True` to either `search_card` or `optimize_decklist`. Or just say so in chat:

> "Find me Art Series Lightning Bolt — include non-playable cards."

Claude will pass the flag through automatically.

## HTTP API (experimental)

A FastAPI surface ships alongside the MCP server for the upcoming web-app work tracked in issue #9. Card search, shop lists and Scryfall lookups are public. Accounts (e-mail + password, Google sign-in), daily search quotas, bulk list search, billing, saved lists and feedback require a session cookie (`401` / `402` otherwise, see below); the shop cart and credential vault are not exposed over HTTP yet. See also [`docs/web-search-contract.md`](docs/web-search-contract.md) (response shapes, multi-face names, autocomplete) and [`docs/local-web.md`](docs/local-web.md) (local development, request limits). Run anywhere you'd run the MCP server.

```bash
pip install "cz-mtg-compare-mcp[web]"
export CZ_MTG_PUBLIC_BASE_URL=http://127.0.0.1:8080   # required; a loopback URL for local work
cz-mtg-compare-web --host 127.0.0.1 --port 8080
# OpenAPI docs at http://localhost:8080/docs
```

For local development (migrated SQLite database, loopback-only defaults) run `python scripts/dev_web.py`; see [`docs/local-web.md`](docs/local-web.md).

Available endpoints (v1):

| Method | Path                       | Notes                                                          |
|--------|----------------------------|----------------------------------------------------------------|
| GET    | `/v1/health`               | Liveness and database probe (`503` when the database is down)  |
| GET    | `/v1/shops`                | Configured shops + last-call status (mirrors `list_shops`)     |
| GET    | `/v1/shops/catalog`        | Static catalog: label, country, currency, home URL, enabled, `notice` (`long_term_unavailable` for a paused shop) |
| GET    | `/v1/config`               | Feature availability (`beta`, `auth`, `feedback`, `billing`, `search`), never secrets |
| GET    | `/v1/fx`                   | `{"eur_czk": ...}`: CNB rate for showing prices in EUR, `null` when unknown |
| GET    | `/v1/shops/capabilities`   | Per-shop login/cart/watchlist flags + credential presence      |
| GET    | `/v1/cards/search`         | `?name=&edition=&in_stock_only=&shops=...&exclude_shops=...`; `name` and `edition` up to 120 characters. Requests another site started are refused (`403`), here and on `compare` |
| GET    | `/v1/cards/compare`        | Same filters as search; returns offers plus per-shop status (incl. failed shops). `requested_name` is the name as typed; `query.name` is the name sent to shops: when the typed name resolves on Scryfall (exact, or a fuzzy hit that contains the typed name or is >= 0.7 similar; e.g. `lightnig bolt` -> `Lightning Bolt`, `Æther Vial` -> `Aether Vial`) shops are searched under the confirmed shop-listed name and offers are filtered to that card, otherwise the typed name is used unfiltered. Tokens, emblems, vanguards, planes and similar non-game objects never count as a resolved card. Both lookups share one 5 s deadline; a Scryfall failure is not an error (typed name, no filter) and pauses lookups for 45 s. The typed spelling is kept when it only differs from the canonical name by case or accents. The quota key and search history use the resolved name |
| GET    | `/v1/cards/autocomplete`   | `?q=` (2–120 chars) — up to 10 Scryfall card-name suggestions  |
| GET    | `/v1/cards/lookup`         | `?name=&exact=` (Scryfall); `502 {"detail": "Lookup unavailable"}` on Scryfall errors or backoff. Card routes reject a `name` over 120 characters with `422` |
| GET    | `/v1/cards/prints`         | `?name=` (exact card name) — paper printings, one per set, newest first, with image URLs (Scryfall; cached 7 days) |
| POST   | `/v1/cards/images`         | `{"names": [...]}` (1-100 exact card names) — one image per name Scryfall knows; no login, never charged, never `502` (names without an image are left out) |
| POST   | `/v1/decklists/optimize`   | Bulk search. JSON body — `{decklist, strategy, shops, exclude_shops, min_condition, ...}`; needs login (`401`), a plan with bulk searches and a list within the plan's card cap (`402` `plan_required` / `bulk_too_large` / `quota_exceeded`) |
| POST   | `/v1/decklists/check`      | Verify the card names of a bulk list against Scryfall; same access as the bulk search, never charged, never `502` (unverifiable names come back `ok` with the typed name) |
| POST   | `/v1/decklists/optimize/stream` | Same request, auth, quota and rate limit as `/v1/decklists/optimize`, answered as `application/x-ndjson` (at most 3 list searches run at once per process, over that both routes answer `429`): `start`, one `card` event (`done`, `total`, `name`, `offers`) per finished card, then `result` (`data`, `quota`, `charged`) or `error`. Denials are plain JSON before the stream. Disconnecting cancels the shop searches and charges nothing. Reverse proxies must not buffer it (`X-Accel-Buffering: no` is set); see [`docs/web-search-contract.md`](docs/web-search-contract.md) |
| GET    | `/v1/quota`                | Caller's daily search allowance (`plan`, `shops`, `limit`, `used`, `remaining`, `resets_at`, `decklists` incl. `max_cards`; `decklists.limit/used/remaining` mirror the one shared counter). With `CZ_MTG_QUOTA_ENABLED=false` it still reports the caller's real `plan`, `authenticated` and `email_verified`, while `limit`, `remaining`, `shops` and `decklists.limit/remaining/max_cards` are `null` (unrestricted) |
| GET    | `/v1/account/searches`     | Logged-in user's search history (charged first search per card per day) |
| GET    | `/v1/billing/plans`        | Public tier list (searches, `bulk_max_cards`, deprecated `daily_decklists`, `shops`, `cart`, price, `purchasable`) |
| GET    | `/v1/billing/subscription` | Logged-in user's plan, Stripe status, period end               |
| POST   | `/v1/billing/checkout`     | `{plan}` (`premium`) → Stripe Checkout `{url}` (verified email required) |
| POST   | `/v1/billing/checkout/confirm` | `{session_id}` → sync right after Checkout                 |
| POST   | `/v1/billing/portal`       | Stripe Customer Portal `{url}` (cancel, card, invoices) |
| POST   | `/v1/billing/dev/cancel`   | Local development only (registered with `CZ_MTG_BILLING_DEV_FAKE`): cancel the fake subscription |
| POST   | `/v1/billing/webhook`      | Stripe webhook (CSRF-exempt, signature-verified)               |
| POST   | `/v1/feedback`             | `{category: bug\|idea\|shop\|other, message (10–4000), email?, page?, website?}` → `201 {ok}`; works without login, CSRF-protected, shares the `auth` rate limit; non-empty `website` (honeypot) is dropped silently |
| GET    | `/v1/lists`                | Saved lists of the signed-in user with a verified e-mail: `{lists: [{id, name, cards, pieces, updated_at}], max_lists: 20}`, newest first |
| POST   | `/v1/lists`                | `{name (1-80), text}` saves a card list (the bulk-search text; `422 no_cards` when no card parses, `409 list_limit` at 20, `422 too_many_unique_cards` over 100 distinct cards) → `201` item |
| GET    | `/v1/lists/{id}`           | One saved list with its text (`404` for a missing or foreign id) |
| PATCH  | `/v1/lists/{id}`           | Rename and/or change the text (`name`, `text`; at least one) |
| DELETE | `/v1/lists/{id}`           | Delete a saved list (`204`) |
| GET    | `/v1/auth/csrf`            | Mint or refresh the CSRF token; sets the session + CSRF cookies |
| GET    | `/v1/auth/whoami`          | Returns `{authenticated, user_id}` for the current session     |
| POST   | `/v1/auth/signup`          | `{email, password}` → create account + log in (sets cookies) + send verification email |
| POST   | `/v1/auth/login`           | `{email, password}` → mint a fresh session; after repeated wrong passwords for an e-mail, attempts are limited per client address (`429` with `Retry-After`) |
| POST   | `/v1/auth/logout`          | Delete the current session, clear cookies (204 always)         |
| POST   | `/v1/auth/verify/request`  | Re-send verification email for the logged-in user (`202`)      |
| POST   | `/v1/auth/verify/confirm`  | `{token}` → mark email verified (CSRF-exempt; token is bearer) |
| GET    | `/v1/auth/me`              | Logged-in user's `{user_id, email, email_verified, has_password, google_linked, created_at}` |
| POST   | `/v1/auth/password/forgot` | `{email}` → always `202`; mails a reset link (no enumeration)  |
| POST   | `/v1/auth/password/reset`  | `{token, password}` → set new password (CSRF-exempt; `400` invalid/expired token) |
| POST   | `/v1/auth/password/change` | `{current_password, new_password}` → `204`; revokes other sessions |
| POST   | `/v1/auth/account/delete`  | `{password}` → erase account and its data (`204`)              |
| GET    | `/v1/auth/account/export`  | Download all data held about the signed-in account as JSON (5 per hour) |
| GET    | `/v1/auth/oauth/google/start`    | Redirect to Google's consent screen (`503` if not configured) |
| GET    | `/v1/auth/oauth/google/callback` | Google → us. Exchanges code, creates/links user, redirects back |

The MCP server (`cz-mtg-compare-mcp`) and the HTTP server (`cz-mtg-compare-web`) share the same in-process service layer (`cz_mtg_compare.service.CardCompareService`); behaviour is identical across surfaces.

### Search quota and subscriptions

Feedback (`POST /v1/feedback`) is stored in the app database first (table `feedback`: category, message, optional e-mail and page, the user id when logged in; no IP address or user agent). When `CZ_MTG_FEEDBACK_GITHUB_TOKEN` and `CZ_MTG_FEEDBACK_GITHUB_REPO` are both set, a background task also opens a GitHub issue labelled `feedback` and stores its URL on the row; GitHub is only an optional mirror. At most 200 feedback rows are accepted per UTC day (further ones get `429`) and at most the first 20 of the day are mirrored; feedback over the issue cap stays in the database only. A GitHub failure is logged without failing the request. The issue never contains the e-mail address or user id, and the message sits inside a fenced code block so `@mentions` and markdown do not fire. Use a fine-grained personal access token limited to one private repository with only "Issues: read and write". Deleting an account keeps its feedback messages but clears their `user_id` and `email`.

The web API has three tiers. Without login: 2 distinct cards per day, Černý rytíř only, no bulk search. With a verified account (free): 10 cards per day, Černý rytíř, Rishada and MTGSpot, bulk search of up to 10 distinct cards. Premium (3 USD/month through Stripe): 100 cards per day, all shops, bulk search of up to 100 cards; a shopping cart is planned (display only). Ads after a search are planned (full without an account, shortened with an account, none on Premium; exposed as `ads` per tier in `GET /v1/billing/plans`) and are not shown during the beta. During the open beta `CZ_MTG_BETA_FREE_PREMIUM=true` gives verified free accounts the Premium limits. A decklist (`decklist` field of the optimize, stream and check requests) may be at most 100,000 characters (`422` above). A bulk search is the decklist optimizer and costs one unit of the same daily allowance as a card search, however many cards the list has. Bulk access does not depend on the quota switch: `POST /v1/decklists/check`, `/optimize` and `/optimize/stream` answer `401` to anonymous callers and `402 plan_required` to unverified e-mail even with `CZ_MTG_QUOTA_ENABLED=false` (then nothing is counted and there is no plan card cap beyond the global ones). Shops outside the plan are dropped silently; if every explicitly requested shop is locked the API answers `402 plan_required`. The bulk list accepts several items per line (`;`, or `, ` before a digit), quantities such as `5x`, `5 ks`, `5krát`, trailing quantities (`Lightning Bolt x4`), an `SB:` prefix for sideboard items, and items without a quantity (1). The search history label of a bulk search is `Seznam: <cards>, <pieces>` with Czech plurals, e.g. `Seznam: 12 karet, 60 kusů` (distinct cards and total pieces). `POST /v1/decklists/check` verifies the card names of a bulk list against Scryfall (suggestions for typos, unknown names flagged) with the same access as the bulk search and never costs a unit. A token or other non-game hit is never `ok` and never suggested; Scryfall autocomplete then offers a game card instead (a single legend shorthand `Ragavan` → `Ragavan, Nimble Pilferer`, a name containing the typed text, or for typos such as `Thoughtsieze` the most similar completion of the text or of its first characters). An ambiguous shorthand (`Jace`) is `unknown`. Each suggestion carries `confident`: only typo fixes (`Thoughtsieze` → `Thoughtseize`) and legend shorthand (`Ragavan`) are pre-selected in the web UI; a shorthand such as `Bolt` is offered as the most popular matching card (`Lightning Bolt`) but not pre-selected. The search history (`GET /v1/account/searches`) items carry `kind` (`card` or `decklist`). Autocomplete and candidate lookups per check are capped (20); once the cap is spent, or Scryfall fails or is backing off, the remaining names are returned `ok` unverified instead of `unknown`. Repeating a card or the same bulk list the same day, and card searches that return no offers, are free. See [`docs/billing.md`](docs/billing.md) for the rules, tiers, Stripe setup and local fake billing, and [`docs/web-search-contract.md`](docs/web-search-contract.md) for the `402` / `quota` response shapes. The MCP server is not limited.

### Database

The web app owns a database — required once auth (B1) and the credential vault (C) start landing. Today's read-only surface doesn't touch it, so a fresh checkout still runs without setup, but you should configure one before stacking later PRs:

```bash
# 1. Point the app at your database
export CZ_MTG_DATABASE_URL="sqlite+aiosqlite:////var/lib/cardtutor/app.db"   # Postgres is supported but unverified

# 2. Apply migrations (creates the users, quota and billing tables)
alembic upgrade head

# 3. Start the server
cz-mtg-compare-web --host 127.0.0.1 --port 8080   # behind a reverse proxy; VPS runbook: docs/production.md, scripts and units: deploy/
```

Without `CZ_MTG_DATABASE_URL` the engine falls back to in-memory SQLite — fine for poking around, not for anything persistent. The MCP server does not use this DB at all; only the HTTP / web surface does.

**Startup guard.** When `CZ_MTG_PUBLIC_BASE_URL` names a non-loopback host the app is treated as production (a value that is set but not an http(s) URL with a host, such as `cardtutor.cz`, is an error; the `cz-mtg-compare-web` script refuses to start when it is unset, use a loopback URL for local work) and refuses to start (`RuntimeError` naming every missing item) unless: `CZ_MTG_DATABASE_URL` is set and not in-memory (`sqlite+aiosqlite://` counts as in-memory); SMTP is configured (`CZ_MTG_SMTP_HOST` + `CZ_MTG_SMTP_FROM`, otherwise mails and their tokens would only be logged); `CZ_MTG_QUOTA_HASH_SECRET` is set while the quota is enabled; and `CZ_MTG_COOKIE_SECURE` is not `false`; no `CZ_MTG_<SHOP>_USER` / `_PASS` / `_PASSWORD` or Cardmarket credential (`MKM_APP_TOKEN`, `MKM_APP_SECRET`, `MKM_ACCESS_TOKEN`, `MKM_ACCESS_TOKEN_SECRET`) is set (public searches would use the operator's shop accounts); `CZ_MTG_QUOTA_ENABLED` is not `false`; `CZ_MTG_PUBLIC_BASE_URL` is `https`; `CZ_MTG_TRUSTED_PROXIES` trusts no every-peer entry (`*`, `0.0.0.0/0`, `::/0`, in any comma-separated item); `CZ_MTG_COOKIE_SAMESITE` is not `none`; and `CZ_MTG_DATABASE_ECHO` is not true. Production also serves no `/docs`, `/redoc` or `/openapi.json`. Loopback base URLs, and objects injected into `create_app`, are never checked. The app refuses to start at all when `CZ_MTG_PUBLIC_BASE_URL` is unset or blank (including `uvicorn cz_mtg_compare.web.app:app`), unless `db_settings` or `auth_settings` are injected. See [`docs/production.md`](docs/production.md) for the operator checklist.

**Retention.** At startup and then every 24 hours the app deletes search history (`search_usage` rows) older than 90 days, anonymous quota rows older than yesterday, expired sessions, and used or expired verification / reset tokens older than 7 days. Saved lists are kept until the user deletes them or deletes the account.

### CSRF

State-changing requests (`POST` / `PUT` / `PATCH` / `DELETE`) are gated by a double-submit CSRF check **when the request carries a session cookie**. Unsessioned anonymous requests aren't gated — there's no escalation to defend against. Once login (B1 PR3) is wired up, every authenticated request must:

1. Have called `GET /v1/auth/csrf` at least once (sets the `cz_session` and `cz_csrf` cookies).
2. Mirror the CSRF cookie value into the `X-CSRF-Token` request header.

Server-side the middleware also checks the header against the session row's stored `csrf_token`, so revoking a session immediately kills its CSRF token — not just the cookie pair on whichever browser still has it cached.

### Email / password auth

- Passwords are hashed with **argon2id** (parameters pinned in `web/passwords.py`: time_cost=3, memory_cost=65536 KiB = 64 MiB, parallelism=4, 32-byte hash, 16-byte salt). Plaintext never touches the DB or logs. Hashes are re-upgraded on successful login when argon2's recommended parameters move forward.
- Emails are normalised to lowercase before storage AND lookup, so `Alice@Example.com` and `alice@example.com` can't both register.
- The login endpoint returns a **single** generic 401 for both "unknown email" and "wrong password" — it is not a user-enumeration oracle.
- Sessions are rotated on every successful login and signup: the caller's previous session row is deleted in the same transaction. Failed logins leave it untouched. Login runs one argon2 verification against a dummy hash for unknown emails, so timing does not reveal registration.
- `GET /v1/auth/me` returns `{user_id, email, email_verified, has_password, google_linked, created_at}`.
- `POST /v1/auth/password/forgot {email}` always answers 202 `{"sent": true}`; the link (`{CZ_MTG_PUBLIC_BASE_URL}/reset?token=...`) is mailed in a background task, and no new token or mail is issued while the user has a live one younger than 120 s. `POST /v1/auth/password/reset {token, password}` (CSRF-exempt, 200 `{"ok": true}`, 400 `invalid or expired token`) sets the password, marks the email verified, invalidates the user's other reset tokens and deletes all their sessions; it does not log in. `POST /v1/auth/password/change {current_password, new_password}` returns 204 (401 / 409 `password not set` / 400 `invalid current password`), revokes the user's other sessions and unused reset tokens.
- `POST /v1/auth/account/delete {password}` erases the account and everything referencing it (sessions, tokens, OAuth identities); 204 with cookies cleared, 400 `invalid current password` when a password account omits or mistypes it (Google-only accounts need none).
- `GET /v1/auth/account/export` (signed in; `401` otherwise) downloads everything held about the account as a JSON file (`cardtutor-export-<date>.json`, `Cache-Control: no-store`): account details, login methods (whether a password is set, linked Google account), sessions (times only), search history, subscription (including the Stripe customer and subscription ids), and feedback you sent. Password hashes, session and token secrets and other users' data are never included. At most 5 exports per user per hour (`429` with `Retry-After` beyond that).
- Language: sign-up, verification resend, forgotten password, billing checkout / portal and the Google start accept `?lang=en`. The mail is then in English and links or redirects lead to the English site (`/en/...`); the default is Czech.
- Mail abuse limits: signup is capped per client address (`CZ_MTG_SIGNUP_PER_IP_PER_DAY`), all verification and reset mails share a daily process budget (`CZ_MTG_MAIL_DAILY_BUDGET`), and a password reset sends at most 5 mails per account in any rolling 24 hours (beyond that `POST /v1/auth/password/forgot` still answers 202 `{"sent": true}` but sends nothing). The daily maintenance deletes accounts that are still unverified 7 days after creation and have no Google identity, with everything account deletion removes.
- A verification email is sent on signup; the user can re-trigger it via `POST /v1/auth/verify/request`, which sends at most one mail per 120 seconds and 5 per rolling 24 hours per user (a throttled call answers 202 `{"sent": true}` exactly like a successful one, without a new token or mail). Tokens are single-use, short-lived (24h default — override with `CZ_MTG_EMAIL_VERIFY_TTL_SECONDS`), and stored as SHA-256 hashes only.
- Email verification is **not** a hard gate yet — accounts are usable right after signup, and `email_verified` just flips when the user clicks the link. Routes that should require verification will get explicit guards in a follow-up PR.

### Mail delivery

The web app sends verification and password-reset emails through a pluggable `Mailer` (`cz_mtg_compare.web.mailer`). `mailer_from_env()` picks the built-in `SmtpMailer` (stdlib `smtplib`, 15 s timeout, plain-text Czech bodies) when `CZ_MTG_SMTP_HOST` and `CZ_MTG_SMTP_FROM` are set (see the Configuration reference for `CZ_MTG_SMTP_*`), otherwise a `LoggingMailer` that writes the URL to the logger at INFO, which is fine for dev. Another provider can be passed to `create_app(mailer=...)`; it needs `send_verification_email` and `send_password_reset_email`:

```python
from cz_mtg_compare.web.app import create_app

app = create_app(mailer=MyResendMailer())
```

Set `CZ_MTG_PUBLIC_BASE_URL` to your deployed origin (e.g. `https://card-compare.cz`) so the link in the email points at the right host. The web app refuses to start without it (the mail-link fallback `http://localhost:8080` is only reachable when settings objects are injected, e.g. in tests).

### Google OAuth

Users can sign in with Google in addition to email + password. The flow is the standard server-side OAuth 2.0 / OpenID Connect dance:

1. Browser → `GET /v1/auth/oauth/google/start` → 302 to Google's consent screen.
2. Google → `GET /v1/auth/oauth/google/callback?code=...&state=...`.
3. Server exchanges the code, validates Google's ID token signature against Google's JWKS, then:
   - **Already linked** (matching `oauth_identities(provider="google", provider_user_id=sub)` row) → log the same user back in.
   - **No link, but `User.email == google.email` AND Google says `email_verified: true`** → attach a new `oauth_identities` row; flip `user.email_verified` if it wasn't already. If that account has a password (verified or not) the password is cleared and all its sessions and outstanding tokens are deleted first, so whoever registered the address cannot keep access; the owner can set a new password via reset.
   - **No link, email matches but Google says `email_verified: false`** → rejected before any lookup (redirect to `/auth.html?oauth_error=failed`): a profile that does not vouch for its address never creates an account, links an identity or logs anyone in. (Google ID tokens must also carry `exp` and `iat`.)
   - **Linked account, different Google subject**: an account that already has a Google identity is never linked to a second Google subject; the callback redirects to `/auth.html?oauth_error=link_refused`.
   - **No link, no email match** → create a fresh user (`password_hash=null`, `email_verified` inherited from Google's claim) + identity row.
4. On any failure the browser is sent (`303`) to `/auth.html?oauth_error=<reason>` on the same origin instead of a JSON body: `cancelled` (consent declined, `error=access_denied`), `failed` (anything else) or `link_refused` (the account already has another Google identity).
5. On success the server rotates the session (drops the anonymous pre-flow row, mints an authenticated one), sets cookies, redirects back to the origin of the effective `CZ_MTG_OAUTH_GOOGLE_REDIRECT_URI` (which defaults to `CZ_MTG_PUBLIC_BASE_URL` plus the callback path).

The `state` parameter is single-use: the server clears it the moment the callback fires, whatever the outcome (also for `error=` and a missing `code`). A replay (correct state or not) ends on `/auth.html?oauth_error=failed`.

#### Google Cloud Console — one-time setup

1. Open [Google Cloud Console](https://console.cloud.google.com/), pick or create a project.
2. **APIs & Services → OAuth consent screen**: User type `External`, app name, your support / developer emails, scopes `openid email profile` (built-in, no review). Add yourself as a test user while the app is in `Testing` mode.
3. **APIs & Services → Credentials → Create credentials → OAuth client ID**: type `Web application`. Under **Authorized redirect URIs**, register every environment you'll run from:
   - `http://localhost:8080/v1/auth/oauth/google/callback` (local dev)
   - `https://<staging-host>/v1/auth/oauth/google/callback`
   - `https://<prod-host>/v1/auth/oauth/google/callback`
4. Copy the **Client ID** and **Client secret** into your deployment's env (`CZ_MTG_OAUTH_GOOGLE_CLIENT_ID`, `CZ_MTG_OAUTH_GOOGLE_CLIENT_SECRET`). Set `CZ_MTG_PUBLIC_BASE_URL` to the matching origin.

Caveats:
- `/v1/decklists/optimize` runs inline in the handler today (use `/v1/decklists/optimize/stream` for per-card progress). A 100-card list can fan out to roughly 1,200 top-level requests across the 12 default shop ids, and take several seconds. Moving to a background job queue is tracked as A4 in issue #9.
- Rate limits are per process and per client host (see `CZ_MTG_RATE_*` in the [Configuration reference](#configuration-reference)); they reset on restart and are not shared across workers. Multi-instance deployments need a shared limiter (G2).
- GitHub OAuth is **not** wired yet — that's B1 PR6, and most of the schema (`oauth_identities` keyed by `(provider, provider_user_id)`) is reused verbatim.
- No "unlink Google" endpoint yet — that needs the settings page (B2). Workaround for now: delete the row from `oauth_identities` directly.

---

## Limitations

- **Abuse counters are in memory.** The daily search-attempt, running bulk-search, signup-per-IP, feedback-per-sender, mail-budget counters and the rate limiter live in one process and reset on restart (like the per-address verification-mail cap); they are not shared between processes. At most one bulk search runs per user (`429` `optimize_running`, `Retry-After: 5`, also across `/optimize` and `/optimize/stream`); with `CZ_MTG_QUOTA_ENABLED=false` neither the attempts cap nor this guard applies.
- **Slow shops answer partially.** Past the 10 s soft deadline untap, Černý rytíř and Manaleak stop paging and Manaleak drops unfinished product fetches, so a very common card may miss later result pages or per-condition detail from those shops. When nothing could be fetched in time the shop reports a timeout, not "no offers".
- **Edition matching is by words when a shop gives no set code.** With a set code on the offer and the card's Scryfall printings known, the code decides (`2X2E` still counts as `2X2`); without one, `Commander Legends` also matches `Commander Legends: Battle for Baldur's Gate`, and a short edition text matches every longer set name that contains it as consecutive words.
- **Bulk searches are paced, so they take longer.** Shops with a minimum request interval (see `CZ_MTG_HOST_MIN_INTERVAL`) and shops that answered 429 are queried more slowly to stay polite; a large list against those shops finishes later than an unpaced one would.
- **Circuit-breaker state is process-local and in memory.** It resets on restart and is not shared between server processes.
- **Shipping cost isn't modelled explicitly.** The `cheapest` strategy minimizes card prices only and ignores per-shop shipping fees. Use `strategy="fewest_shops"` to consolidate into fewer orders (within 10% of the cheapest-split total by default, configurable via `CZ_MTG_CONSOLIDATE_TOLERANCE_PCT`). Per-shop totals still let you eyeball trade-offs manually.
- **blacklotus condition can occasionally still be `?`** if the product page lacks the gtag variant marker — best-effort only.
- **Cardmarket per-seller offers** require a paid Trader-tier API key, not yet wired up. Free tier surfaces priceGuide aggregates only.
- **Decklist size capped at 1000 cards total AND 100 unique cards.** The total is a sanity cap; the per-plan cap on distinct cards bounds the cost. The unique-cards limit is what actually drives the request count (one top-level search per unique card per enabled shop) and exists to keep a single tool call from spawning runaway traffic. Override via `CZ_MTG_MAX_UNIQUE_CARDS` if you genuinely need a bigger list.
- **No price history.** Each query is a fresh snapshot. Track prices yourself if you need it (or open an issue requesting it).
- **Foreign-currency prices use daily CNB rates, with environment overrides and an offline fallback.** EUR, GBP, PLN, RON, and DKK rates are cached for 24 hours in memory and on disk. A stale real CNB rate is reused when refresh fails; only installations with no usable cache fall back to the static defaults. Setting `CZ_MTG_EUR_TO_CZK`, `CZ_MTG_GBP_TO_CZK`, `CZ_MTG_PLN_TO_CZK`, `CZ_MTG_RON_TO_CZK`, or `CZ_MTG_DKK_TO_CZK` disables live resolution for that currency; Cardmarket's `MKM_EUR_TO_CZK` takes precedence for Cardmarket only.
- **Axion Now stock is binary.** Shopify exposes each variant only as available/unavailable, so `stock_qty` is `1` or `0`; no exact quantity or language field is available.
- **MagicCorporation and Bazaar of Magic expose a single NM/default-new grade.** MagicCorporation search results surface only in-stock new VO/VF variants; used “exemplaires uniques” and their per-copy grades would require detail-page fan-out and are not included. Bazaar of Magic's Bazaar Games catalog likewise exposes one new/NM grade and binary stock.
- **Bazaar of Magic searches only the first page of singles results (24 tiles).** Pagination is deliberately not crawled so the shared Bazaar Games host request budget remains bounded.
- **JK Entertainment exposes only the default variant per listing.** Other conditions/languages can exist behind its JavaScript-only sibling-variant selector, but the server-rendered GA4 dataLayer and aligned product box carry one purchasable variant and its current stock count.
- **Spellenwinkel currently has no MTG singles catalog.** Its shared Bazaar Games adapter deliberately ignores sealed/accessory `div.products` tiles and therefore returns zero offers for the checked catalog; it will begin parsing automatically if `div.singles` listings appear later.
- **MTGSpot uses a reverse-engineered public gateway contract.** The anonymous SPA key and `filter[...]` request shape can change, and the API exposes edition names but no set codes.
- **Trader-Online is results-page-only.** Condition is absent from tiles and defaults to NM; stock is binary. The mixed search also contains `/card-purchase/` buylist prices, which the adapter explicitly rejects before parsing offers.
- **Shop health as of 2026-11-26** (see `docs/adapter-plans/adapter-health-audit-2026-11-26.md`):
  - **Magic Madhouse is blocked by a Cloudflare challenge keyed on the client's TLS fingerprint.** The adapter returns an error and no bypass is implemented (`docs/adapter-plans/uk-magic-madhouse.md` §14). The aggregator isolates the failure and `list_shops` surfaces it; it is disabled by default as of 2026-11-26 (adapter kept; re-enable by adding `MagicMadhouseAdapter()` back to `build_default_adapters`), so `list_shops` shows it as disabled.
  - **Paused since 2026-12-11 (adapters kept; re-enable by adding them back to `build_default_adapters`):** Bazaar of Magic and Spellenwinkel answer the first request with 200 and every next one with 429, because Cloudflare rate-limits non-browser agents and we always send the honest `User-Agent`. The web shows Bazaar of Magic greyed out as temporarily unavailable (`notice` in `GET /v1/shops/catalog`). Magic Madhouse is unchanged (still off; it answers 403 whatever the `User-Agent`).
  - **Magic Store is disabled by default since 2026-12-21** (adapter kept; re-enable by adding `MagicStoreAdapter()` back to `build_default_adapters`): the shop answers every request from the production server with HTTP 403. The web shows it greyed out as temporarily unavailable (`notice` in `GET /v1/shops/catalog`).
  - **Play-in is disabled by default since 2026-12-12** (adapter kept; re-enable by adding `PlayinAdapter()` back to `build_default_adapters`): the shop's terms of sale (section 19.1) restrict automated access and stock monitoring, so the project does not query it. The web hides it (no catalog notice).
  - **JK Entertainment appears to have dropped MTG singles** and currently returns no results; it is disabled by default as of 2026-11-26 (adapter kept; re-enable by adding `JkEntertainmentAdapter()` back to `build_default_adapters`).
  - **Axion Now and Three for One Trading are disabled by default since 2026-12-26** (adapters kept; re-enable by adding `AxionNowAdapter()` and `ThreeForOneAdapter()` back to `build_default_adapters` once the shop agrees): both answer product pages with HTTP 429 (`Retry-After: 60`) to our client on the first request (verified 2026-12-26 from the production server and a second network; Axion Now rate-limited since at least 2026-11-26), and the search suggest endpoint alone has no per-variant price, condition or foil. The web shows both greyed out as temporarily unavailable (`notice` in `GET /v1/shops/catalog`).
  - **tolarie** parser updated for the shop's new markup; **untap** now follows result pagination (up to 6 pages, so common cards can cost up to 6 requests).
  - **Not added because of anti-bot walls:** Chaos Cards (UK) and Outpost (BE) — see `docs/adapter-plans/uk-chaos-cards.md` and `be-outpost.md`; wider survey in `docs/adapter-plans/europe-gap-survey-2026-11-wave2.md`.
- **Magic Madhouse defaults to BODL “from” prices** (when reachable). The one-request default reports `condition=?` and usually binary-like stock derived from the listing/dispatch text. Construct the adapter with `enrich_variants=True` to resolve exact per-condition price and stock for at most five name-matched option products; failures gracefully retain the BODL offer. Cross-game search crowding can still make ambiguous names incomplete.
- **Magic Store (rewritten 2026-12-11 for the shop's WooCommerce site).** Singles carry an Italian title; the adapter matches the English name the site shows in each result row against Scryfall's English and printed names, then reads price, stock, condition, language and foil of every variation from the WooCommerce Store API (one request for all matched printings). Older sets carry Italian set names, so edition filters must match the shop's label. Altered and signed variations are skipped. A search costs 2 requests (up to 3 result pages and 3 variation pages).
- **Account features cover five of twenty-one shop ids, with four of them fully cartable.** Full login + cart: `najada` (Djoser/DRF API), `blacklotus` (Shoptet), `tolarie` (Django + jQuery `getJSON` per-product URLs), `rishada` (custom-PHP form POST — `act=20005` against `/`). Login only: `untap` — cart works against Prestashop but doesn't persist between logins (see Known limitations). **Černý rytíř login/cart is disabled** (`supports_login = supports_cart = False`): the new site authenticates through Keycloak (browser PKCE flow), which is not ported. The remaining European shop ids and Cardmarket are read-only.
- **No automated checkout.** The cart tools stop at "items are in the cart" — finalizing the order, shipping, and payment still happen manually on the shop's website. This is intentional.

---

## Development

The local-clone setup is documented as [Install method D](#install-method-d--from-a-local-clone-development--unreleased-changes) above — that gets the working copy hooked up to Claude Desktop. To run the test suite, install with the `dev` extra and use `pytest`:

```bash
# from inside the cloned repo with the venv activated
pip install -e ".[dev]"

# Fast deterministic tests (offline fixtures; no live shop requests)
pytest

# Lint (ruff, pinned in the dev extra); CI runs lint and tests on every pull request
ruff check src scripts migrations tests

# Live smoke tests against real shops + Scryfall (~40s, 10 tests)
pytest -m live --override-ini="addopts="

# Manual MCP smoke test (server speaks stdio; Ctrl+C to exit)
python -m cz_mtg_compare
```

The shop adapters are tested against checked-in HTML/JSON fixtures in `tests/fixtures/`, so the bulk of the test suite is offline and deterministic. Live smoke tests under `tests/test_live_smoke.py` are opt-in via `-m live`.

### Releasing to PyPI

The project ships a `Publish to PyPI` GitHub Actions workflow at `.github/workflows/publish.yml`. It builds an sdist + wheel, smoke-tests the wheel install + entry point in a fresh venv, then publishes via [PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/) (OIDC — no API tokens stored anywhere).

**One-time setup** (maintainer only):

1. Create the project on PyPI by going to https://pypi.org/manage/account/publishing/ and adding a new "pending" Trusted Publisher with:
   - **PyPI Project Name**: `cz-mtg-compare-mcp`
   - **Owner**: `cardtutor`
   - **Repository name**: `czech-mtg-price-comparator-mcp`
   - **Workflow filename**: `publish.yml`
   - **Environment name**: `pypi`
2. In the GitHub repo, go to **Settings → Environments → New environment** and create one named `pypi`. (Optional: add required reviewers as a release-gate.)

**Cutting a release**:

```bash
# Bump the version in pyproject.toml, commit it
sed -i '' 's/version = "0.1.0"/version = "0.1.1"/' pyproject.toml
git add pyproject.toml && git commit -m "Release v0.1.1"

# Tag and push — this triggers the workflow
git tag v0.1.1
git push origin main v0.1.1
```

The workflow runs on the tag push: build → smoke test → publish. Verify on https://pypi.org/project/cz-mtg-compare-mcp/. Users can then `uvx cz-mtg-compare-mcp` immediately.

**Manual publish from a local machine** (fallback if Trusted Publishing isn't set up yet):

```bash
pip install -e ".[dev]"
rm -rf dist && python -m build
python -m twine upload dist/*    # prompts for PyPI API token
```

---

## Repo layout

```
src/cz_mtg_compare/
  server.py            MCP entrypoint; thin FastMCP wrappers around the
                       service layer. Registers search_card / optimize_decklist /
                       lookup_card / list_shops + account-feature tools
                       (shop_account_capabilities / shop_login /
                       add_to_cart / view_cart / clear_cart / add_to_watchlist)
  service.py           Transport-agnostic core (CardCompareService). All tool
                       logic lives here — MCP, FastAPI, future hosted MCP,
                       and tests all forward to this.
  web/                 FastAPI delivery surface (optional `[web]` extra).
    app.py             Route definitions, exception handlers, lifespan, middleware.
    schemas.py         Request bodies (responses reuse core pydantic models).
    main.py            `cz-mtg-compare-web` console-script entry point.
    auth_config.py     Cookie names, session TTL, Secure / SameSite knobs.
    auth_schemas.py    Pydantic request bodies for signup / login / verify.
    email_verification.py Token issue/consume + verification URL builder.
    rate_limit.py      Per-process sliding-window rate limits (CZ_MTG_RATE_*).
    plans.py           Subscription tiers (limits, shops, prices, Stripe lookup keys).
    quota.py           Daily search quota (check, search, charge) + /v1/quota.
    billing.py         Entitlement, subscription sync, /v1/billing/* routes.
    billing_provider.py Billing provider protocol + local dev fake.
    stripe_client.py   Stripe REST provider (httpx, webhook signatures).
    mailer.py          Mailer protocol + LoggingMailer default.
    middleware.py      SessionLoader + CSRF middlewares.
    oauth_config.py    GoogleOAuthSettings (client id/secret/redirect URI).
    oauth_google.py    GoogleOAuthClient protocol + authlib-backed default.
    passwords.py       argon2id hashing wrapper.
    sessions.py        Session create / load / cookie-attach helpers.
  db/                  Database layer (optional `[web]` extra).
    config.py          DatabaseSettings (reads CZ_MTG_DATABASE_URL).
    engine.py          Async engine + session factory + get_session dep.
    models.py          ORM models (Base, User, ...).
  models.py            Offer / Condition / SearchQuery / ShopId
  aggregator.py        async fan-out + per-shop timeouts + cache + get_adapter()
  optimizer.py         decklist optimization (multi-shop split + per-shop bundles)
  decklist.py          Arena/MTGO + free-form bulk list parser; ≤1000 cards
  scryfall.py          Scryfall lookup with throttle + disk cache
  credentials.py       env-var resolver with 1Password (`op://...`) support
  http_client.py       shared httpx.AsyncClient
  cache.py             TTL cache
  normalize.py         price / stock / condition / foil helpers
  fx.py                CZK conversion: override → env var → live CNB daily
                       rate (24h memory+disk cache) → static default
  adapters/
    base.py            ShopAdapter ABC + account capability flags
    tolarie.py         (Django; login and cart implemented)
    najada.py          (JSON API on wizardshop.cz; login + cart implemented)
    blacklotus.py      (Shoptet HTML + detail-page enrichment)
    cernyrytir.py      (JSON API on eshop-api.cernyrytir.eu; legacy PHP/login/cart code removed)
    rishada.py         (custom-PHP tabular HTML)
    untap.py           (Prestashop HTML; condition+foil in product reference)
    axionnow.py        (Shopify predictive JSON + per-product variant JSON)
    mtgspot.py         (Polish gateway JSON API)
    magiccorporation.py (Laravel HTML; per-row language/foil variants)
    jkentertainment.py (Shopware GA4 dataLayer + DOM detail links)
    bazaargames.py     (shared Bazaar of Magic / Spellenwinkel HTML adapter)
    traderonline.py    (OXID HTML tiles; buylist rows excluded)
    magicmadhouse.py   (BigCommerce BODL JSON + optional variant enrichment)
    magicstore.py      (WooCommerce search page + Store API variations)
    arcanainn.py       (Shopify suggest JSON; RON)
    threeforone.py     (Shopify suggest + product .js; rate-limited)
    faraos.py          (Danish JSON API; DKK)
    manaleak.py        (OpenCart HTML + bounded detail fetches)
    playin.py          (Next.js server action)
    cardmarket.py      (OAuth1 API; opt-in)
scripts/
  dev_web.py           Local dev launcher (migrates .local/web.sqlite3, starts the web API)
tests/
  fixtures/            saved real-world responses
  test_*_adapter.py    deterministic adapter tests
  test_fx.py           FX resolution chain, CNB parsing, cache hermeticity
  test_aggregator.py
  test_optimizer.py
  test_decklist_parser.py
  test_scryfall.py
  test_live_smoke.py   opt-in live tests
docs/
  adapter-plans/       per-shop integration plans from the EU-shop survey
                       (implemented + candidate + dropped shops, with recon notes)
  web-search-contract.md  Web API search / compare / catalog / autocomplete contract
  local-web.md         Local web development + request limits
```

---

*Etiquette*: this server reads only public listing pages, identifies itself with a clear `User-Agent`, caps per-host concurrency at 3, and caches results for 10 minutes to avoid hammering shops. It's intended for personal price-comparison use. If a shop owner asks you to stop, please respect that.
