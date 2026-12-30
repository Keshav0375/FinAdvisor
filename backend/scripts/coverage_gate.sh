#!/usr/bin/env bash
# Usage: coverage_gate.sh [base-ref]. Total limit: pyproject.toml. Changed lines: 90 (ASSUMPTION).
set -euo pipefail
cd "$(dirname "$0")/.."
coverage combine .coverage.unit .coverage.integration
coverage report
coverage xml
[ -n "${1:-}" ] || exit 0
files=$(git diff --name-only --relative --diff-filter=d "$1...HEAD" -- 'src/*.py')
# diff-cover passes a file it cannot find in the report, so check that first.
grep -qF '<source>src</source>' coverage.xml || { echo "coverage_gate: coverage.xml <source> is not src" >&2; exit 1; }
for f in $files; do
  grep -qF "filename=\"${f#src/}\"" coverage.xml || { echo "coverage_gate: $f is not in coverage.xml" >&2; exit 1; }
done
diff-cover coverage.xml --compare-branch="$1" --fail-under=90
