"""deploy/caddy/Caddyfile: the visitor address the backend rate-limits on.

Static checks always run. The live check runs the real Caddyfile in a local
Caddy (deploy/caddy/check-client-ip.sh) and is skipped when ``caddy`` is not
installed; CI installs it.
"""

from __future__ import annotations

import ipaddress
import re
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parent.parent / "deploy" / "caddy"
CADDYFILE = (DEPLOY / "Caddyfile").read_text()


def _trusted_ranges() -> list[str]:
    match = re.search(r"^\s*trusted_proxies static (.+)$", CADDYFILE, re.M)
    assert match, "the global servers block must list trusted_proxies static"
    return match.group(1).split()


def test_trusted_proxies_are_valid_cloudflare_sized_ranges():
    ranges = [ipaddress.ip_network(r) for r in _trusted_ranges()]
    assert len(ranges) >= 20  # 15 IPv4 + 7 IPv6 at the last check
    assert any(n.version == 4 for n in ranges) and any(n.version == 6 for n in ranges)
    for net in ranges:
        # Never trust a wide or private range: anyone inside it could name a visitor.
        assert net.prefixlen >= (13 if net.version == 4 else 29), net
        assert net.is_global, net
    assert not any(n.is_loopback for n in ranges)


def test_visitor_address_comes_from_the_cloudflare_header_only():
    assert re.search(r"^\s*client_ip_headers CF-Connecting-IP\s*$", CADDYFILE, re.M)


def test_every_backend_proxy_replaces_x_forwarded_for_with_the_client_ip():
    blocks = re.findall(r"reverse_proxy 127\.0\.0\.1:8080\b[^\n]*", CADDYFILE)
    assert len(blocks) == 2, "stream and /v1/* proxies"
    # Each reverse_proxy must be a block carrying the header_up line.
    for match in re.finditer(r"reverse_proxy 127\.0\.0\.1:8080 \{(.*?)\n\t+\}", CADDYFILE, re.S):
        assert "header_up X-Forwarded-For {client_ip}" in match.group(1)
    assert len(re.findall(r"header_up X-Forwarded-For \{client_ip\}", CADDYFILE)) == 2


@pytest.mark.skipif(
    shutil.which("caddy") is None or shutil.which("python3") is None,
    reason="caddy (2.7+) is not installed",
)
def test_live_caddy_resolves_the_client_address():
    result = subprocess.run(
        [str(DEPLOY / "check-client-ip.sh")],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("ok   ") == 6, result.stdout
