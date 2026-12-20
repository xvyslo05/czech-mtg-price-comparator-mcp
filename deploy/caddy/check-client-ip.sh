#!/usr/bin/env bash
# Checks the client-address handling of deploy/caddy/Caddyfile with a real,
# local Caddy: a tiny backend echoes the X-Forwarded-For it receives.
#   case trusted:   loopback stands in for Cloudflare -> CF-Connecting-IP wins
#   case untrusted: the real Cloudflare list         -> CF-Connecting-IP and a
#                   forged X-Forwarded-For are ignored, the peer itself is used
# Needs caddy and python3. Uses ports 18080/18081 and a temporary directory.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
tmp="$(mktemp -d)"
pids=()
cleanup() { for p in "${pids[@]:-}"; do kill "$p" 2>/dev/null || true; done; rm -rf "$tmp"; }
trap cleanup EXIT

mkdir "$tmp/www"; echo ok >"$tmp/www/index.html"
cat >"$tmp/echo.py" <<'PY'
import http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = ("%s" % self.headers.get("X-Forwarded-For")).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", 18080), H).serve_forever()
PY
python3 "$tmp/echo.py" & pids+=($!)

# The real Caddyfile, with the domain, port, web root and log block swapped for local ones.
python3 - "$here/Caddyfile" "$tmp" <<'PY'
import re, sys
src, tmp = sys.argv[1:]
s = open(src).read()
s = s.replace("{$CARDTUTOR_DOMAIN}", "http://127.0.0.1:18081")
s = re.sub(r"\tlog \{.*?\n\t\}\n\n", "", s, flags=re.S)
s = s.replace("127.0.0.1:8080", "127.0.0.1:18080").replace("/var/www/cardtutor/current", tmp + "/www")
# No admin endpoint: it would clash with a Caddy that already runs on this machine.
assert s.startswith("# Card Tutor") and "\n{\n" in s
s = s.replace("\n{\n", "\n{\n\tadmin off\n", 1)
open(tmp + "/untrusted.caddy", "w").write(s)
open(tmp + "/trusted.caddy", "w").write(re.sub(r"trusted_proxies static [^\n]*", "trusted_proxies static 127.0.0.1/32", s))
PY

fail=0
expect() { # name expected actual
  if [ "$2" = "$3" ]; then echo "ok   $1 -> $3"; else echo "FAIL $1: expected $2, got $3"; fail=1; fi
}
run_case() {
  caddy run --config "$tmp/$1.caddy" --adapter caddyfile >"$tmp/$1.log" 2>&1 & local cp=$!
  pids+=($cp)
  for _ in $(seq 1 40); do curl -s -o /dev/null http://127.0.0.1:18081/v1/x && break; sleep 0.25; done
  local url=http://127.0.0.1:18081
  if [ "$1" = trusted ]; then
    expect "trusted: CF header beats forged XFF" 203.0.113.7 "$(curl -s -H 'CF-Connecting-IP: 203.0.113.7' -H 'X-Forwarded-For: 9.9.9.9' $url/v1/x)"
    expect "trusted: stream path"                  203.0.113.7 "$(curl -s -H 'CF-Connecting-IP: 203.0.113.7' $url/v1/decklists/optimize/stream)"
    expect "trusted: IPv6"                         2001:db8::5 "$(curl -s -H 'CF-Connecting-IP: 2001:db8::5' $url/v1/x)"
    expect "trusted: no CF header, forged XFF"     127.0.0.1   "$(curl -s -H 'X-Forwarded-For: 9.9.9.9' $url/v1/x)"
  else
    expect "untrusted: CF header ignored"          127.0.0.1   "$(curl -s -H 'CF-Connecting-IP: 203.0.113.7' -H 'X-Forwarded-For: 9.9.9.9' $url/v1/x)"
    expect "untrusted: stream path"                127.0.0.1   "$(curl -s -H 'CF-Connecting-IP: 203.0.113.7' $url/v1/decklists/optimize/stream)"
  fi
  kill $cp; wait $cp 2>/dev/null || true; sleep 1
}
run_case trusted
run_case untrusted
exit $fail
