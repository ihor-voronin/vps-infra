#!/usr/bin/env bash
# The shared Valkey keeps projects apart and keeps their queues: started with the real
# valkey/valkey.conf and a users.acl from deploy_platform.valkey_acl() in a throwaway
# container, then every rule from docs/platform.md checked, a restart included.
#
#   bash tests/valkey_isolation.sh      (needs Docker and Python 3.11+; cleans up after itself)
set -euo pipefail
export MSYS_NO_PATHCONV=1 # Git Bash on Windows: don't rewrite container paths

cd "$(dirname "$0")/.."
PY=$(command -v python3 || command -v py || command -v python)
IMAGE=$(sed -n 's/^ *image: *\(valkey\/valkey:[^ ]*\).*/\1/p' valkey/compose.yml)
RUN_ID="kviso-$$"
KV="$RUN_ID-kv"
WORK="tests/_tmp/$RUN_ID"
FAILED=0

cleanup() {
  docker rm -f "$KV" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

password() { head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32; }
ADMIN=$(password) ALPHA=$(password) BETA=$(password)

mkdir -p "$WORK"
"$PY" -c '
import sys
sys.path.insert(0, "scripts")
import deploy_platform
admin, alpha, beta, out = sys.argv[1:]
with open(out, "w", encoding="utf-8", newline="\n") as file:
    file.write(deploy_platform.valkey_acl(admin, [("alpha", 1, alpha), ("beta", 2, beta)]))
' "$ADMIN" "$ALPHA" "$BETA" "$WORK/users.acl"
WORK_DIR=$(cd "$WORK" && (pwd -W 2>/dev/null || pwd) )
HOST_DIR=$(pwd -W 2>/dev/null || pwd)

docker run -d --name "$KV" \
  -v "$HOST_DIR/valkey/valkey.conf:/etc/valkey/valkey.conf:ro" \
  -v "$WORK_DIR/users.acl:/etc/valkey/users.acl:ro" \
  "$IMAGE" valkey-server /etc/valkey/valkey.conf >/dev/null
wait_up() {
  for _ in $(seq 30); do
    if docker exec "$KV" valkey-cli ping 2>&1 | grep -qE 'PONG|NOAUTH'; then return 0; fi
    sleep 1
  done
  echo "valkey did not start:" >&2
  docker logs "$KV" >&2
  exit 1
}
wait_up

cli() { # user password db command… → the reply (errors included); the password goes over stdin
  local user=$1 secret=$2 db=$3
  shift 3
  printf '%s\n' "$secret" | docker exec -i "$KV" valkey-cli --user "$user" --askpass -n "$db" "$@" 2>&1 || true
}
denied() { grep -qE 'NOPERM|NOAUTH|WRONGPASS|AUTH failed|failed:|^ERR|^\(error\)'; }
expect() { # allow|deny label user password db command…
  local want=$1 label=$2 reply
  shift 2
  reply=$(cli "$@")
  if printf '%s' "$reply" | denied; then got=deny; else got=allow; fi
  if [ "$got" = "$want" ]; then
    echo "ok    $want  $label"
  else
    echo "FAIL  wanted $want, got $got: $label ($reply)"
    FAILED=1
  fi
}
equals() { # label expected actual
  if [ "$2" = "$3" ]; then echo "ok    $1"; else
    echo "FAIL  $1: wanted '$2', got '$3'"
    FAILED=1
  fi
}

A=(alpha "$ALPHA" 1)
expect allow "a project writes in its own database" "${A[@]}" SET alpha-key v
expect allow "and reads it back" "${A[@]}" GET alpha-key
expect allow "queue: push" "${A[@]}" LPUSH jobs j1
expect allow "queue: blocking pop" "${A[@]}" BRPOP jobs 1
expect allow "a Lua script on its keys" "${A[@]}" EVAL "return redis.call('INCR', KEYS[1])" 1 counter
expect allow "cache: a key with a TTL" "${A[@]}" SET cached v EX 60
expect allow "publish on its own channels" "${A[@]}" PUBLISH alpha:events hi
expect deny "publish on another project's channels" "${A[@]}" PUBLISH beta:events hi
expect deny "open another project's database" alpha "$ALPHA" 2 PING
expect deny "use database 0" alpha "$ALPHA" 0 GET anything
expect deny "move a key into another database" "${A[@]}" MOVE alpha-key 2
expect deny "copy a key into another database" "${A[@]}" COPY alpha-key x DB 2
expect deny "swap databases" "${A[@]}" SWAPDB 1 2
expect deny "flush every database" "${A[@]}" FLUSHALL
expect deny "list every key (KEYS)" "${A[@]}" KEYS '*'
expect deny "read the server config" "${A[@]}" CONFIG GET maxmemory
expect deny "read the users" "${A[@]}" ACL LIST
expect deny "DEBUG" "${A[@]}" DEBUG SLEEP 0
expect deny "shut the server down" "${A[@]}" SHUTDOWN NOSAVE
expect allow "the other project in its own database" beta "$BETA" 2 SET beta-key v
expect deny "the other project opens alpha's database" beta "$BETA" 1 GET alpha-key
expect deny "a wrong password" alpha wrong-password 1 PING
expect deny "the default user (no password)" default "" 0 PING
equals "AOF is on" "appendonly yes" "$(cli admin "$ADMIN" 0 CONFIG GET appendonly | tr '\n' ' ' | sed 's/ $//')"
equals "only keys with a TTL are evicted" "maxmemory-policy volatile-lru" \
  "$(cli admin "$ADMIN" 0 CONFIG GET maxmemory-policy | tr '\n' ' ' | sed 's/ $//')"

# A queued job survives a restart (the AOF is written every second).
cli "${A[@]}" LPUSH durable j1 >/dev/null
sleep 2
docker restart "$KV" >/dev/null
wait_up
sleep 1
equals "a queued job survives a restart" "1" "$(cli "${A[@]}" LLEN durable)"

# What the platform deploy does after writing users.acl: AUTH + ACL LOAD over stdin.
equals "ACL LOAD as admin over stdin" "OK OK" \
  "$(printf 'AUTH admin %s\nACL LOAD\n' "$ADMIN" | docker exec -i "$KV" valkey-cli | tr '\n' ' ' | sed 's/ $//')"

if [ "$FAILED" -ne 0 ]; then
  echo "valkey isolation: FAILED" >&2
  exit 1
fi
echo "valkey isolation: all checks passed"
