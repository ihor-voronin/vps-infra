#!/usr/bin/env bash
# The edge's status pages work as docs/platform.md says: the real edge/Caddyfile and the
# brand's pages in a throwaway Caddy, a site with no app behind it and one whose app fails.
#
#   bash tests/edge_status.sh      (needs Docker and curl; cleans up after itself)
set -euo pipefail
export MSYS_NO_PATHCONV=1 # Git Bash on Windows: don't rewrite container paths

cd "$(dirname "$0")/.."
IMAGE=$(sed -n 's/^ *image: *\(caddy:[^ ]*\).*/\1/p' edge/compose.yml)
RUN_ID="edgestatus-$$"
WORK="tests/_tmp/$RUN_ID"
FAILED=0

cleanup() {
  docker rm -f "$RUN_ID" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

mkdir -p "$WORK/status"
cp -r edge/status-pages/voronin "$WORK/status/x"
HOST_DIR=$(pwd -W 2>/dev/null || pwd)
WORK_DIR=$(cd "$WORK" && (pwd -W 2>/dev/null || pwd) )

docker run -d --name "$RUN_ID" -p "127.0.0.1::80" -p "127.0.0.1::8083" -e SERVER_IP=127.0.0.1 -e DEFAULT_SITE=down.test \
  -v "$HOST_DIR/edge/Caddyfile:/etc/caddy/Caddyfile:ro" \
  -v "$HOST_DIR/tests/fixtures/status-sites:/etc/caddy/sites:ro" \
  -v "$WORK_DIR/status:/srv/status:ro" \
  "$IMAGE" >/dev/null
# A free port picked by Docker (a fixed one may be taken or reserved, e.g. by Hyper-V).
PORT=$(docker port "$RUN_ID" 80/tcp | head -n 1 | sed 's/.*://')
for _ in $(seq 30); do
  # Ready once the app behind up.test answers through Caddy (its own 500).
  if [ "$(curl -s -o /dev/null -w '%{http_code}' -H "Host: up.test" "http://127.0.0.1:$PORT/")" = 500 ]; then break; fi
  sleep 1
done

request() { # method host [path] → sets CODE, HEADERS, BODY
  local method=(-X "$1")
  [ "$1" = HEAD ] && method=(-I)
  # Relative paths: curl on Windows gets no /tmp path conversion with MSYS_NO_PATHCONV.
  CODE=$(curl -s "${method[@]}" -H "Host: $2" -D "$WORK/headers" -o "$WORK/body" -w '%{http_code}' "http://127.0.0.1:$PORT${3:-/}")
  HEADERS=$(tr -d '\r' <"$WORK/headers")
  BODY=$(cat "$WORK/body")
}
title() { sed -n 's/.*<title>\([^<]*\)<\/title>.*/\1/p' "$1" | head -n 1; }
check() { # label condition…
  local label=$1
  shift
  if "$@"; then echo "ok    $label"; else
    echo "FAIL  $label"
    FAILED=1
  fi
}
# A substring test without a pipe: `printf | grep -q` under pipefail fails at random when
# grep exits before printf has written a 40 KB page (SIGPIPE).
has() { [[ "$1" == *"$2"* ]]; }
lacks() { ! has "$@"; }

request GET down.test
check "no app: 502" test "$CODE" = 502
check "no app: the brand's 502 page" has "$BODY" "$(title "$WORK/status/x/502.html")"
check "no app: not cached" has "$HEADERS" "Cache-Control: no-store"
check "no app: not indexed" has "$HEADERS" "X-Robots-Tag: noindex"
check "no app: Retry-After 30" has "$HEADERS" "Retry-After: 30"

touch "$WORK/status/x/.deploying"
request GET down.test
check "deploying: 503" test "$CODE" = 503
check "deploying: the «updating» page" has "$BODY" "$(title "$WORK/status/x/deploy.html")"
check "deploying: Retry-After 30" has "$HEADERS" "Retry-After: 30"
check "deploying: not cached" has "$HEADERS" "Cache-Control: no-store"
request HEAD down.test
check "deploying: the page's HEAD poll sees 503" test "$CODE" = 503

request GET up.test
check "the app's own 500 passes through" test "$CODE" = 500
check "with the app's own body" has "$BODY" "the app's own error"
check "and not the edge's headers" lacks "$HEADERS" "X-Robots-Tag"

rm -f "$WORK/status/x/.deploying"
request GET down.test
check "after the deploy: 502 again" test "$CODE" = 502

for host in down.test up.test handled.test; do
  request GET "$host" /.well-known/security.txt
  check "$host: security.txt 200" test "$CODE" = 200
  check "$host: security.txt is text/plain" has "$HEADERS" "Content-Type: text/plain; charset=utf-8"
  check "$host: security.txt has the contact" has "$BODY" "Contact: mailto:security@voronin.app"
  check "$host: security.txt lines start at column 0" has "$BODY" $'\nExpires: '
done
request GET handled.test
check "handled.test: the rest still goes to the app" test "$CODE" = 500

# A proxy error is logged with the request, but without its query string or Referer.
curl -s -o "$WORK/body" -H "Host: bare.test" -H "Referer: https://bare.test/catalog?q=refsecret" \
  -H "Cookie: sid=cookiesecret" "http://127.0.0.1:$(docker port "$RUN_ID" 8083/tcp | head -n 1 | sed 's/.*://')/catalog?q=urisecret"
sleep 1
LOGS=$(docker logs "$RUN_ID" 2>&1)
check "the proxy error is logged" has "$LOGS" '"uri":"/catalog?'
check "logs: no query string" lacks "$LOGS" "urisecret"
check "logs: no Referer" lacks "$LOGS" "refsecret"
check "logs: no cookie value" lacks "$LOGS" "cookiesecret"

if [ "$FAILED" -ne 0 ]; then
  docker logs "$RUN_ID" 2>&1 | tail -20 >&2
  echo "edge status pages: FAILED" >&2
  exit 1
fi
echo "edge status pages: all checks passed"
