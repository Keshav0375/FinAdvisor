#!/bin/sh
# Renders kong.yml.tmpl (beside this script), then starts Kong.
# `entrypoint.sh render <file>` only writes the config.
set -eu
export LC_ALL=C

fail() {
  echo "entrypoint.sh: $1" >&2
  exit 1
}

blank() {
  case "$1" in *[![:space:]]*) return 1 ;; *) return 0 ;; esac
}

unfilled() {
  blank "$1" || [ "$1" = REPLACE_ME ]
}

# The messages name the variable and never the value.
check_chars() {
  case "$2" in *[!A-Za-z0-9._-]*) fail "$1 has a character outside [A-Za-z0-9._-]" ;; esac
}

require_key() {
  if unfilled "$2"; then fail "$1 is blank or REPLACE_ME"; fi
  check_chars "$1" "$2"
}

case "$#:${1:-}" in
  0:) mode=start out=/tmp/kong.yml ;;
  2:render) mode=render out=$2 ;;
  *) echo "usage: entrypoint.sh [render <file>]" >&2 && exit 2 ;;
esac

require_key OPENAI_API_KEY "${OPENAI_API_KEY:-}"
require_key KONG_LLM_API_KEY "${KONG_LLM_API_KEY:-}"
next=${KONG_LLM_API_KEY_NEXT:-}
if blank "$next"; then next=; else require_key KONG_LLM_API_KEY_NEXT "$next"; fi
[ "$next" != "$KONG_LLM_API_KEY" ] || next=

rate=${KONG_LLM_RATE_LIMIT_PER_MINUTE:-600}
case "$rate" in *[!0-9]* | 0*) fail "KONG_LLM_RATE_LIMIT_PER_MINUTE is not a positive whole number" ;; esac
check_model() {
  check_chars "$1" "$2"
  case "$2" in *__*) fail "$1 holds __, which marks a template placeholder" ;; esac
}
answer=${ANSWER_MODEL:-gpt-6.1-terra}
degrade=${DEGRADE_MODEL:-gpt-6-luna}
aux=${AUX_MODEL:-gpt-6-luna}
offline=${OFFLINE_MODEL:-gpt-6.2-sol}
embed=${EMBED_MODEL:-text-embedding-3-small}
check_model ANSWER_MODEL "$answer"
check_model DEGRADE_MODEL "$degrade"
check_model AUX_MODEL "$aux"
check_model OFFLINE_MODEL "$offline"
check_model EMBED_MODEL "$embed"

# Test stub only: scheme, host and optional port; anything else could rewrite the config.
upstream=${OPENAI_UPSTREAM_URL:-}
if [ -n "$upstream" ]; then
  host=${upstream#http://}
  host=${host#https://}
  case "$upstream" in http://* | https://*) ;; *) host= ;; esac
  case "$host" in '' | *[!A-Za-z0-9._:-]*) fail "OPENAI_UPSTREAM_URL is not http(s)://host[:port]" ;; esac
  case "$upstream" in *__*) fail "OPENAI_UPSTREAM_URL holds __, which marks a template placeholder" ;; esac
fi

# Langfuse export: a bad value turns it off and never stops Kong. The value is never printed, and
# only scheme://host[:port] reaches the config. http is for the test stub, as OPENAI_UPSTREAM_URL is.
langfuse=${LANGFUSE_HOST:-}
langfuse=${langfuse%/}
case "$langfuse" in
  https://*) lf_host=${langfuse#https://} ;;
  http://*) lf_host=; [ -z "$upstream" ] || lf_host=${langfuse#http://} ;;
  *) lf_host= ;;
esac
lf_port=0
case "$lf_host" in *:*) lf_port=${lf_host#*:}; lf_host=${lf_host%%:*} ;; esac
case "$lf_port" in '' | *[!0-9]*) lf_host= ;; esac
case "$lf_host" in *[!A-Za-z0-9._-]* | *__*) lf_host= ;; esac
lf=
if [ -z "$lf_host" ]; then
  echo "entrypoint.sh: LANGFUSE_HOST is missing, a placeholder or not an https URL of a host and port only; Langfuse export is off" >&2
elif unfilled "${LANGFUSE_PUBLIC_KEY:-}" || unfilled "${LANGFUSE_SECRET_KEY:-}"; then
  echo "entrypoint.sh: LANGFUSE_PUBLIC_KEY or LANGFUSE_SECRET_KEY is blank or a placeholder; Langfuse export is off" >&2
else
  lf="\"langfuse_host\": \"$langfuse\", \"public_key\": \"{vault://env/langfuse-public-key}\", \"secret_key\": \"{vault://env/langfuse-secret-key}\", "
fi

# request-transformer writes the header it adds, key included, to the debug log.
case "${KONG_LOG_LEVEL:-notice}" in
  info | notice | warn | error | crit | alert | emerg) ;;
  *) fail "KONG_LOG_LEVEL is not info, notice, warn, error, crit, alert or emerg; debug would log the OpenAI key" ;;
esac

# The other ways to the debug log: the level from a file, and any error_log line. The image's own
# KONG_NGINX_LOCATION_ERROR_LOG is the one exception. awk, because a value may hold newlines.
refused=$(awk 'BEGIN {
  for (name in ENVIRON) {
    if (toupper(name) !~ /^KONG_(LOG_LEVEL_FILE|.*ERROR_LOG(_FILE)?)$/) continue
    if (name == "KONG_NGINX_LOCATION_ERROR_LOG" && ENVIRON[name] == "logs/error.log crit") continue
    print name
    exit
  }
}')
[ -z "$refused" ] || fail "$refused is refused; a debug log would hold the OpenAI key"

set -- -e '/^#/d' \
  -e "s|__CHAT_BASE__|${upstream:-https://api.openai.com}|g" \
  -e "s|__ANSWER_MODEL__|$answer|g" \
  -e "s|__DEGRADE_MODEL__|$degrade|g" \
  -e "s|__AUX_MODEL__|$aux|g" \
  -e "s|__OFFLINE_MODEL__|$offline|g" \
  -e "s|__EMBED_MODEL__|$embed|g" \
  -e "s|__LANGFUSE__|$lf|g" \
  -e "s|__RATE__|$rate|g"
if [ -n "$upstream" ]; then
  set -- "$@" -e "s|__EMBED_UPSTREAM_URL__|\"upstream_url\": \"$upstream/v1/embeddings\",|"
else
  set -- "$@" -e '/__EMBED_UPSTREAM_URL__/d'
fi
[ -n "$next" ] || set -- "$@" -e '/__KONG_LLM_API_KEY_NEXT__/d'
# Keys last, so that no key text is read again as a placeholder.
set -- "$@" \
  -e "s|__OPENAI_API_KEY__|$OPENAI_API_KEY|g" \
  -e "s|__KONG_LLM_API_KEY__|$KONG_LLM_API_KEY|g" \
  -e "s|__KONG_LLM_API_KEY_NEXT__|$next|g"
# The offline range goes first: it needs the marker lines that '/^#/d' removes.
[ "${KONG_OFFLINE_ROUTE_ENABLED:-false}" = true ] || set -- -e '/^# offline-begin/,/^# offline-end/d' "$@"

(umask 077 && sed "$@" "$(dirname "$0")/kong.yml.tmpl" >"$out")
[ "$mode" = start ] || exit 0

export FA_OPENAI_AUTH="Bearer $OPENAI_API_KEY"
export KONG_DECLARATIVE_CONFIG="$out"
exec /docker-entrypoint.sh kong docker-start
