#!/usr/bin/env bash
# Checks of the Kong image and its /llm/* routes (E2-T5), against a stub OpenAI with demo keys.
# Usage: tests/kong/check_kong.sh [config|http]   (no argument: both; from any directory)
#   config  builds the image for this machine and for arm64; `kong config parse` on both variants
#   http    starts kong and the stub with compose and runs tests/kong/http_cases.py, then the
#           upstream TLS cases with plain `docker run`, so only the image's own TLS settings apply
# Knobs: COMPOSE_PROJECT_NAME (default fa-kong-check), KONG_LLM_HOST_PORT (default 28100).
set -euo pipefail

MODE="${1:-all}"
case "$#:$MODE" in
  0:all | 1:config | 1:http) ;;
  *) echo "usage: check_kong.sh [config|http]" >&2; exit 2 ;;
esac

cd "$(dirname "$0")/../.."
ROOT="$PWD"

# Demo keys only: a caller's real key never reaches the stub.
export OPENAI_API_KEY=demo-openai-api-key KONG_LLM_API_KEY=demo-kong-llm-key
NEXT_KEY=demo-kong-llm-next-key
unset KONG_LLM_API_KEY_NEXT KONG_OFFLINE_ROUTE_ENABLED OPENAI_UPSTREAM_URL \
  KONG_LLM_RATE_LIMIT_PER_MINUTE ANSWER_MODEL DEGRADE_MODEL AUX_MODEL OFFLINE_MODEL EMBED_MODEL \
  KONG_LOG_LEVEL LANGFUSE_HOST LANGFUSE_PUBLIC_KEY LANGFUSE_SECRET_KEY
export KONG_LLM_HOST_PORT="${KONG_LLM_HOST_PORT:-28100}"

PROJECT="${COMPOSE_PROJECT_NAME:-fa-kong-check}"
IMAGE=fa-kong-check:local
PYTHON_IMAGE=python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
TLS="fa-kong-tls-$$"
WORK="$(mktemp -d)"
STACK=0
OWN_NETWORK=0
TLS_NETWORK=0
TLS_VOLUME=0

fail() { echo "FAIL: $*" >&2; exit 1; }

compose() {
  docker compose -p "$PROJECT" --env-file .env.integration \
    -f docker-compose.yml -f tests/kong/docker-compose.stub.yml "$@"
}

# Removes only what this run created, by name. No `down -v`: the project's data volumes are not ours.
cleanup() {
  if [ "$STACK" = 1 ]; then
    compose rm -s -f -v kong openai-stub >/dev/null 2>&1 || true
    if [ "$OWN_NETWORK" = 1 ]; then docker network rm "${PROJECT}_default" >/dev/null 2>&1 || true; fi
  fi
  docker rm -f -v "$TLS-kong" "$TLS-stub" >/dev/null 2>&1 || true
  if [ "$TLS_NETWORK" = 1 ]; then docker network rm "$TLS-net" >/dev/null 2>&1 || true; fi
  if [ "$TLS_VOLUME" = 1 ]; then docker volume rm "$TLS-vol" >/dev/null 2>&1 || true; fi
  # Only flat log files are ever written to the work folder.
  rm "$WORK"/*.log 2>/dev/null || true
  rmdir "$WORK" || true
}
trap cleanup EXIT

# Fails when the file holds one of the demo keys.
no_keys() {
  if grep -qF -e "$OPENAI_API_KEY" -e "$KONG_LLM_API_KEY" -e "$NEXT_KEY" "$1"; then
    fail "a demo key is in the $2"
  fi
}

check_config() {
  docker build -t "$IMAGE" kong
  docker buildx build --platform linux/arm64 kong/ ||
    fail "arm64 build failed: needs an arm64 host or QEMU emulation"
  local offline rc
  for offline in false true; do
    rc=0
    docker run --rm --entrypoint sh -e OPENAI_API_KEY -e KONG_LLM_API_KEY \
      -e KONG_LLM_API_KEY_NEXT="$NEXT_KEY" -e KONG_OFFLINE_ROUTE_ENABLED="$offline" \
      -e LANGFUSE_HOST=https://langfuse.example -e LANGFUSE_PUBLIC_KEY=demo-lf-public \
      -e LANGFUSE_SECRET_KEY=demo-lf-secret "$IMAGE" \
      -c '/opt/kong/entrypoint.sh render /tmp/k.yml && kong config parse /tmp/k.yml' \
      >"$WORK/parse.log" 2>&1 || rc=$?
    no_keys "$WORK/parse.log" "parse output (offline=$offline)"
    [ "$rc" = 0 ] || { cat "$WORK/parse.log" >&2; fail "kong config parse, offline=$offline"; }
    grep -q 'parse successful' "$WORK/parse.log" || fail "no 'parse successful', offline=$offline"
    echo "ok: kong config parse, offline=$offline"
  done
  echo "ok: check_kong.sh::config_parse"
}

cases() { compose exec -T openai-stub python /tests/http_cases.py "$@"; }

# Saves the Kong log of the current stack and fails on a demo key in it.
kong_log() {
  compose logs kong >"$WORK/$1.log" 2>&1 || fail "cannot read the kong log ($1)"
  grep -q '\[notice\]' "$WORK/$1.log" || fail "the kong log is not captured ($1)"
  no_keys "$WORK/$1.log" "kong log ($1)"
}

check_routes() {
  local name existing
  existing="$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")"
  [ -z "$existing" ] || fail "compose project $PROJECT already has containers; set COMPOSE_PROJECT_NAME"
  docker network inspect "${PROJECT}_default" >/dev/null 2>&1 || OWN_NETWORK=1
  STACK=1

  # Stack A: offline route on, next key set.
  export KONG_OFFLINE_ROUTE_ENABLED=true KONG_LLM_API_KEY_NEXT="$NEXT_KEY"
  compose up -d --build --wait kong openai-stub
  cases case_ready
  compose exec -T kong bash -c 'exec 3<>/dev/tcp/127.0.0.1/8100; printf "GET /status/ready HTTP/1.0\r\n\r\n" >&3; grep -q " 200 " <&3' ||
    fail "/status/ready inside the kong container"
  compose exec -T kong bash -c 'for p in 8001 8444 8002 8445; do if (exec 3<>/dev/tcp/127.0.0.1/$p) 2>/dev/null; then echo "admin port $p listens" >&2; exit 1; fi; done' ||
    fail "admin port check"
  for name in auth next_key retries headers sse size_cap batch gzip probe; do
    cases "case_$name"
  done
  kong_log a
  if grep -q secret123 "$WORK/a.log"; then fail "a query string is in the kong log"; fi
  grep -q 'too large chunked body' "$WORK/a.log" || fail "no 'too large chunked body' in the kong log"
  echo "ok: kong log has no query string and no key"

  # Stack B: offline route off, no next key.
  export KONG_OFFLINE_ROUTE_ENABLED=false
  unset KONG_LLM_API_KEY_NEXT
  compose up -d --wait kong
  cases case_ready
  cases case_offline_off
  cases case_no_next_key
  kong_log b

  # Stack C: a low rate limit.
  export KONG_OFFLINE_ROUTE_ENABLED=true KONG_LLM_RATE_LIMIT_PER_MINUTE=2
  compose up -d --wait kong
  cases case_ready
  cases case_rate_limit
  kong_log c
  unset KONG_LLM_RATE_LIMIT_PER_MINUTE KONG_OFFLINE_ROUTE_ENABLED
}

# tls_case <label> <upstream url> <status> <stub count> [docker run options]; leaves $WORK/<label>.log
tls_case() {
  local label="$1" url="$2" status="$3" count="$4"
  shift 4
  docker run -d --name "$TLS-kong" --network "$TLS-net" --network-alias kong -v "$TLS-vol:/tls:ro" \
    -e OPENAI_API_KEY -e KONG_LLM_API_KEY -e KONG_OFFLINE_ROUTE_ENABLED=true \
    -e OPENAI_UPSTREAM_URL="$url" "$@" "$IMAGE" >/dev/null
  docker exec "$TLS-stub" python /tests/http_cases.py case_ready ||
    { docker logs "$TLS-kong" 2>&1 | tail -n 20 >&2; fail "TLS case $label: kong not ready"; }
  docker exec "$TLS-stub" python /tests/http_cases.py case_tls "$status" "$count" ||
    { docker logs "$TLS-kong" 2>&1 | tail -n 20 >&2; fail "TLS case $label"; }
  docker logs "$TLS-kong" >"$WORK/$label.log" 2>&1
  docker rm -f -v "$TLS-kong" >/dev/null
  no_keys "$WORK/$label.log" "kong log (TLS $label)"
}

check_tls() {
  docker network create "$TLS-net" >/dev/null
  TLS_NETWORK=1
  docker volume create "$TLS-vol" >/dev/null
  TLS_VOLUME=1
  # A test CA and a server certificate for openai-stub, made in the volume; nothing goes to git.
  docker run --rm -v "$TLS-vol:/tls" -w /tls "$PYTHON_IMAGE" sh -euc '
    openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=fa-test-ca -keyout ca.key -out ca.crt
    openssl req -x509 -CA ca.crt -CAkey ca.key -newkey rsa:2048 -nodes -days 2 -subj /CN=openai-stub \
      -addext basicConstraints=critical,CA:FALSE -addext extendedKeyUsage=serverAuth \
      -addext subjectAltName=DNS:openai-stub -keyout stub.key -out stub.crt
    chmod 644 ca.crt stub.crt; rm ca.key' 2>"$WORK/openssl.log" ||
    { cat "$WORK/openssl.log" >&2; fail "openssl"; }
  docker run -d --name "$TLS-stub" --network "$TLS-net" \
    --network-alias openai-stub --network-alias openai-wrong \
    -v "$TLS-vol:/tls:ro" -v "$ROOT/tests/kong:/tests:ro" \
    -e STUB_TLS_CERT=/tls/stub.crt -e STUB_TLS_KEY=/tls/stub.key \
    "$PYTHON_IMAGE" python -u /tests/stub_openai.py >/dev/null

  local trust=KONG_NGINX_PROXY_PROXY_SSL_TRUSTED_CERTIFICATE=/tls/ca.crt
  tls_case untrusted https://openai-stub:8443 502 0
  grep -q 'upstream SSL certificate verify error' "$WORK/untrusted.log" ||
    fail "untrusted upstream: no certificate verify error in the kong log"
  tls_case trusted https://openai-stub:8443 200 5 -e "$trust"
  if grep -q 'upstream SSL' "$WORK/trusted.log"; then fail "trusted upstream: TLS error in the kong log"; fi
  tls_case wrong-name https://openai-wrong:8443 502 0 -e "$trust"
  grep -q 'upstream SSL certificate does not match' "$WORK/wrong-name.log" ||
    fail "wrong upstream name: no name mismatch in the kong log"
  echo "ok: the upstream certificate is verified on all routes"
}

if [ "$MODE" != http ]; then check_config; fi
if [ "$MODE" != config ]; then
  if [ "$MODE" = http ]; then docker build -t "$IMAGE" kong; fi
  check_routes
  check_tls
fi
echo "ok: check_kong.sh $MODE"
