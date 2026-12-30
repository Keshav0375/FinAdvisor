#!/usr/bin/env bash
# Spike Kong for S-L1 and S-E1 (E2-T2), config in kong-live.yml.
#   up.sh stub   Kong in front of stub_openai.py; no key needed
#   up.sh live   Kong in front of api.openai.com with OPENAI_API_KEY (paid calls)
#   up.sh down   removes the containers and the network
# Kong listens on 127.0.0.1:8100 only and asks for no apikey. Local use only: with `live`, the key
# can be read with `docker inspect` and in /tmp/kong.yml inside the Kong container.
# Needs docker. Knob: S_K1_KONG_IMAGE (default kong:3.9.5).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
IMAGE="${S_K1_KONG_IMAGE:-kong:3.9.5}"
PY_IMAGE="python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14"
NET="fa-s-k1-live-net"
STUB="fa-s-k1-live-stub"
KONG="fa-s-k1-live-kong"
LABEL="fa.spike=s-k1-live"
# The exit status comes from this flag, never from $?: bash 3.2 reports 0 to the trap when the
# script dies on an unbound variable.
COMPLETED=0

remove_all() {
  docker rm -f "$KONG" >/dev/null 2>&1 || true
  docker rm -f "$STUB" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}

cleanup() {
  [ "$COMPLETED" = 1 ] && exit 0
  remove_all
  exit 1
}

# wait_ready <container> <command run inside it>
wait_ready() {
  local name="$1"
  shift
  for _ in $(seq 1 120); do
    [ "$(docker inspect -f '{{.State.Running}}' "$name")" = true ] || break
    docker exec "$name" "$@" >/dev/null 2>&1 && return 0
    sleep 0.5
  done
  echo "up.sh: $name did not get ready" >&2
  docker logs "$name" 2>&1 | sed -E 's/Bearer +[^" ]+/Bearer ***/g' >&2 || true
  exit 1
}

case "${1:-}" in
  stub)
    export S_K1_AUTH_HEADER="Bearer demo-stub"
    export S_K1_UPSTREAM="http://openai-stub:8080"
    set -- stub
    ;;
  live)
    KEY="${OPENAI_API_KEY:-}"
    if [ -z "${KEY//[[:space:]]/}" ]; then
      echo "up.sh: OPENAI_API_KEY is blank; nothing was started" >&2
      exit 2
    fi
    export S_K1_AUTH_HEADER="Bearer $KEY"
    export S_K1_UPSTREAM="https://api.openai.com"
    # Kong does not verify upstream certificates by default.
    set -- live -e KONG_NGINX_PROXY_PROXY_SSL_VERIFY=on \
      -e KONG_NGINX_PROXY_PROXY_SSL_TRUSTED_CERTIFICATE=/etc/ssl/certs/ca-certificates.crt \
      -e KONG_NGINX_PROXY_PROXY_SSL_VERIFY_DEPTH=5
    ;;
  down)
    docker info >/dev/null
    remove_all
    exit 0
    ;;
  *)
    echo "usage: up.sh stub|live|down" >&2
    exit 2
    ;;
esac
MODE="$1"
shift # what is left are the extra `docker run` arguments of Kong

remove_all
# The readiness check below runs inside the container: another listener here would get the calls.
if (exec 3<>/dev/tcp/127.0.0.1/8100) 2>/dev/null; then
  echo "up.sh: another process listens on 127.0.0.1:8100; stop it first; nothing was started" >&2
  exit 1
fi
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

docker network create --label "$LABEL" "$NET" >/dev/null
if [ "$MODE" = stub ]; then
  docker run -d --name "$STUB" --label "$LABEL" --network "$NET" --network-alias openai-stub \
    -v "$HERE/stub_openai.py:/stub_openai.py:ro" "$PY_IMAGE" python -u /stub_openai.py >/dev/null
  wait_ready "$STUB" python -c \
    'import urllib.request as u; u.urlopen("http://127.0.0.1:8080/__requests", timeout=2)'
fi

# request-transformer cannot read the vault, so the container writes the key into its own copy of
# the config at start (D4).
# shellcheck disable=SC2016  # the variables expand in the container
CONTAINER_CMD='umask 077; sed -e "s|__S_K1_AUTH_HEADER__|$S_K1_AUTH_HEADER|" \
  -e "s|__S_K1_UPSTREAM__|$S_K1_UPSTREAM|" /opt/kong.yml >/tmp/kong.yml &&
  KONG_DECLARATIVE_CONFIG=/tmp/kong.yml exec /docker-entrypoint.sh kong docker-start'
docker run -d --name "$KONG" --label "$LABEL" --network "$NET" -p 127.0.0.1:8100:8000 \
  -v "$HERE/kong-live.yml:/opt/kong.yml:ro" \
  -e KONG_DATABASE=off -e KONG_STATUS_LISTEN=127.0.0.1:8100 -e KONG_PROXY_ERROR_LOG=/dev/stderr \
  -e KONG_NGINX_HTTP_CLIENT_BODY_BUFFER_SIZE=1m \
  -e S_K1_AUTH_HEADER -e S_K1_UPSTREAM "$@" "$IMAGE" sh -c "$CONTAINER_CMD" >/dev/null
# shellcheck disable=SC2016  # runs in the container
wait_ready "$KONG" bash -c 'exec 3<>/dev/tcp/127.0.0.1/8100
  printf "GET /status/ready HTTP/1.0\r\n\r\n" >&3
  grep -q " 200 " <&3'

echo "up.sh: Kong is ready on http://127.0.0.1:8100/llm ($MODE)"
COMPLETED=1
