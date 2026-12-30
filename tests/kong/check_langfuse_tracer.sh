#!/usr/bin/env bash
# Checks of the langfuse-tracer Kong plugin (E2-T15), against a stub OpenAI and a stub Langfuse with
# demo keys. Usage: tests/kong/check_langfuse_tracer.sh (from any directory). The cases run by
# tests/kong/langfuse_cases.py inside the OpenAI stub container.
# Knobs: COMPOSE_PROJECT_NAME (default fa-langfuse-check), KONG_LLM_HOST_PORT (default 28110).
set -euo pipefail

cd "$(dirname "$0")/../.."

# Demo keys only: a caller's real key never reaches a stub.
unset KONG_LLM_API_KEY_NEXT KONG_OFFLINE_ROUTE_ENABLED OPENAI_UPSTREAM_URL \
  KONG_LLM_RATE_LIMIT_PER_MINUTE ANSWER_MODEL DEGRADE_MODEL AUX_MODEL OFFLINE_MODEL EMBED_MODEL \
  KONG_LOG_LEVEL LANGFUSE_ENABLED LANGFUSE_HOST LANGFUSE_PUBLIC_KEY LANGFUSE_SECRET_KEY \
  STUB_UPSTREAM_URL
export OPENAI_API_KEY=demo-openai-api-key KONG_LLM_API_KEY=demo-kong-llm-key
export KONG_LLM_HOST_PORT="${KONG_LLM_HOST_PORT:-28110}"
LF_PUBLIC=demo-langfuse-public
LF_SECRET=demo-langfuse-secret
LF_BASIC="$(printf '%s:%s' "$LF_PUBLIC" "$LF_SECRET" | base64)"
LF_STUB=http://langfuse-stub:8090
# Text of the calls, in halves: system, user, reply, embeddings input, upstream error.
MARKERS=(zqSysA41 zqSysB41 zqUsrA52 zqUsrB52 zqRplA63 zqRplB63 zqEmbA74 zqEmbB74 zqErrA85 zqErrB85)

PROJECT="${COMPOSE_PROJECT_NAME:-fa-langfuse-check}"
WORK="$(mktemp -d)"
STACK=0
OWN_NETWORK=0

fail() { echo "FAIL: $*" >&2; exit 1; }

compose() {
  docker compose -p "$PROJECT" --env-file .env.integration \
    -f docker-compose.yml -f tests/kong/docker-compose.stub.yml \
    -f tests/kong/docker-compose.langfuse.yml "$@"
}

# Removes only what this run created, by name. No `down -v`: the project's data volumes are not ours.
cleanup() {
  if [ "$STACK" = 1 ]; then
    compose rm -s -f -v kong openai-stub langfuse-stub >/dev/null 2>&1 || true
    if [ "$OWN_NETWORK" = 1 ]; then docker network rm "${PROJECT}_default" >/dev/null 2>&1 || true; fi
  fi
  # Only flat log files are ever written to the work folder.
  rm "${WORK:?}"/*.log 2>/dev/null || true
  rmdir "${WORK:?}" || true
}
trap cleanup EXIT

# Fails when the file holds one of the demo keys.
no_keys() {
  if grep -qF -e "$OPENAI_API_KEY" -e "$KONG_LLM_API_KEY" -e "$LF_SECRET" -e "$LF_BASIC" "$1"; then
    fail "a demo key is in the $2"
  fi
}

# Saves the Kong log of the current container and fails on a demo key in it.
kong_log() {
  compose logs --no-color kong >"$WORK/$1.log" 2>&1 || fail "cannot read the kong log ($1)"
  grep -q '\[notice\]' "$WORK/$1.log" || fail "the kong log is not captured ($1)"
  no_keys "$WORK/$1.log" "kong log ($1)"
}

cases() { compose exec -T openai-stub python /tests/langfuse_cases.py "$@"; }

# run <case name> [args]
run() {
  local name="$1"
  shift
  cases "case_$name" "$@" || fail "check_langfuse_tracer.sh::$name"
}

ok() { echo "ok: check_langfuse_tracer.sh::$1"; }

# A new Kong with the LANGFUSE_* and offline values of the shell; its old log is gone after this.
restart_kong() {
  compose up -d --wait --force-recreate kong || fail "check_langfuse_tracer.sh::$1: kong not healthy"
  cases case_ready || fail "check_langfuse_tracer.sh::$1: kong not ready"
}

# bad_host <label> <host> <status of a call> <text that the log must not hold>...
bad_host() {
  local label="$1" status="$3" value lines
  export LANGFUSE_HOST="$2"
  shift 3
  restart_kong bad_host
  run bad_host "$status"
  kong_log "$label"
  lines="$(grep -c LANGFUSE_HOST "$WORK/$label.log" || true)"
  [ "$lines" = 1 ] ||
    fail "check_langfuse_tracer.sh::bad_host: $label: $lines log lines name LANGFUSE_HOST, not 1"
  for value in "$@"; do
    if grep -qF -e "$value" "$WORK/$label.log"; then
      fail "check_langfuse_tracer.sh::bad_host: $label: the value is in the kong log"
    fi
  done
}

existing="$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")"
[ -z "$existing" ] || fail "compose project $PROJECT already has containers; set COMPOSE_PROJECT_NAME"
docker network inspect "${PROJECT}_default" >/dev/null 2>&1 || OWN_NETWORK=1
STACK=1

# Stack A: export on, offline route on.
export KONG_OFFLINE_ROUTE_ENABLED=true LANGFUSE_HOST="$LF_STUB"
export LANGFUSE_PUBLIC_KEY="$LF_PUBLIC" LANGFUSE_SECRET_KEY="$LF_SECRET"
compose up -d --build --wait kong openai-stub langfuse-stub
cases case_ready
run generation_fields
ok generation_fields
run cost_unknown
ok cost_unknown
run headers_stripped set
run sample_flag
ok sample_flag
run no_text_exported "${MARKERS[@]}"
kong_log text
grep -q '\[info\]' "$WORK/text.log" || fail "check_langfuse_tracer.sh::no_text_exported: no [info] line"
for marker in "${MARKERS[@]}"; do
  if grep -qF -e "$marker" "$WORK/text.log"; then
    fail "check_langfuse_tracer.sh::no_text_exported: $marker is in the kong log"
  fi
done
ok no_text_exported
# Last on this Kong: batches it could not send are still retried.
run langfuse_failure stub
kong_log a
grep -qF 'langfuse_drop reason=status_401' "$WORK/a.log" ||
  fail "check_langfuse_tracer.sh::langfuse_failure: no langfuse_drop reason=status_401 line"

# Stack B: nothing listens on the Langfuse port.
export LANGFUSE_HOST=http://langfuse-stub:9
restart_kong langfuse_failure
run langfuse_failure closed
# Without this line no export was tried and the timed calls showed nothing. The first POST leaves
# about 1 s after the first call.
polls=0
until kong_log b && grep -qF 'export failed: no response' "$WORK/b.log"; do
  [ "$((polls += 1))" -le 15 ] ||
    fail "check_langfuse_tracer.sh::langfuse_failure: no export was tried against the closed port"
  sleep 1
done
ok langfuse_failure

# Stack C: no keys.
export LANGFUSE_HOST="$LF_STUB" LANGFUSE_PUBLIC_KEY='' LANGFUSE_SECRET_KEY=''
restart_kong headers_stripped
run headers_stripped unset
kong_log c
ok headers_stripped

# Stacks E1 to E4: a host that must turn the export off.
export LANGFUSE_PUBLIC_KEY="$LF_PUBLIC" LANGFUSE_SECRET_KEY="$LF_SECRET"
unset KONG_OFFLINE_ROUTE_ENABLED
bad_host unset "" 200
bad_host placeholder REPLACE_ME 200 REPLACE_ME
bad_host userinfo https://u:zqsecretpw@langfuse-stub:8090 200 zqsecretpw langfuse-stub:8090
# http is for the test stub only, so without OPENAI_UPSTREAM_URL it is refused. 502: compose sends
# api.openai.com to 127.0.0.1.
export STUB_UPSTREAM_URL=
bad_host http_without_upstream "$LF_STUB" 502 http://langfuse-stub
ok bad_host
