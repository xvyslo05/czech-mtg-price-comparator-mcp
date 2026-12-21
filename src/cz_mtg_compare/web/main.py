"""``cz-mtg-compare-web`` console-script entry point.

Usage::

    cz-mtg-compare-web                    # serves on 127.0.0.1:8080
    cz-mtg-compare-web --host 0.0.0.0     # listen on all interfaces
    cz-mtg-compare-web --port 9000        # custom port
    cz-mtg-compare-web --reload           # autoreload on file changes (dev)

The companion ``cz-mtg-compare-mcp`` entry point continues to ship the
stdio MCP server unchanged.
"""

from __future__ import annotations

import argparse
import logging
import os


def main() -> None:
    parser = argparse.ArgumentParser(prog="cz-mtg-compare-web")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--reload", action="store_true")
    parser.add_argument(
        "--log-level",
        default="info",
        choices=["critical", "error", "warning", "info", "debug", "trace"],
    )
    args = parser.parse_args()

    # The startup guard recognises production by this variable; without it
    # every production check would be off.
    if not os.environ.get("CZ_MTG_PUBLIC_BASE_URL", "").strip():
        raise SystemExit(
            "CZ_MTG_PUBLIC_BASE_URL is not set. Set it to the public origin "
            "(https://cardtutor.example) or, for local work, a loopback URL "
            "(http://127.0.0.1:8080)."
        )

    import uvicorn

    logging.basicConfig(level=args.log_level.upper())
    uvicorn.run(
        "cz_mtg_compare.web.app:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level=args.log_level,
        server_header=False,
        # Caddy logs every request; this line would put query strings (searched
        # names, OAuth code and state) into the journal.
        access_log=False,
        # Only these peers may set the client address via X-Forwarded-For.
        proxy_headers=True,
        forwarded_allow_ips=os.environ.get("CZ_MTG_TRUSTED_PROXIES", "127.0.0.1"),
    )


if __name__ == "__main__":
    main()
