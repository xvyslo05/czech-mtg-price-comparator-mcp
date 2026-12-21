# Testing

Layout and conventions of the test suite, the shared fixtures and helpers, how web tests build the app and its database, how to run everything (including the opt-in live tests and the local web stack), lint, and CI.

Source files: `tests/conftest.py`, `tests/_factories.py`, `tests/_web_env.py`, `tests/fixtures/`, `pyproject.toml` (`[tool.pytest.ini_options]`, `[project.optional-dependencies]`), `scripts/dev_web.py`, `docs/local-web.md`, `.github/workflows/ci.yml`, `.github/workflows/publish.yml`.

Verified against commit 349bea0 and later changes on this branch, on 2026-12-22.

## 1. Size and layout

`PYTHONPATH=src .venv/bin/python -m pytest --collect-only -q | tail -1` reports `1583/1593 tests collected (10 deselected)`: 1593 tests in total, 1583 selected by default. The 10 deselected ones are the `live` tests: 7 in `tests/test_live_smoke.py`, 1 in `tests/test_optimizer.py` (`test_optimizer_handles_full_commander_deck_live`) and 2 in `tests/test_scryfall.py`. All ten send real requests (shops or Scryfall). In a git worktree the main checkout's virtualenv imports the main checkout's installed package unless `PYTHONPATH=src` is set from the worktree; without it the collection of the newer test files fails on imports. `tests/` is a package (`tests/__init__.py`), so helpers are imported relatively (`from ._factories import StubAdapter`).

| Area | Files (pattern) |
|---|---|
| Shop adapters (parsing and HTTP behaviour) | `test_<shop>_adapter.py`, `test_adapters_http.py`, `test_adapter_robustness.py`, `test_account_features*.py`, `test_cardmarket_adapter.py` |
| Aggregator, service, optimizer | `test_aggregator*.py`, `test_service*.py`, `test_optimizer*.py`, `test_shop_circuit_breaker.py`, `test_soft_deadline.py`, `test_shop_optout.py`, `test_server_capability_gate.py` |
| Review fixes (2026-12-11, one file per area) | `test_review_core.py` (39 tests: cache key, sanitizing, `is_same_site`, Scryfall alias map and failure memory, FX retry, multi-name errors, blank edition, backoff, decklist resolution timeout), `test_review_adapters.py` (13: Black Lotus cap, Faraos partial pages, Magic Store lookup bound, Rishada login retry, credentials off the event loop), `test_review_web.py` (24: name length on all card routes, decklist caps and check fail-open, lookup 502, lifespan shutdown, stream slot release, mail cap order, 500 with headers, no-store prefixes), `test_review_auth.py` (11: expired sessions, Google identity and ID token claims, pinned Argon2 parameters, rate-limit buckets) |
| User-Agent guard | `test_honest_user_agent.py` (5 tests: no adapter module contains `Mozilla/`, requests carry `CardTutor/...`) |
| Matching, parsing, normalisation | `test_name_match.py`, `test_normalize.py`, `test_editions.py`, `test_filters.py`, `test_decklist_parser.py`, `test_decklist_names_security.py`, `test_multiface_search.py`, `test_name_filter_service.py`, `test_compare_name_resolution.py` |
| Infrastructure | `test_http_pacing.py`, `test_cache.py`, `test_fx.py`, `test_credentials.py`, `test_scryfall*.py`, `test_search_diagnostics.py` |
| Web API (FastAPI) | `test_web_api.py`, `test_web_compare.py`, `test_web_autocomplete.py`, `test_web_prints.py`, `test_web_decklist_check.py`, `test_web_decklist_stream.py` |
| Auth and security | `test_web_auth_passwords.py`, `test_web_auth_sessions.py`, `test_web_email_verification.py`, `test_web_account_security.py`, `test_web_oauth_google.py`, `test_web_mailer_smtp.py`, `test_web_abuse_limits.py`, `test_web_rate_limit.py`, `test_web_client_ip.py`, `test_web_security_hardening.py`, `test_web_beta_hardening.py` |
| Quota, billing, feedback | `test_web_quota.py`, `test_web_billing.py`, `test_stripe_client.py`, `test_stripe_setup.py`, `test_web_feedback.py`, `test_web_saved_lists.py` |
| Database and scripts | `test_db.py`, `test_beta_stats.py` |
| Live (opt-in) | `test_live_smoke.py` |

`tests/fixtures/` holds 77 files: saved shop responses (HTML and JSON, named `<shop>_<query>[_<variant>].<ext>`), sample decklists (`krenko_commander_100.txt`) and an exchange-rate sample (`cnb_denni_kurz.txt`). Adapter tests load them with the `load_fixture` fixture (reads UTF-8 text) or `fixtures_dir`. To refresh a fixture, save the real response by hand; the files are static and the parser tests are the contract for them. Fixture names with a date (for example `blacklotus_lightning_bolt_2026-11-26.html`) are snapshots of a shop layout at that date.

Architecture-level tests for the auth and quota code are mapped to the security findings in `auth-and-security.md` section 12.

## 2. pytest configuration

From `pyproject.toml`:

```
[tool.pytest.ini_options]
asyncio_mode = "auto"
markers = ["live: hits real shop websites; opt-in via -m live"]
testpaths = ["tests"]
addopts = "-m 'not live'"
```

- `asyncio_mode = "auto"` (pytest-asyncio): every `async def test_*` and async fixture runs on an event loop without a marker. Many files still carry `@pytest.mark.asyncio`; it is redundant. Each test gets its own loop.
- `addopts = "-m 'not live'"` is why live tests are skipped by default. A later `-m` on the command line replaces it (`-m live` runs only live tests).
- Dev extra (`pip install -e ".[dev]"` or the pinned `requirements.lock`): `pytest`, `pytest-asyncio`, `respx`, `build`, `twine`, plus the web stack (`fastapi`, `sqlalchemy[asyncio]`, `alembic`, `aiosqlite`, `argon2-cffi`, `pydantic[email]`, `authlib`, `joserfc`, `tzdata`). `httpx` comes from the core dependencies. Web tests need the dev extra; the MCP-only install cannot import `cz_mtg_compare.web`.

## 3. Shared fixtures (`tests/conftest.py`)

All of these are `autouse` unless noted, so every test runs hermetically:

| Fixture | Effect |
|---|---|
| `_public_base_url_loopback` | `CZ_MTG_PUBLIC_BASE_URL=http://localhost:8080` for every test (a bare `create_app()` refuses to start without it). Tests of the refusal or of production behaviour `delenv` / `setenv` it themselves. `conftest.py` also does `os.environ.setdefault(...)` at import so the module-level `app = create_app()` in `web/app.py` can be imported during collection. |
| `_isolate_fx_cache` | Points `CZ_MTG_FX_CACHE` at a per-test tmp dir and resets the FX module cache before and after, so a developer's real rate cache never leaks in. |
| `_offline_default_scryfall` | Replaces `cz_mtg_compare.service.ScryfallClient` with `_OfflineScryfall` (resolves nothing, autocompletes nothing), so a `CardCompareService` built without a Scryfall client never touches the network or the real cache. |
| `_quota_and_billing_off_by_default` | `CZ_MTG_QUOTA_ENABLED=false` and removes the Stripe, dev-fake and quota-secret variables. Quota and billing tests opt in with explicit `QuotaSettings(enabled=True, ...)` and an injected provider. |
| `_no_host_pacing` | Empties the per-host pacing state in `http_client` (`HOST_MIN_INTERVAL_S`, locks, next-start, pause tables) so adapter tests are not slowed down and state does not leak. Pacing tests set their own intervals. |
| `_reset_http_client` | Closes the shared `httpx.AsyncClient` after each test (it is bound to the creating event loop; pytest-asyncio makes a new loop per test). |
| `fixtures_dir`, `load_fixture` (not autouse) | Path to `tests/fixtures`, and a loader returning a file's text. |

Consequence: tests that need a particular environment variable must `monkeypatch.setenv` it inside the test; do not rely on the process environment.

## 4. Factories (`tests/_factories.py`)

- `make_offer(shop, name, price, *, edition, set_code, condition, language, foil, stock_qty, url)` builds an `Offer` with defaults (`tolarie`, `Lightning Bolt`, 50 CZK). A new `Offer` field is added here once.
- `StubAdapter(shop_id, offers=None, *, table=None, raise_exc=None, delay_s=0.0, track_concurrency=False)`: a `ShopAdapter` returning either a fixed list (`offers`) or a mapping from lower-cased query name to offers (`table`); optional exception, delay and peak-concurrency tracking; `call_count`; drops out-of-stock offers when the query says `in_stock_only`, like real adapters.
- `FakeScryfall` and `fake_card(name, layout)`: a scripted Scryfall double (`exact`, `resolvable`, `partial`, `completions`, failures; records `resolve_calls`, `exact_many_calls`, `autocomplete_calls`) and a `CardInfo` builder.

## 5. How web tests build the app and the database

`create_app(...)` takes every collaborator as an optional argument (`service`, `db_settings`, `auth_settings`, `mailer`, `google_oauth_settings`, `google_oauth_client`, `rate_limit_settings`, `quota_settings`, `billing_provider`, `clock`), which is the test seam: inject fakes instead of patching. Injecting `db_settings` OR `auth_settings` skips the "base URL is required" check in `create_app`. Each injected object skips only its own item of the production guard (`db_settings` the database item, `auth_settings` the cookie-secure item, `mailer`, `quota_settings` likewise; see `configuration.md`); the guard itself still runs when `CZ_MTG_PUBLIC_BASE_URL` is non-loopback.

Two styles are used.

**Style A: `TestClient` and a synchronous schema** (`test_web_auth_*`, `test_web_account_security.py`, `test_web_email_verification.py`, `test_web_oauth_google.py`, `test_web_feedback.py`, `test_db.py`):

1. A file SQLite database in `tmp_path` (an in-memory database would give each connection its own empty database, so the schema built up front would be invisible to the app).
2. `Base.metadata.create_all(sqlalchemy.create_engine("sqlite:///.../x.sqlite"))` creates the tables synchronously.
3. `create_app(db_settings=DatabaseSettings(url="sqlite+aiosqlite:///..."), auth_settings=AuthCookieSettings(secure=False, samesite="lax", session_ttl=timedelta(hours=1)), mailer=<recording fake>, rate_limit_settings=RateLimitSettings(auth_per_minute=1000))`. The rate-limit argument differs per file (several raise only `auth_per_minute`; `test_web_feedback.py` takes it from a parameter); only `Env` raises the search and optimize limits too.
4. `with TestClient(app) as c:` (the `with` runs the lifespan; without it there is no `session_factory` and every request is anonymous, see `auth-and-security.md` Gotchas).
5. The sync engine is used to insert, read and assert rows directly.

**Style B: the `Env` helper** (`tests/_web_env.py`; used by `test_web_quota.py`, `test_web_billing.py`, `test_web_abuse_limits.py`, `test_web_beta_hardening.py`, `test_web_security_hardening.py`, `test_web_decklist_check.py`, `test_web_decklist_stream.py`, `test_compare_name_resolution.py`):

```python
async with Env(tmp_path, quota=QuotaSettings(enabled=True, hash_secret="x"), billing_provider=prov) as env:
    c, user_id = await env.user("a@example.com")       # signed up through the API, verified in the DB
    r = await c.get("/v1/cards/compare", params={"name": "Card A"})
    env.clock.advance(days=1)
    env.rows(Subscription.__table__, user_id=user_id)
```

`Env` creates a file SQLite database with `create_all`, a service with one `_EchoAdapter("cernyrytir")` (returns one offer carrying the searched name) unless you pass `service=` or `adapter=`, and the app with: `AuthCookieSettings(secure=False, samesite="lax", session_ttl=1 hour)` (so cookie names are plain `cz_session` / `cz_csrf`), a no-op `_Mailer`, `RateLimitSettings(auth_per_minute=1000, search_per_minute=1000, optimize_per_minute=1000)`, quota `QuotaSettings(enabled=True, hash_secret="test-secret")` unless given, the given billing provider, and a mutable `Clock` starting `2026-12-01 10:00 UTC`. `async with` enters the app lifespan manually (so the startup maintenance pass runs). Members:

- `client(ip="203.0.113.5")`: an `httpx.AsyncClient` over `httpx.ASGITransport(app, client=(ip, 4000))`; the IP is what quota, rate limiting and signup caps see, so different clients can be different visitors.
- `user(email, verified=True, ip=...)`: gets a CSRF token, signs up through `/v1/auth/signup` (password `PASSWORD = "longpassword"`), flips `email_verified` directly in the database, presets the client's `X-CSRF-Token` header from the CSRF cookie, returns `(client, user_id)`.
- `rows(table, **where)`: synchronous read through the side engine.
- `set_subscription(user_id, plan, status, period_end, sub_id, customer_id)`: replaces the user's `subscriptions` row.
- `Clock` (callable returning a datetime, `advance(**timedelta_kwargs)`) and `utc(...)` helpers; the same clock is given to the app, so day rollovers and expiries are tested without sleeping.

Note `Env` hard-codes the default adapter to the shop `cernyrytir`, the anonymous tier's only shop; tests of other tiers pass an `adapter` or `service` with the shops they need (`test_web_quota.py` has a `multi_shop_env` helper).

Other conventions:

- Pure-unit and ASGI-middleware tests construct the middleware around a tiny ASGI app and drive it with `httpx.ASGITransport` (`test_web_rate_limit.py`, `test_web_security_hardening.py`).
- Time: inject a clock (`create_app(clock=...)`, `RateLimitMiddleware(clock=...)`, `MailBudget(clock=...)`, `AddressMailCap(clock=...)`) rather than patching `time`.
- Mailers: a recording fake with the two `send_*` methods; `SmtpMailer` is tested by patching `cz_mtg_compare.web.mailer.smtplib.SMTP` / `SMTP_SSL` (`test_web_mailer_smtp.py`).
- Google OAuth: a fake implementing `GoogleOAuthClient` passed as `google_oauth_client` (`test_web_oauth_google.py`); the JWKS cache is tested separately with a fake `http` object and a fake clock (`test_web_security_hardening.py`).
- Billing: a `FakeProvider` in `test_web_billing.py` (records calls, can be told to fail a method) for route logic, and the real `StripeBillingProvider` over `respx` with real HMAC signatures for wire behaviour (`test_stripe_client.py`, `test_stripe_provider_end_to_end_webhook`).
- Migrations are tested by running `python -m alembic ...` in a subprocess with `CZ_MTG_DATABASE_URL` pointing at a temporary file (alembic calls `asyncio.run`, which cannot nest in a pytest-asyncio loop), and by loading migration 0009 with `importlib` against a hand-made table (`tests/test_db.py`). `create_all` is what every other test uses.

### 5.1 HTTP mocking with respx

Outgoing HTTP (shop sites, Scryfall, Stripe, GitHub, Google JWKS) is mocked with `respx`, which patches `httpx` globally. Typical use:

```python
@respx.mock
async def test_something():
    route = respx.get("https://api.scryfall.com/cards/named").respond(200, json={...})
    ...
    assert route.called
```

`@respx.mock` makes unmatched requests fail (no accidental network). Examples: `tests/test_stripe_client.py` (request shape and idempotency keys), `tests/test_web_feedback.py` (`ISSUES_URL`, mirror request headers and body), `tests/test_scryfall*.py`, the adapter tests that exercise fetching (`respx` is used by 23 test files). Parser tests that do not fetch call `adapter.parse(html, query)` on a fixture file instead.

## 6. Running tests

From the repository root (the virtualenv is `.venv`; in this project's git worktrees it lives in the main checkout):

```bash
PYTHONPATH=src .venv/bin/python -m pytest -q                  # everything except live
PYTHONPATH=src .venv/bin/python -m pytest tests/test_web_quota.py -q
PYTHONPATH=src .venv/bin/python -m pytest -k "csrf and not oauth" -q
PYTHONPATH=src .venv/bin/python -m pytest --collect-only -q | tail -1   # count
PYTHONPATH=src .venv/bin/python -m pytest -m live -q          # live tests, real network
```

`PYTHONPATH=src` is needed unless the package is installed in editable mode; the migration tests spawn `python -m alembic`, which imports `cz_mtg_compare` from the environment (they inherit your `PYTHONPATH`; `_alembic` in `test_web_abuse_limits.py` sets it explicitly, `test_db.py` relies on the inherited environment or an editable install).

**Live tests** (`tests/test_live_smoke.py`, marker `live`): hit real shop websites (adapter smoke per shop, aggregator multi-shop search). They are excluded by default, never run in CI, and can fail when a shop changes its site or is down; failures there are signals to re-capture fixtures and fix the adapter, not flaky infrastructure. Run them sparingly: they send real requests to shops.

**Local web stack:** `python scripts/dev_web.py` from the repository root (requires `<repo>/.venv` with the web extra; it exits with a message otherwise). It sets local defaults without overriding an existing value (`CZ_MTG_DATABASE_URL` -> `.local/web.sqlite3`, `CZ_MTG_COOKIE_SECURE=false`, `CZ_MTG_PUBLIC_BASE_URL=http://127.0.0.1:5173`, `CZ_MTG_FX_CACHE=.local/cache`, `CZ_MTG_BILLING_DEV_FAKE=true` when no Stripe key is set), runs `alembic upgrade head` on the local database unless you set `CZ_MTG_DATABASE_URL` yourself, and `exec`s `python -m cz_mtg_compare.web.main --host 127.0.0.1 --port 8080`. The sibling web frontend runs on port 5173 (`cd ../czech-mtg-price-comparator-web && PORT=5173 npm run dev`). Details and the limits that apply locally: `docs/local-web.md`.

## 7. Lint, types, CI

### 7.1 Lint (ruff)

Ruff is the only linter. It is pinned (`ruff==0.17.7`) in the `dev` extra of `pyproject.toml` and in `.github/workflows/ci.yml`, and the rule set is an explicit list in `[tool.ruff.lint] select`, because the default rules change with every ruff release. Bump the version and fix the new findings in one change. The formatter is not used; do not run `ruff format`.

```bash
ruff check src scripts migrations tests            # must print "All checks passed!"
uvx ruff@0.17.7 check src scripts migrations tests # without installing it (same pinned version)
```

`target-version` is `py311` (the `requires-python` floor). Selected rules: `E4`, `E7`, `E9` and `F` (pycodestyle errors that are not style, pyflakes), `I` (import order), `B` (bugbear), `UP` (pyupgrade), `BLE` (blind `except`), `SIM`, `C4`, `PIE`, `RET`, `RUF`.

- Left out: `RUF001`, `RUF002`, `RUF003` (ambiguous unicode). The code base handles Czech text, typographic quotes, dashes and non-breaking spaces on purpose (name normalisation, decklist parsing, the tests of both), so these would only produce noise.
- `B008` is not suppressed with `noqa`: `fastapi.Depends`, `Query`, `Header`, `Body`, `Path`, `Cookie` and `zoneinfo.ZoneInfo` are listed in `[tool.ruff.lint.flake8-bugbear] extend-immutable-calls` (this also covers `RUF009` for the `ZoneInfo` dataclass default).
- `per-file-ignores`: `tests/**` ignores `B018`, where a bare expression (`env.app`, `httpx.Headers(...).raw`) is the assertion that it does not raise.
- `migrations/` is linted like the rest, but Alembic revisions are history: change imports or syntax only, never logic.

**`noqa` convention.** Always name the rule and give a reason in the same comment: `except Exception:  # noqa: BLE001 - corrupt cache entry: refetch`. A broad `except Exception` is kept where it is intentional: adapters must never crash a search on unexpected HTML or network errors, Scryfall and cache reads are best effort, password verification must never raise. Prefer a narrow exception type when the code proves nothing else can be raised, and `contextlib.suppress(...)` for a plain `try/except/pass`. Do not keep `noqa` for rules that are not selected (`RUF100` removes unused suppressions). Other deliberate suppressions: `UP042` on `Condition` and `DeckSection` (`(str, Enum)` is kept because `StrEnum` changes `str()` and `format()` output), `E402` on the Rishada imports in `tests/test_account_features.py`.

### 7.2 Types

No type checker (`mypy`, `pyright`) is configured, and there is no pre-commit file. A change is clean when `ruff check` and the test suite pass; say that types are unchecked when you report it.

### 7.3 CI

`.github/workflows/ci.yml` runs on every `pull_request` and on `push` to `main` (read-only `contents` permission, one run per ref, a newer push cancels the older run). Two jobs on `ubuntu-24.04`:

- **lint**: Python 3.12, `pip install ruff==0.17.7`, `ruff check src scripts migrations tests`.
- **test**: Python 3.12 (production runs Ubuntu 24.04 with its system Python 3.12), pip cache keyed on `requirements.lock`. It installs the way production does (`docs/production.md`): `pip install --require-hashes --only-binary :all: -r requirements.lock`, then `pip install --no-deps --no-build-isolation --no-index -e '.[web]'` (editable because the package reads its version from installed metadata, which a test checks), and runs `python -m pytest -q`. Live tests stay deselected through `addopts` in `pyproject.toml`, so CI never touches real shops.

`requirements.lock` is written by `uv pip compile --universal --generate-hashes --only-binary :all:` (the full command is in its header and in `docs/production.md`, Running notes). It covers the `web` and `dev` extras for every platform, including `hatchling` (the build backend) and `editables` (needed by the editable install), which is why the project installs without build isolation or an index. A pin without a wheel for Linux and CPython 3.12 shows in this job.

The other workflow is `.github/workflows/publish.yml` (tag `v*` or manual): it installs the same hash-locked file, builds the sdist and wheel with `python -m build --no-isolation` and smoke-tests that the wheel installs and the MCP entry point loads. It does not run `pytest` or ruff.

Every action in both workflows is pinned to a commit, with the version in a comment; `.github/dependabot.yml` proposes updates monthly, grouped into one pull request.

### 7.4 Other

- `README.md` must be updated in the same change for user-facing behaviour (`CLAUDE.md` rule).
- The exploratory QA scripts and notes (`EXPLORATORY-TESTING*.md`, `qa-round3/`) live outside the repository, in the project folder above it.

## Gotchas

- A test that creates the module-level state (`web/app.py` builds `app = create_app()` at import and hashes a dummy password) needs `CZ_MTG_PUBLIC_BASE_URL` set before collection; `conftest.py` does that with `setdefault`.
- `create_all` is not the migrations: a test passing on `Env` does not prove the production schema (`data-model.md` section 5). The migrations ARE exercised, in subprocesses, by `tests/test_db.py`: `test_alembic_migration_matches_orm_metadata` (columns), `test_alembic_schema_has_no_drift_from_orm_models` (indexes and unique constraints through alembic's `compare_metadata`, so a model edit without a migration, or the reverse, fails), `test_alembic_refuses_unset_or_in_memory_database_url` and `test_alembic_downgrade_clean`.
- The default conftest turns quota off. A web test that exercises quota, tiers or attempts must build `QuotaSettings(enabled=True, hash_secret=...)` explicitly; with the env default the gate is skipped and the test may pass for the wrong reason.
- `TestClient` without `with` skips the lifespan; sessions silently never load.
- Cookie names in tests are plain because `AuthCookieSettings` is constructed directly with `secure=False`; the `__Host-` names only come from `from_env()` (`test_host_prefixed_cookie_names_only_for_secure_cookies`).
- Rate limits: `Env` raises the auth, search and optimize limits to 1000 per minute; the Style A fixtures raise at most `auth_per_minute` and keep the default search (60) and optimize (3) limits. A test that checks limiting passes its own small `RateLimitSettings`.
- The in-memory counters (`DailyCounter`, `AddressMailCap`, `MailBudget`, rate buckets) are per `create_app` / per middleware instance, except the password semaphore, which is module-level.
- Live tests need network and can break without a code change; the 10 of them (see section 1) are not only in `test_live_smoke.py`: one optimizer test and two Scryfall tests carry the marker too.
- `tests/conftest.py` `_OfflineScryfall` replaces `cz_mtg_compare.service.ScryfallClient` only for services constructed inside a test. `default_service` (built at import) and the Scryfall client that `adapters/magicstore.py` creates for itself are real clients; a test touching them must inject its own or mock the HTTP with `respx`. The stub has `resolve`, `exact_many`, `exact_cached`, `printed_names`, `autocomplete`, `prints` and `popular_containing`.
- `tests/test_honest_user_agent.py` scans every `adapters/*.py` for the text `Mozilla/` and sends one request through `TraderOnlineAdapter`, `MagicMadhouseAdapter` and `BazaarGamesAdapter` to check the `User-Agent` header (`USER_AGENT`, `CardTutor/...`). A new adapter containing `Mozilla/` fails it; one that sets another agent string is caught only if you add it to the parametrized list.
- Subprocess migration tests are slower than the rest (they start Python and alembic).

## Changing this safely

- New adapter: fixture files in `tests/fixtures/<shop>_*`, `tests/test_<shop>_adapter.py` with `load_fixture` and `adapter.parse`; add the shop to `test_live_smoke.py` only if it should be smoke-tested live; if it is enabled by default add its id to `UNCONDITIONAL_SHOPS` in `tests/test_shop_optout.py`, if it is not, check `test_dead_shops_not_in_default_set` there. Offers must pass the aggregator's central checks (price above zero, `https` link on the adapter's `base_url` host) or they vanish in tests that go through `Aggregator`.
- New web route: use Style A for simple request/response tests, `Env` when quota, sessions, several clients or a mutable clock are involved; remember the rate-limit and CSRF expectations (`auth-and-security.md`).
- New env var: test the parsing (valid, invalid, default) like `test_settings_from_env_validation` in `tests/test_web_quota.py`, using `monkeypatch.setenv`.
- New DB column or table: update `tests/test_db.py` drift expectations and any helper that inserts rows with explicit columns (`Env.set_subscription`).
- New external HTTP dependency: mock with `respx` and add a failure test that proves no upstream text leaks into responses or logs (see `test_provider_failure_does_not_leak_detail`).
- Anything time-dependent: take a clock parameter and use `Clock` / `utc` from `tests/_web_env.py`.
- If you add a linter or CI test workflow, record it here and in `README.md`.
