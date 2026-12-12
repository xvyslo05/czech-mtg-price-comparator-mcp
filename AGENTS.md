# Guide for coding agents

`cz-mtg-compare-mcp` compares Magic: The Gathering single-card prices across Czech and European shops. One Python package (`src/cz_mtg_compare/`) serves two front doors: an MCP server for Claude (`server.py`) and the HTTP backend of the Card Tutor website (`web/`). The website's static frontend lives in a separate, private repository (`czech-mtg-price-comparator-web`), which talks to this backend only through `/v1/*`.

## Read the docs first

Detailed developer documentation is in [`docs/dev/`](docs/dev/README.md). Start with its index, then the document for your area. It describes modules, constants, flows, invariants and gotchas so you do not have to rediscover them from the code. If it is wrong or missing something you needed, fix the document in the same change.

## Commands

```sh
# Tests (the venv lives in the main checkout; from a worktree use its absolute path)
PYTHONPATH=src .venv/bin/python -m pytest -q
PYTHONPATH=src .venv/bin/python -m pytest -q -m live   # hits real shops; opt-in, use sparingly

# Local web backend (with the frontend repo next to this one), see docs/local-web.md
python scripts/dev_web.py

# Database migrations
CZ_MTG_DATABASE_URL=sqlite+aiosqlite:///path/to/app.db .venv/bin/alembic upgrade head

# Lint (ruff 0.17.7, also in the dev extra; rule set in pyproject.toml, see docs/dev/testing.md section 7)
uvx ruff@0.17.7 check src scripts migrations tests
```

`pytest` and `ruff check` must both pass before a change is done (CI runs both on every pull request). Type checking is not configured; say so when you report a change as done.

## Rules

- **Public repository.** No personal data, secrets, hostnames or content from the private web repository in code, docs, tests or commit messages.
- **Honest User-Agent only.** Shop and Scryfall requests go through `http_client.get_client()` and its default `CardTutor/<version> (+<contact>)` header. Never send a browser User-Agent, never retry around a 403 or 429 with other headers. A shop that blocks us gets paused in `adapters/__init__.py` `build_default_adapters` (and, if users should still see it, listed in `web/catalog.py` `LONG_TERM_UNAVAILABLE`).
- **Exactly one web process in production.** Several limits and caches live in process memory (`docs/dev/architecture.md`).
- **User-facing changes update `README.md`** in the same pull request (`CLAUDE.md`), and the matching `docs/dev/` document.
- **Production safety lives in `web/startup_guard.py`.** A new setting that is dangerous in production belongs there, with a test.
- **Tests are the specification.** Adapter changes need fixture-based tests (`tests/fixtures/`); live checks never replace them.
