#!/usr/bin/env bash
# Fails unless the Postgres under test runs the major in ci/pg_major (the RDS major, PostgreSQL 17,
# ADR-040; any other major is rejected) and the compose file and the CI workflow use one and the same
# pgvector image built for that major.
#
# Connection: libpq variables (PGHOST, PGPORT, PGUSER, PGPASSWORD, PGDATABASE); each falls back to
# the matching DB_* variable the backend reads.
# Knobs (env, with defaults):
#   PG_MAJOR_FILE        file holding the expected major (ci/pg_major)
#   CHECK_COMPOSE_FILE   compose file whose pgvector image is checked (docker-compose.yml)
#   CHECK_WORKFLOW_FILE  workflow whose service image is checked (.github/workflows/ci-backend.yml)
#   PSQL                 psql command (psql)
# Exit codes: 0 ok, 1 wrong major or image, 2 cannot check (missing file, bad value, psql failed).
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

PG_MAJOR_FILE="${PG_MAJOR_FILE:-ci/pg_major}"
CHECK_COMPOSE_FILE="${CHECK_COMPOSE_FILE:-docker-compose.yml}"
CHECK_WORKFLOW_FILE="${CHECK_WORKFLOW_FILE:-.github/workflows/ci-backend.yml}"
PSQL="${PSQL:-psql}"

usage_error() { echo "check_pg_major: $*" >&2; exit 2; }
fail() { echo "check_pg_major: $*" >&2; exit 1; }

[ -f "$PG_MAJOR_FILE" ] || usage_error "cannot read $PG_MAJOR_FILE (expected pg_major file)"
expected="$(tr -d '[:space:]' < "$PG_MAJOR_FILE")"
[[ "$expected" =~ ^[0-9]+$ ]] || usage_error "$PG_MAJOR_FILE must hold an integer major, got '$expected'"

# The one pgvector image named in a file; two different images in one file is a failure.
image_of() {
  local label="$1" file="$2" images
  [ -f "$file" ] || usage_error "cannot read $label file $file"
  images="$(grep -Eo 'pgvector/pgvector:[A-Za-z0-9._-]+' "$file" | sort -u || true)"
  [ -n "$images" ] || usage_error "no pgvector image in $label file $file"
  [ "$(printf '%s\n' "$images" | wc -l | tr -d ' ')" = "1" ] \
    || fail "$label file $file names more than one pgvector image: $(printf '%s' "$images" | tr '\n' ' ')"
  printf '%s' "$images"
}

compose_image="$(image_of compose "$CHECK_COMPOSE_FILE")"
workflow_image="$(image_of workflow "$CHECK_WORKFLOW_FILE")"

[ "$compose_image" = "$workflow_image" ] \
  || fail "compose image $compose_image and workflow image $workflow_image differ"
[[ "$workflow_image" == *-pg"$expected" ]] \
  || fail "workflow image $workflow_image is not built for PostgreSQL $expected (compose: $compose_image)"
[[ "$compose_image" == *-pg"$expected" ]] \
  || fail "compose image $compose_image is not built for PostgreSQL $expected"

export PGHOST="${PGHOST:-${DB_HOST:-}}"
export PGPORT="${PGPORT:-${DB_PORT:-}}"
export PGUSER="${PGUSER:-${DB_USER:-}}"
export PGPASSWORD="${PGPASSWORD:-${DB_PASSWORD:-}}"
export PGDATABASE="${PGDATABASE:-${DB_NAME:-}}"
for name in PGHOST PGPORT PGUSER PGPASSWORD PGDATABASE; do
  [ -n "${!name}" ] || unset "$name"
done

version_num="$($PSQL -X -A -t -c "SHOW server_version_num" | tr -d '[:space:]')" \
  || usage_error "psql could not read server_version_num"
[[ "$version_num" =~ ^[0-9]+$ ]] || usage_error "server_version_num is not a number: '$version_num'"

major=$((version_num / 10000))
[ "$major" = "$expected" ] \
  || fail "server runs PostgreSQL $major (server_version_num=$version_num), expected $expected from $PG_MAJOR_FILE"

echo "check_pg_major: ok, PostgreSQL $major (server_version_num=$version_num), image $workflow_image"
