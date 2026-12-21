# MCP server

This document covers `cz-mtg-compare-mcp`, the stdio Model Context Protocol server: the transport, every tool with its parameters and behaviour, how account features (login, cart) are gated and how shop credentials are resolved, how it differs from the web backend, and how to run it locally with Claude.

Source files:
- `src/cz_mtg_compare/server.py` (the `FastMCP` instance, tool wrappers, `main`)
- `src/cz_mtg_compare/__main__.py` (`python -m cz_mtg_compare`)
- `src/cz_mtg_compare/service.py` (`CardCompareService`, `default_service`, `require_capability`, `require_login`)
- `src/cz_mtg_compare/credentials.py` (`credentials_for`, `has_credentials`, `CredentialError`)
- `src/cz_mtg_compare/adapters/base.py` (capability flags, `AccountFeatureNotSupported`, default account methods)
- `src/cz_mtg_compare/adapters/__init__.py` (`build_default_adapters`)

Verified against commit 349bea0 and later changes on this branch, on 2026-12-22.

## Transport and process

- `server.py` creates `mcp = FastMCP("cz-mtg-compare")` (`mcp.server.fastmcp`, dependency `mcp>=1.2.0,<2` in `pyproject.toml`; the installed development version at verification time was 1.30.0) and registers tools with `@mcp.tool()`.
- `main()` calls `logging.basicConfig(level=logging.INFO)` and `mcp.run()`. `FastMCP.run`'s default transport is `stdio` (signature checked: `transport='stdio'`); the server never selects another transport. The protocol runs over stdin/stdout, so **never print to stdout** from tool or adapter code; logging goes to stderr through `logging`. After `mcp.run()` returns, `main` closes the shared httpx client (`http_client.close_client`) and ignores a `RuntimeError` from `asyncio.run`.
- Entry points (`pyproject.toml` `[project.scripts]`): `cz-mtg-compare-mcp = cz_mtg_compare.server:main`; `python -m cz_mtg_compare` runs the same `main`. The web server is a separate script (`cz-mtg-compare-web`) and does not need the `web` extra for MCP use.
- There is exactly one `CardCompareService` per process: `service.default_service`, created at import time of `service.py`. It owns the `Aggregator` (adapter instances, per-shop caches, circuit breakers, last-call status), the `DecklistOptimizer` and the `ScryfallClient`. All state is in memory; restarting the process drops cached results, breaker state and shop login sessions.
- There is no authentication, quota, rate limit or user concept in the MCP server: it is a local single-user process driven by the user's MCP client. Environment variables come from the client's server `env` block ([configuration.md](configuration.md)). The database is not used.

## Tools

All tools delegate to `default_service`; the wrappers add no logic (the logic and the tests are in the service/aggregator layer). A tool that raises makes FastMCP return an error result to the client; there is no custom error mapping in `server.py`. `ShopId` is the `Literal` in `models.py` (21 ids, `ALL_SHOPS`); an id outside it is rejected by FastMCP's argument validation before the tool runs.

| Tool | Parameters (default) | Returns | Notes |
|------|----------------------|---------|-------|
| `search_card` | `name: str`, `edition: str\|None = None`, `in_stock_only = True`, `shops: list[ShopId]\|None = None`, `exclude_shops: list[ShopId]\|None = None`, `include_non_playable = False` | `list[Offer]` sorted by `price_czk` | `service.search_card` -> `compare_card(...).offers`. `shops=[]` or `None` both mean all enabled shops (`shops or None`), unlike the web compare route. Name resolution against Scryfall, name and edition filtering, multi-face handling: same as the web compare route (see [`../web-search-contract.md`](../web-search-contract.md)). `name` must be 1-120 chars (`models.MAX_NAME_LENGTH`, enforced by `SearchQuery`; `max_length` is checked before the whitespace trim, so 120 characters plus padding is refused); longer raises a pydantic validation error. Disabled shop ids in `shops` are accepted and ignored (`no_shops` when nothing is left). |
| `list_shops` | none | `list[ShopStatus]` (`shop`, `ok`, `last_error`, `last_offer_count`) | `Aggregator.status()`: last-call state of the enabled adapters, `last_error` is an exception class name. Only reflects searches made by this process. |
| `lookup_card` | `name: str`, `exact = False` | `CardInfo` or `None` | `ScryfallClient.resolve`; fuzzy by default, `None` when Scryfall has no match. Scryfall transport errors propagate as tool errors (only the HTTP route `/v1/cards/lookup` maps them to `502` and the back-off). |
| `optimize_decklist` | `decklist: str`, `in_stock_only = True`, `include_non_playable = False`, `shops = None`, `exclude_shops = None`, `strategy: "cheapest"\|"fewest_shops" = "cheapest"`, `min_condition: "NM"\|"EX"\|"GD"\|"LP"\|"PL"\|"HP"\|None = None` | `DecklistOptimization` | `service.optimize_decklist` -> `DecklistOptimizer.optimize(..., resolve_names=service._resolve_decklist_names)`. Limits: at most `MAX_TOTAL_CARDS` (1000) cards and `CZ_MTG_MAX_UNIQUE_CARDS` (default 100) distinct cards; violations raise `DecklistError` / `ValueError` with a readable message. An item whose name is longer than `MAX_NAME_LENGTH` (120) is a parse error of that item (`line N: name too long` in `parser_errors`); it no longer fails the whole list. When Scryfall name resolution runs past `DECKLIST_RESOLVE_TIMEOUT_S` (45 s) the names resolved so far are kept and the service starts its Scryfall back-off. No progress callback and no plan caps. The docstring of the tool is the contract shown to the model (response shape, strategies, rendering advice); keep it in sync when the response changes. |
| `shop_account_capabilities` | none | `list[dict]` | One row per **enabled** adapter: `shop`, `supports_login`, `supports_cart`, `supports_watchlist`, `credentials_configured` (`credentials.has_credentials`: both `CZ_MTG_<SHOP>_USER` and `_PASS` non-blank; `op://` references are not resolved). The web route `/v1/shops/capabilities` returns the same rows without `credentials_configured`. |
| `shop_login` | `shop: ShopId` | `{"shop": ..., "ok": true}` | `service.shop_login`: `_require_adapter` then `require_login` then `adapter.login()`. |
| `add_to_cart` | `shop: ShopId`, `shop_ref: str`, `count: int = 1` | the shop's raw response (dict) | `require_capability(adapter, "cart")` then `adapter.add_to_cart(shop_ref, count=count)`. `shop_ref` must be passed through verbatim from an `Offer`. |
| `view_cart` | `shop` | dict | `require_capability(.., "cart")`, `adapter.view_cart()`. A `blacklotus` (or `untap`) response that is not JSON gives `{"items": [], "note": "cart response was not JSON"}`; `tolarie` rows carry `cart_item_id` and `row_text`. Login posts never follow redirects (`najada`, `tolarie`, `blacklotus`, `untap`). |
| `clear_cart` | `shop` | `{"removed_items": N}` | Destructive; the tool docstring tells the model to confirm first. |
| `add_to_watchlist` | `shop`, `shop_ref` | dict | `require_capability(.., "watchlist")`. No adapter sets `supports_watchlist = True` at this commit, so it always raises `AccountFeatureNotSupported`. |

Common failures of the account tools (`service.py`):
- `ValueError("shop '<id>' is not enabled (check `list_shops`; the shop may be disabled via CZ_MTG_DISABLED_SHOPS)")` from `_require_adapter` when the id is valid but has no adapter instance (disabled, Cardmarket without credentials, or one of the four adapters not in the default list: `magicmadhouse`, `jkentertainment`, `bazaarofmagic`, `spellenwinkel`).
- `AccountFeatureNotSupported(shop_id, feature)` (`adapters/base.py`, a `RuntimeError`; message `shop '<id>' does not support <feature>`; attributes `shop_id`, `feature`): `feature` is `login`, `cart` or `watchlist` from the service gate (the adapter's own default methods use finer names such as `add_to_cart`).
- `CredentialError` (`credentials.py`, a `RuntimeError`) from `credentials_for` when only one of the pair is set, an `op://` reference cannot be resolved (CLI missing, `op read` failed or timed out after 10 s, empty value), or from the adapter when no credentials are configured at all (message names the two env vars).

## Capability gating

The capability flags are the source of truth for what is exposed, not the presence of methods. `service.require_capability(adapter, feature)` checks `getattr(adapter, f"supports_{feature}", False)` and raises `AccountFeatureNotSupported` otherwise, even if the adapter implements the method; `require_login` does the same for `supports_login`. Flags default to `False` on `ShopAdapter` (`adapters/base.py`).

State at this commit (class attributes in `adapters/*.py`):

| Shop | login | cart | watchlist |
|------|-------|------|-----------|
| `najada`, `blacklotus`, `tolarie`, `rishada` | yes | yes | no |
| `untap` | yes | **no** (the cart code exists but is switched off: each login starts a new Prestashop checkout, so items would vanish) | no |
| `cernyrytir` | no (the new site uses a browser Keycloak login that is not ported) | no | no |
| every other shop incl. `cardmarket` | no | no | no |

Test file: `tests/test_server_capability_gate.py` pins this: `untap` has login true and cart false while the methods still exist (`test_untap_cart_capability_is_false`); `shop_account_capabilities()` reports it (`test_shop_account_capabilities_reports_untap_cart_off`); twelve read-only shops report all three flags false (`NEW_READ_ONLY_SHOPS`); the MCP wrappers `add_to_cart`, `view_cart`, `clear_cart` raise `AccountFeatureNotSupported` for them with `shop_id`/`feature == "cart"`; and `require_capability` reads the flag, not method presence (`UntapAdapter`). More account-feature tests: `tests/test_account_features.py`, `tests/test_account_features_more_shops.py`.

To enable a feature for a shop: implement the adapter methods, set the matching `supports_*` flag to `True`, add tests next to the adapter's, update the README capability matrix and `tests/test_server_capability_gate.py` if the shop was listed there as read-only.

## Shop credentials and sessions

- Credentials come only from the environment: `CZ_MTG_<SHOP>_USER` / `CZ_MTG_<SHOP>_PASS` where `<SHOP>` is the upper-cased shop id (`credentials.credentials_for`). Both unset (or blank) -> `None`; one missing -> `CredentialError`. Values starting with `op://` are resolved by running `op read --no-newline <ref>` (`OP_REFERENCE_PREFIX`, `subprocess.run` with an argv list, timeout `_OP_READ_TIMEOUT_S` 10 s) and cached in the module dict `_resolved_secrets` under a lock for the process lifetime. Literal and `op://` values may be mixed. Tests (`tests/test_credentials.py`) call `reset_secret_cache()`.
- Adapters call `credentials_for("<id>")` inside their own `login`/`_ensure_auth` through `asyncio.to_thread` (an `op read` blocks for up to 10 s and must not stall the event loop; rishada, blacklotus, najada, tolarie, untap) and keep the resulting token or cookie on the adapter instance (for example `NajadaAdapter._auth_token` guarded by `_auth_lock`). Cart calls log in lazily; on a 401 the adapter drops the token, logs in again and retries once (`NajadaAdapter._authed_request`). Sessions live as long as the MCP process.
- `shop_ref` is the opaque per-shop article id on `Offer.shop_ref` (najada: article UUID; tolarie and rishada: numeric id; rishada validates it is numeric; the README also says rishada clamps the count to stock, not re-verified here). Offers from shops without account support have `shop_ref = None`.
- Searches made after a login go out with the same shared `httpx` client; whether the shop correlates them with the account is shop-specific and not verified here.
- The web backend must never hold these variables in production (startup guard, see [configuration.md](configuration.md)): HTTP search routes would otherwise run under the operator's account.

## Differences from the web backend

| Aspect | MCP server | Web backend |
|--------|------------|-------------|
| Process / transport | stdio, one local user | uvicorn HTTP, many anonymous and logged-in users |
| Shared code | `CardCompareService`, `Aggregator`, adapters, `DecklistOptimizer`, `ScryfallClient`, `fx` | same |
| Quota, plans, rate limits, sessions, DB, billing, mail | none | all (see [http-api.md](http-api.md)) |
| Shops searched | every enabled adapter unless `shops` / `exclude_shops` / `CZ_MTG_DISABLED_SHOPS` | plan-limited shop set when the quota is enabled |
| Account features (login, cart, watchlist) | yes, via env credentials | no routes; only the read-only capability list |
| Decklist limits | 1000 total, `CZ_MTG_MAX_UNIQUE_CARDS` distinct | additionally the plan's `bulk_max_cards`, one running search per user |
| Decklist progress / name check | none | NDJSON stream and `/v1/decklists/check` |
| `search_card` vs web | `search_card` returns offers only | `compare` returns per-shop status and quota; `search` returns offers only |
| Empty `shops` list | all shops (`search_card`, `optimize_decklist`) | `compare`: no shops (`no_shops`); the query string cannot express it anyway |
| Cardmarket | enabled when the four `MKM_*` variables are set | refused by the production guard |
| Errors | exceptions become MCP tool errors | JSON `detail` bodies, see the status table in http-api.md |

The web exception handler for `AccountFeatureNotSupported` (409) exists for a future HTTP exposure of account features and is never triggered over HTTP today.

Another difference: Rishada remembers a failed login during a search for `LOGIN_RETRY_AFTER_S` (600 s) and searches anonymously meanwhile instead of retrying the login on every search; this matters only where credentials are configured, i.e. the MCP server (the web production guard refuses shop credentials).

## Running locally with Claude

1. Install into a virtualenv from the clone: `python3 -m venv .venv && source .venv/bin/activate && pip install -e .` (README, Install method D; the `dev` extra adds pytest, the `web` extra adds the HTTP stack).
2. Smoke test: `python -m cz_mtg_compare` starts the server and waits for MCP messages on stdin (Ctrl+C to exit); it prints nothing on stdout by itself.
3. Claude Desktop: add to `claude_desktop_config.json` (`mcpServers`) an entry with `"command": "<repo>/.venv/bin/python"`, `"args": ["-m", "cz_mtg_compare"]` and optionally an `"env"` object for any variable in [configuration.md](configuration.md) (credentials, `CZ_MTG_DISABLED_SHOPS`, `MKM_*`, `CZ_MTG_CONTACT`, ...). Restart the app fully after changing the config. The README documents uvx, pipx and pip install variants and the config file locations per OS.
4. Claude Code CLI: Not verified in this repository (no `.mcp.json` or CLI instructions exist in it); the generic form is registering the same command and args with `claude mcp add`. Verify with `claude mcp list` and by asking the model to call `list_shops`.
5. Check it works: the client should list the ten tools above; ask for a card price and watch stderr logs (INFO level; the MCP client usually exposes them in its MCP log).
6. Tests that need no network: `pytest` (adapters run against fixtures in `tests/fixtures/`); `pytest -m live --override-ini="addopts="` runs opt-in live smoke tests (`tests/test_live_smoke.py`) against real shops and Scryfall.

## Gotchas

- The tool docstrings in `server.py` are the model-facing documentation. Changing a parameter or response shape without updating the docstring (and README "What you can ask Claude") misleads the model.
- `search_card`'s `name` limit (120) comes from `SearchQuery` (`models.MAX_NAME_LENGTH`); `optimize_decklist` has no per-name check at the tool layer, the parser reports over-long names as `name too long` parse errors.
- `list_shops` shows state of this process only; right after start every shop is reported with its initial status and no offer count.
- `shop_account_capabilities` lists only enabled adapters; a disabled shop is absent, not `false`.
- Anything written to stdout (a stray `print`) corrupts the stdio protocol.
- The default adapter list excludes `MagicMadhouseAdapter`, `JkEntertainmentAdapter`, `PlayinAdapter` and the two `BazaarGamesAdapter` instances for `bazaarofmagic` and `spellenwinkel` (comments in `build_default_adapters`), so those ids exist in `ShopId` but any tool call naming them raises "not enabled" for account tools and is silently empty for searches.
- `AccountFeatureNotSupported` and `CredentialError` are `RuntimeError`s; callers that catch `ValueError` for "bad input" will miss them.
- Shop login state is per adapter instance in `default_service`; tests that need a clean state build their own `CardCompareService`.

## Changing this safely

- **Add or change a tool**: edit `server.py` (decorator, signature, docstring) and the matching `CardCompareService` method; keep the wrapper thin. Update README ("Verify it's working" tool list, "What you can ask Claude", account pipeline notes) as required by the repo `CLAUDE.md`. Tests: `tests/test_service.py` and area tests for behaviour, `tests/test_server_capability_gate.py` for gating, `tests/test_account_features.py` for account flows.
- **Add an account feature to an adapter**: see "Capability gating" above; credentials always through `credentials_for(<shop id>)`, never a new env name.
- **Change credential resolution**: `credentials.py` only; `tests/test_credentials.py` mocks `shutil.which` and `subprocess.run`.
- **Share a behaviour with the web**: put it in `service.py` (both surfaces call it) rather than in `server.py` or `web/app.py`.
