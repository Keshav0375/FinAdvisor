# CI

Workflow: `.github/workflows/ci.yml` (name `CI`). Runs on every pull request to `main`
or `master` (the v3 build branch) and every push to either. Token is read-only
(`permissions: contents: read`), a newer push cancels the superseded run of the same pull request, every action is pinned to a full commit SHA with its tag in
a comment, and no job reads a repository secret: all test credentials are throwaway values built
inside the workflow (the integration database password is `ci-<run_id>-<run_attempt>`).

Making these jobs required checks is a branch-protection setting on GitHub, not a file in the repo.

## Jobs

| Job | What it runs |
| --- | --- |
| `backend-static` | `poetry check --lock`, `poetry install --with dev` from `backend/poetry.lock`, `ruff check`, `ruff format --check`, `mypy src/`, `python -m src.model_lifecycle` (E0-T4, default env), the ADR-005 gateway policy check in `scripts/` (E0-T6), then `python -m unittest discover -s tests/ci` (the tests of the CI scripts and of this workflow) |
| `backend-unit` | same install, `pytest -m "not integration"` |
| `backend-integration` | service containers `pgvector/pgvector:0.8.5-pg16` and `apache/kafka:4.4.0` (health checks, so the job waits for healthy), `postgresql-client-16`, `scripts/check_pg_major.sh`, `python -m src.entrypoint jobs migrate`, `pytest -m integration` with `REQUIRE_SERVICES=1`, then `scripts/check_no_skips.sh` |
| `frontend` | Node 20, `npm ci` from `frontend/package-lock.json`, `npm run lint`, `typecheck`, `test`, `build` |
| `compose` | `tests/compose/check_compose.sh` (whole stack up with throwaway values, probes, clean teardown) |
| `stub-chat-api` | lint, format, unit tests with a coverage floor, image acceptance script for `tools/stub-chat-api` |
| `terraform-edge` | `terraform fmt`, `validate`, `test` (mocked provider) and the no-NAT policy check for `terraform/edge` |

Tool versions (Python 3.12, Poetry 2.1.2, Node 20) live in the workflow-level `env`. Out of scope
here: trivy, gitleaks and pip-audit (E0-T14), deploy and WIF (E10), the eval gate (E7).

## Scripts

- `scripts/check_pg_major.sh` reads the expected PostgreSQL major from `ci/pg_major` (the one file
  that holds it, value `16`, the Cloud SQL major, ADR-027), fails unless the service container's
  `SHOW server_version_num` major matches, and fails unless `docker-compose.yml` and the workflow
  name the same pgvector image ending in `-pg<major>`. Exit 1 = wrong major or image, 2 = cannot
  check. Bumping the major is a change to `ci/pg_major`, the compose image and the workflow image
  together.
- `scripts/check_no_skips.sh <log>` fails when the pytest summary of the integration run shows
  `skipped`, `failed` or `error`, or no passed test. A skipped integration test means a service was
  missing and the run proved nothing.
- `tests/ci/` holds stdlib-only tests for both scripts and for the workflow policy (pinned SHAs,
  lockfile installs, job list, one postgres image, matching password expressions). Run them with
  `python -m unittest discover -s tests/ci -p "test_*.py" -v`.

## Negative controls

Each is done once on a throwaway branch from the PR branch: push, open or look at the `CI` run, record
the run link in the table below, then delete the branch. Nothing is merged.

| Control | Change on the throwaway branch | Expected |
| --- | --- | --- |
| ruff | add `import os` (unused) to a file under `backend/src` | `backend-static` red at Lint |
| mypy | change a return annotation to a wrong type | `backend-static` red at Type check |
| unit test | add a test that asserts `False` | `backend-unit` red |
| integration test | add an `integration` test that asserts `False` | `backend-integration` red |
| eslint | add an unused variable under `frontend/src` | `frontend` red at Lint |
| TypeScript | assign a string to a number | `frontend` red at Type check |
| vitest | add a failing test | `frontend` red at Test |
| retired model id | add `LLM_MODEL_ANSWER: claude-sonnet-4-20250514` to the `backend-static` job `env` | `backend-static` red at the model-id step; green with the default |
| PG major | change the postgres service image to `pgvector/pgvector:0.8.5-pg18` | `backend-integration` red at `check_pg_major.sh`; green on `-pg16` |

### Results

Run on 2026-12-20 from commit `dcee150`, one draft pull request per control, all closed without a merge.
The green run with the defaults is in [PR gate time](#pr-gate-time).

| Control | Run | Result |
| --- | --- | --- |
| ruff | [50674186896](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674186896) | `backend-static` red at Lint |
| mypy | [50674192226](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674192226) | `backend-static` red at Type check |
| unit test | [50674201138](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674201138) | `backend-unit` red at Unit tests |
| integration test | [50674205434](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674205434) | `backend-integration` red at Integration tests; `backend-unit` also red, because `tests/test_service_gate.py` pins the number of integration tests |
| eslint | [50674210200](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674210200) | `frontend` red at Lint |
| TypeScript | [50674215122](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674215122) | `frontend` red at Type check |
| vitest | [50674219715](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674219715) | `frontend` red at Test |
| retired model id | [50674226228](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674226228) | `backend-static` red at the model-id step |
| PG major (pg18) | [50674232141](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674232141) | `backend-integration` red at `check_pg_major.sh`; `backend-static` also red, because `tests/ci` compares the image with `docker-compose.yml` |

Checked locally with the same commands (fresh Poetry 2.1.2 environment, job env, real containers):
ruff and mypy report errors on a bad snippet (exit 1); `python -m src.model_lifecycle` exits 0 with
the default env and 1 with `LLM_MODEL_ANSWER=claude-sonnet-4-20250514`; `check_pg_major.sh` exits 0
against `pgvector/pgvector:0.8.5-pg16` and `tests/ci/test_check_pg_major.py` covers 180001 (exit 1)
and an `-pg18` image (exit 1).

## PR gate time

The whole gate must stay under 12 minutes (architecture 7.4, tier PR). Measure a green `CI` run on a
pull request with:

```
gh run view <run-id> --json createdAt,updatedAt
```

Wall time is `updatedAt - createdAt`.

| Run | Wall time | Status |
| --- | --- | --- |
| [50674017199](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674017199) (PR #442) | 1 min 47 s | green, under 12 minutes |
