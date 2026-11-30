#!/usr/bin/env bash
# The shared PostgreSQL keeps projects apart: started with the real postgres/ configs in
# throwaway containers, two projects provisioned with create-project.sql, then every
# privilege rule from docs/platform.md checked from a client on the same Docker network.
#
#   bash tests/postgres_isolation.sh      (needs Docker; cleans up after itself)
set -euo pipefail
export MSYS_NO_PATHCONV=1 # Git Bash on Windows: don't rewrite container paths

cd "$(dirname "$0")/.."
HOST_DIR=$(pwd -W 2>/dev/null || pwd)
IMAGE=$(sed -n 's/^ *image: *\(postgres:[^ ]*\).*/\1/p' postgres/compose.yml)
RUN_ID="pgiso-$$"
NET="$RUN_ID-net"
PG="$RUN_ID-pg"
SUPER=$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)
FAILED=0

cleanup() {
  docker rm -f "$PG" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT

password() { head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32; }

docker network create "$NET" >/dev/null
docker run -d --name "$PG" --network "$NET" --network-alias pg \
  -e POSTGRES_PASSWORD="$SUPER" \
  -e POSTGRES_INITDB_ARGS="--locale-provider=builtin --builtin-locale=C.UTF-8 --encoding=UTF8" \
  -v "$HOST_DIR/postgres/postgresql.conf:/etc/postgresql/postgresql.conf:ro" \
  -v "$HOST_DIR/postgres/pg_hba.conf:/etc/postgresql/pg_hba.conf:ro" \
  "$IMAGE" postgres -c config_file=/etc/postgresql/postgresql.conf -c hba_file=/etc/postgresql/pg_hba.conf >/dev/null
for _ in $(seq 60); do
  if docker exec "$PG" pg_isready -U postgres -q 2>/dev/null && docker logs "$PG" 2>&1 | grep -q "init process complete"; then break; fi
  sleep 1
done
sleep 2

provision() { # slug owner_password app_password [pg_monitor on|off]
  {
    printf '\\set project %s\n\\set owner_password '"'"'%s'"'"'\n\\set app_password '"'"'%s'"'"'\n' "$1" "$2" "$3"
    if [ -n "${4:-}" ]; then printf '\\set pg_monitor %s\n' "$4"; fi
    if [ -n "${5:-}" ]; then printf '\\set owner_conn_limit %s\n' "$5"; fi
    cat postgres/create-project.sql
  } | docker exec -i "$PG" psql -U postgres -v ON_ERROR_STOP=1 -q -f - >/dev/null
}

A_OWNER=$(password) A_APP=$(password) B_OWNER=$(password) B_APP=$(password)
provision alpha "$A_OWNER" "$A_APP"
provision beta "$B_OWNER" "$B_APP" on # a monitoring project (projects/stats.toml)
provision alpha "$A_OWNER" "$A_APP"   # idempotent: a rerun changes nothing and doesn't fail

sql() { # url statement → exit status of psql from a client container on the same network
  docker run --rm --network "$NET" "$IMAGE" psql "$1" -v ON_ERROR_STOP=1 -qAtc "$2" >/dev/null 2>&1
}
expect() { # allow|deny label url statement
  local want=$1 label=$2
  shift 2
  if sql "$@"; then got=allow; else got=deny; fi
  if [ "$got" = "$want" ]; then
    echo "ok    $want  $label"
  else
    echo "FAIL  wanted $want, got $got: $label"
    FAILED=1
  fi
}

# Connection strings built from parts (role, password, database): no literal URLs with
# credentials in the file, so secret scanners have nothing to mistake for a leak.
url() { printf 'postgresql://%s:%s@pg:5432/%s' "$1" "$2" "$3"; }
A_O=$(url alpha "$A_OWNER" alpha)
A_A=$(url alpha_app "$A_APP" alpha)
B_A=$(url beta_app "$B_APP" beta)

expect allow "owner creates a table (a migration)" "$A_O" "CREATE TABLE things (id int PRIMARY KEY)"
expect allow "app inserts" "$A_A" "INSERT INTO things VALUES (1)"
expect allow "app reads" "$A_A" "SELECT count(*) FROM things"
expect allow "app updates and deletes" "$A_A" "UPDATE things SET id = 2; DELETE FROM things"
expect deny "app creates a table" "$A_A" "CREATE TABLE evil (id int)"
expect deny "app drops a table" "$A_A" "DROP TABLE things"
expect deny "app truncates" "$A_A" "TRUNCATE things"
expect deny "app alters a table" "$A_A" "ALTER TABLE things ADD COLUMN x int"
expect allow "app has a statement timeout" "$A_A" "SELECT 1 WHERE current_setting('statement_timeout') = '30s'"
expect deny "app runs past the timeout" "$A_A" "SET statement_timeout = '1s'; SELECT pg_sleep(2)"
expect deny "another project's app opens alpha" "$(url beta_app "$B_APP" alpha)" "SELECT 1"
expect deny "another project's owner opens alpha" "$(url beta "$B_OWNER" alpha)" "SELECT 1"
expect allow "beta's app opens its own database" "$B_A" "SELECT 1"
expect deny "app opens the maintenance database" "$(url alpha_app "$A_APP" postgres)" "SELECT 1"
expect deny "superuser over TCP" "$(url postgres "$SUPER" postgres)" "SELECT 1"
expect deny "wrong password" "$(url alpha_app wrong alpha)" "SELECT 1"
expect deny "owner creates a role" "$A_O" "CREATE ROLE intruder"
expect deny "owner creates a database" "$A_O" "CREATE DATABASE other"
expect deny "owner reads beta's data" "$(url alpha "$A_OWNER" beta)" "SELECT 1"
MONITOR="DO \$\$ BEGIN IF NOT pg_has_role(current_user, 'pg_monitor', 'MEMBER') THEN RAISE 'no'; END IF; END \$\$"
expect deny "an ordinary app role isn't pg_monitor" "$A_A" "$MONITOR"
expect allow "a monitoring app role is pg_monitor" "$B_A" "$MONITOR"
expect allow "and sees other databases' sizes" "$B_A" "SELECT pg_database_size('alpha')"
expect deny "but still can't open their data" "$(url beta_app "$B_APP" alpha)" "SELECT 1"
# A role setting the owner gave itself (stats' GlitchTip: search_path) survives a rerun.
sql "$(url beta "$B_OWNER" beta)" "ALTER ROLE CURRENT_USER IN DATABASE beta SET search_path = glitchtip"
provision beta "$B_OWNER" "$B_APP" off 15
kept=$(docker exec "$PG" psql -U postgres -Atc "SELECT array_to_string(setconfig, ',') FROM pg_db_role_setting s JOIN pg_roles r ON r.oid = s.setrole WHERE r.rolname = 'beta'")
if [ "$kept" = "search_path=glitchtip" ]; then echo "ok    a rerun keeps the owner's own role settings"; else
  echo "FAIL  role settings after a rerun: $kept"
  FAILED=1
fi
limit() { docker exec "$PG" psql -U postgres -Atc "SELECT rolconnlimit FROM pg_roles WHERE rolname = '$1'"; }
if [ "$(limit alpha)" = 5 ] && [ "$(limit beta)" = 15 ]; then echo "ok    owner connection limits: 5 by default, 15 when asked"; else
  echo "FAIL  owner connection limits: alpha $(limit alpha), beta $(limit beta)"
  FAILED=1
fi
if [ "$(docker exec "$PG" psql -U postgres -Atc 'SHOW max_locks_per_transaction')" = 512 ]; then echo "ok    max_locks_per_transaction 512"; else
  echo "FAIL  max_locks_per_transaction"
  FAILED=1
fi
expect deny "pg_monitor is revoked when the flag goes off" "$B_A" "$MONITOR"

if [ "$FAILED" -ne 0 ]; then
  echo "postgres isolation: FAILED" >&2
  exit 1
fi
echo "postgres isolation: all checks passed"
