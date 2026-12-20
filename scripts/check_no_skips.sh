#!/usr/bin/env bash
# Fails when the pytest run in the given log was not a clean pass: the last summary line must
# report passed tests and no skipped, failed or errored ones. Used by the integration
# job, where a skipped test means a service was missing and the run proved nothing.
# Usage: scripts/check_no_skips.sh <pytest-log>
# Exit codes: 0 clean pass, 1 skipped/failed/error/no tests, 2 usage error.
set -euo pipefail

[ "$#" -eq 1 ] || { echo "usage: $0 <pytest-log>" >&2; exit 2; }
log="$1"
[ -f "$log" ] || { echo "check_no_skips: cannot read $log" >&2; exit 2; }

# The summary is the last line that ends with "in <seconds>s" (optionally wrapped in =====).
summary="$(grep -E ' in [0-9.]+s( \([0-9:]+\))?( =+)?$' "$log" | tail -n 1 || true)"
[ -n "$summary" ] || { echo "check_no_skips: no pytest summary line in $log" >&2; exit 1; }
echo "pytest summary: $summary"

if ! grep -Eq '(^|[ =])[0-9]+ passed' <<<"$summary"; then
  echo "check_no_skips: no test passed" >&2
  exit 1
fi
for word in skipped failed error errors; do
  if grep -Eq "(^|[ =,])[0-9]+ $word([ ,]|$)" <<<"$summary"; then
    echo "check_no_skips: summary reports $word: $summary" >&2
    exit 1
  fi
done
