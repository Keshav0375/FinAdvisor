#!/usr/bin/env bash
# Acceptance checks for docker-compose.yml (E0-T11).
# Static checks (AC3, AC4, host ports) need the docker CLI and python3, no daemon. Runtime checks
# (AC1, AC2, AC5, AC6) need a running Docker daemon and network, and run when RUNTIME=1 (default).
# RUNTIME=0 skips them.
# Knobs: COMPOSE_PROJECT_NAME (default fa-compose-check), COMPOSE_WAIT_TIMEOUT_S (default 300),
# CHECK_DB_USER (throwaway database role, default fa_check; the database name comes from .env.example),
# COMPOSE_FILE (docker compose's own variable; CI sets docker-compose.yml so the dev override is
# not merged and api and migrate run the same runtime image, ADR-019).
# Usage: tests/compose/check_compose.sh   (from any directory)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
RUNTIME="${RUNTIME:-1}"
PROJECT="${COMPOSE_PROJECT_NAME:-fa-compose-check}"
WAIT_TIMEOUT_S="${COMPOSE_WAIT_TIMEOUT_S:-300}"
CHECK_DB_USER="${CHECK_DB_USER:-fa_check}"
WORK="$(mktemp -d)"
ENV_FILE="$WORK/check.env"
STRAY_PIDS=()

fail() { echo "FAIL: $*" >&2; exit 1; }

cleanup() {
  if [ "${#STRAY_PIDS[@]}" -gt 0 ]; then
    for pid in "${STRAY_PIDS[@]}"; do kill "$pid" 2>/dev/null || true; done
  fi
  if [ "$RUNTIME" = "1" ]; then
    docker compose -p "$PROJECT" --env-file "$ENV_FILE" down -v >/dev/null 2>&1 || true
    docker compose -p "${PROJECT}-other" --env-file "$ENV_FILE" down -v >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

compose() { docker compose -p "$PROJECT" --env-file "$ENV_FILE" "$@"; }

# Throwaway, non-secret values built from the committed example.
sed -e "s/^DB_USER=.*/DB_USER=${CHECK_DB_USER}/" \
    -e 's/^DB_PASSWORD=.*/DB_PASSWORD=check-unused-db-pass/' \
    -e 's/=REPLACE_ME/=check-unused-value/' \
    -e 's/^POSTGRES_HOST_PORT=.*/POSTGRES_HOST_PORT=13432/' \
    -e 's/^KAFKA_HOST_PORT=.*/KAFKA_HOST_PORT=13092/' \
    -e 's/^API_HOST_PORT=.*/API_HOST_PORT=13000/' \
    -e 's/^VALKEY_HOST_PORT=.*/VALKEY_HOST_PORT=13379/' \
    -e 's/^KONG_LLM_HOST_PORT=.*/KONG_LLM_HOST_PORT=13100/' \
    .env.example > "$ENV_FILE"

# AC3: DB_PASSWORD unset fails with the message, no secret default.
grep -v '^DB_PASSWORD=' "$ENV_FILE" > "$WORK/nopass.env"
if out="$(env -u DB_PASSWORD docker compose --env-file "$WORK/nopass.env" config 2>&1)"; then
  fail "compose config succeeded without DB_PASSWORD"
fi
echo "$out" | grep -q "set DB_PASSWORD" || fail "no 'set DB_PASSWORD' message: $out"
echo "ok: missing DB_PASSWORD fails with a message"

# AC4: pinned images, none of the removed ones.
images="$(compose config | grep -E 'image:')"
echo "$images" | grep -q 'pgvector/pgvector:0.8.5-pg17' || fail "pgvector pin missing"
echo "$images" | grep -q 'apache/kafka:4.4.0' || fail "kafka pin missing"
echo "$images" | grep -qF 'valkey/valkey:8.1.13-alpine@sha256:082126f460d612af52b7266ca1b20e870a2f03487c680fabd1d6c053f6d2d6b1' || fail "valkey pin missing"
if echo "$images" | grep -Eqi 'redis|langfuse|litellm'; then fail "removed image present: $images"; fi
grep -q '^FROM kong:3.9.5@sha256:' kong/Dockerfile || fail "kong pin missing"
echo "ok: images pinned, no redis/langfuse/litellm"

# Host ports bind to 127.0.0.1 only. A port without a host IP has no host_ip key at all.
compose config --format json | python3 -c '
import json, sys
services = json.load(sys.stdin)["services"]
bad = ["%s:%s has no 127.0.0.1 host IP" % (name, p.get("published"))
       for name, s in services.items() for p in s.get("ports", [])
       if p.get("host_ip") != "127.0.0.1"]
if not services.get("valkey", {}).get("ports"):
    bad.append("valkey publishes no port")
if bad:
    sys.exit("; ".join(bad))
' || fail "host ports not bound to 127.0.0.1"
echo "ok: host ports bound to 127.0.0.1"

# Only kong holds the OpenAI key. Fails too when kong does not have it, so it cannot pass unlooked.
openai_only_kong() { python3 -c '
import json, sys
services = json.load(sys.stdin)["services"]
holders = sorted(n for n, s in services.items() if "OPENAI_API_KEY" in (s.get("environment") or {}))
if holders != ["kong"]:
    sys.exit("OPENAI_API_KEY in: %s (want only kong)" % (", ".join(holders) or "no service"))
'; }
compose config --format json | openai_only_kong || fail "OpenAI key not held by kong alone"
printf 'services:\n  api:\n    environment:\n      OPENAI_API_KEY: leak\n' > "$WORK/leak.yml"
leaked="$(compose -f docker-compose.yml -f "$WORK/leak.yml" config --format json)" || fail "leak self-test: compose config failed"
if printf '%s' "$leaked" | openai_only_kong 2>/dev/null; then fail "leak self-test: a key in api passed"; fi
echo "ok: OpenAI key only in kong"

# One EMBED_MODEL for api and kong. Prints the two values only: the config holds the key.
EMBED_MODEL=probe-embed-model docker compose -p "$PROJECT" --env-file "$ENV_FILE" config --format json | python3 -c '
import json, sys
services = json.load(sys.stdin)["services"]
got = {n: services[n]["environment"].get("EMBED_MODEL") for n in ("api", "kong")}
if set(got.values()) != {"probe-embed-model"}:
    sys.exit("EMBED_MODEL: %s" % got)
' || fail "api and kong do not share EMBED_MODEL"
echo "ok: api and kong share EMBED_MODEL"

[ "$RUNTIME" = "1" ] || { echo "skipped runtime checks (RUNTIME=0)"; exit 0; }

# Reads `compose ps -a --format json` (one object per line, or one array) on stdin and checks that
# the named services are running and healthy and that migrate exited with ExitCode 0.
check_states() {
  python3 -c '
import json, sys
text = sys.stdin.read().strip()
rows = json.loads(text) if text.startswith("[") else [json.loads(l) for l in text.splitlines() if l]
by = {r["Service"]: r for r in rows}
errors = []
for svc in ("postgres", "kafka", "valkey", "kong", "api"):
    r = by.get(svc, {})
    if r.get("State") != "running" or r.get("Health") != "healthy":
        errors.append("%s: State=%s Health=%s" % (svc, r.get("State"), r.get("Health")))
m = by.get("migrate", {})
if m.get("State") != "exited" or m.get("ExitCode") != 0:
    errors.append("migrate: State=%s ExitCode=%s" % (m.get("State"), m.get("ExitCode")))
if errors:
    print("; ".join(errors)); sys.exit(1)
'
}

# AC2: stray listeners on the default host ports. The stack must come up on the configured
# *_HOST_PORT values instead and leave the strays untouched.
for port in 5432 6379 8000 9092; do
  python3 -m http.server "$port" --bind 127.0.0.1 --directory "$WORK" >/dev/null 2>&1 &
  STRAY_PIDS+=("$!")
  up=0
  for _ in $(seq 1 50); do
    if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then up=1; break; fi
    sleep 0.1
  done
  [ "$up" = "1" ] || fail "could not open a stray listener on $port (port already in use?)"
done
echo "ok: stray listeners on 5432, 6379, 8000, 9092"

# AC1, AC5: everything healthy, migrate exited 0, schema at head, probes answer.
compose up -d --wait --wait-timeout "$WAIT_TIMEOUT_S" || fail "up --wait failed with stray listeners"
states="$(compose ps -a --format json)"
printf '%s\n' "$states" | check_states || fail "service states wrong: $(printf '%s\n' "$states" | check_states 2>&1 || true)"
echo "ok: postgres, kafka, valkey, kong, api healthy; migrate exited 0 (stack up beside stray listeners)"
echo "ok: check_compose.sh::kong_healthy_with_plugin"
for pid in "${STRAY_PIDS[@]}"; do kill -0 "$pid" 2>/dev/null || fail "stray listener $pid died"; done
echo "ok: stray listeners untouched"

check_db_name="$(sed -n -e 's/^DB_NAME=//p' "$ENV_FILE" | tail -n 1)"
version="$(compose exec -T postgres psql -U "$CHECK_DB_USER" -d "$check_db_name" -tAc "select version_num from alembic_version")"
[ "$version" = "0009" ] || fail "alembic_version is '$version'"
curl -fsS "http://127.0.0.1:13000/healthz" >/dev/null || fail "/healthz"
curl -fsS "http://127.0.0.1:13000/readyz" >/dev/null || fail "/readyz"
echo "ok: alembic 0009, /healthz and /readyz 200"

# A second project on other ports runs side by side.
sed -e 's/^POSTGRES_HOST_PORT=.*/POSTGRES_HOST_PORT=14432/' \
    -e 's/^KAFKA_HOST_PORT=.*/KAFKA_HOST_PORT=14092/' \
    -e 's/^API_HOST_PORT=.*/API_HOST_PORT=14000/' \
    -e 's/^VALKEY_HOST_PORT=.*/VALKEY_HOST_PORT=14379/' \
    -e 's/^KONG_LLM_HOST_PORT=.*/KONG_LLM_HOST_PORT=14100/' \
    "$ENV_FILE" > "$WORK/other.env"
docker compose -p "${PROJECT}-other" --env-file "$WORK/other.env" up -d --wait \
  --wait-timeout "$WAIT_TIMEOUT_S" || fail "second project failed to start"
curl -fsS "http://127.0.0.1:14000/healthz" >/dev/null || fail "second project /healthz"
docker compose -p "${PROJECT}-other" --env-file "$WORK/other.env" down -v >/dev/null
echo "ok: second project ran side by side"

# AC6: down -v leaves nothing.
compose down -v >/dev/null
left="$(compose ps -a -q)"
[ -z "$left" ] || fail "containers left after down -v: $left"
vols="$(docker volume ls -q --filter "label=com.docker.compose.project=$PROJECT")"
[ -z "$vols" ] || fail "volumes left after down -v: $vols"
echo "ok: down -v left no containers or volumes"
