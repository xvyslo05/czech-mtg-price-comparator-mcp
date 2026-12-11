# Developer documentation

Detailed documentation of how the backend works, written so that a change can start from here instead of from a search through the code. Each document names its source files, the commit it was verified against, its gotchas, and what to touch for the common changes in its area.

If a document turns out to be wrong or incomplete, fix it in the same change that taught you so. A document that disagrees with the code is a bug.

## Start here

1. [`architecture.md`](architecture.md): the two entry points (MCP server, web backend), the module map, request flows, the concurrency model, every piece of process-memory state (why production runs exactly one process), caches, outbound traffic, error handling.
2. The document for the area you are changing (table below).
3. [`testing.md`](testing.md) before you run or write tests.

## Where to look

| You are changing or debugging | Read |
|---|---|
| How one card search works: name resolution, filters, editions, FX, merging, response | [`search-pipeline.md`](search-pipeline.md) |
| A shop adapter, adding a shop, a shop that changed its site | [`adapters.md`](adapters.md), history in [`../adapter-plans/`](../adapter-plans/) |
| Bulk search: list parser, name check, optimizer strategies, NDJSON stream | [`decklist-and-optimizer.md`](decklist-and-optimizer.md) |
| An HTTP route, middleware, error codes, rate limits | [`http-api.md`](http-api.md); the frontend contract is [`../web-search-contract.md`](../web-search-contract.md) |
| An environment variable or the production startup guard | [`configuration.md`](configuration.md) |
| Sessions, CSRF, passwords, e-mail tokens, Google sign-in, abuse limits, security findings | [`auth-and-security.md`](auth-and-security.md) |
| Plans, daily quota, what is charged, Stripe, feedback | [`quota-and-plans.md`](quota-and-plans.md); operator view in [`../billing.md`](../billing.md) |
| Database tables, migrations, retention | [`data-model.md`](data-model.md) |
| The MCP server and its tools | [`mcp-server.md`](mcp-server.md) |
| Running the stack locally | [`../local-web.md`](../local-web.md), [`testing.md`](testing.md) |
| Deploying, backups, the server | [`../production.md`](../production.md) |

## Rules that hold everywhere

- **One process.** Rate limits, the shop circuit breaker, caches, daily abuse counters and the one-running-list guard live in process memory ([`architecture.md`](architecture.md), "Process-memory state"). Production runs exactly one uvicorn process.
- **Honest User-Agent.** Every request to a shop or Scryfall goes through the shared client in `http_client.py` with `CardTutor/<version> (+<contact>)`. No adapter may send a browser User-Agent or work around a block; a shop that refuses us is paused, not disguised ([`adapters.md`](adapters.md)).
- **This repository is public.** No personal data, secrets, server names or private-repo content in code, docs or tests.
- **User-facing changes update `README.md`** (rule in `CLAUDE.md`), and the matching document here.
- **Constants are referenced by symbol.** The documents name the module and symbol of every limit and default; line numbers are never used because they drift.

## Keeping the documents current

Every document starts with `Verified against commit <sha>`. When you change behaviour described in a document, update the text and that line. When you only touch an unrelated part of a file, leave the line alone.
