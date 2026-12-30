#!/usr/bin/env bash
# Fails when LiteLLM is referenced by a tracked file outside the allowlist, or when the backend
# dependency files mention it (ADR-005, ADR-054: the backend calls models only through Kong /llm/*).
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

# Historical records, this script and its test keep the word on purpose.
# tests/compose/check_compose.sh asserts that no litellm image is in the compose file.
# ci-backend.yml runs this script and tests/ci/test_ci_workflow.py asserts that it does, by name.
ALLOWLIST=(
  'scripts/check_no_litellm.sh'
  'backend/tests/test_check_no_litellm.py'
  'tests/compose/check_compose.sh'
  '.github/workflows/ci-backend.yml'
  'tests/ci/test_ci_workflow.py'
)

excludes=()
for entry in "${ALLOWLIST[@]}"; do
  excludes+=(":(exclude)${entry}")
done

status=0

# git grep exits 0 on a match, 1 on none, and above 1 on an error, which must not pass silently.
grep_status=0
matches=$(git grep -il litellm -- . "${excludes[@]}") || grep_status=$?
if [ "${grep_status}" -eq 0 ]; then
  echo "check_no_litellm: LiteLLM referenced outside the allowlist:" >&2
  echo "${matches}" >&2
  status=1
elif [ "${grep_status}" -ne 1 ]; then
  echo "check_no_litellm: git grep failed (exit ${grep_status})" >&2
  exit 2
fi

for dependency_file in backend/poetry.lock backend/pyproject.toml; do
  if [ -f "${dependency_file}" ] && grep -qi litellm "${dependency_file}"; then
    echo "check_no_litellm: ${dependency_file} mentions litellm" >&2
    status=1
  fi
done

exit "${status}"
