# CI

Four workflows in `.github/workflows/`: `ci-backend.yml` (`ci-backend`), `ci-security.yml`
(`ci-security`), `ci-compose.yml` (`ci-compose`) and `ci-kong.yml` (`ci-kong`). Each runs on every
pull request to `main` or `master` (the v3 build branch) and every push to either; `ci-security` also
runs weekly. None has a
path filter, so a required check always starts, and each ends in one gate check. Token is read-only
(`permissions: contents: read`), a newer push cancels the superseded run of the same pull request,
every action is pinned to a full commit SHA with its tag in a comment, and no job reads a repository
secret: all test credentials are throwaway values built inside the workflow (the integration
database password is `ci-<run_id>-<run_attempt>`).

Making a check required is a GitHub setting; see [Gates and branch rules](#gates-and-branch-rules).

## Jobs

| Job | Workflow | What it runs |
| --- | --- | --- |
| `backend-static` | `ci-backend` | `poetry check --lock`, `poetry install --with dev` from `backend/poetry.lock`, `ruff check`, `ruff format --check`, `mypy src/`, `python -m src.model_lifecycle` (E0-T4, default env), `scripts/fit_gate.py --check` and `scripts/check_gate_committed.py` (E1-T8, confidence gate thresholds; they are fitted on a DEMO set until E5-T3), the ADR-005 gateway policy check in `scripts/` (E0-T6), then `python -m unittest discover -s tests/ci` (the tests of the CI scripts and of the workflows), then the import border test `tests/unit/test_import_rules.py` (arch 17.2) |
| `backend-unit` | `ci-backend` | same install, `pytest -m "not integration"` with coverage; uploads `.coverage.unit` |
| `backend-integration` | `ci-backend` | service containers `pgvector/pgvector:0.8.5-pg17`, `apache/kafka:4.4.0` and `valkey/valkey:8.1.13-alpine` (pinned by digest; health checks, so the job waits for healthy), `postgresql-client-17` (from the PostgreSQL apt repository), `scripts/check_pg_major.sh`, `python -m src.entrypoint jobs migrate`, `pytest -m integration` with `REQUIRE_SERVICES=1`, then `scripts/check_no_skips.sh`; records coverage and uploads `.coverage.integration` |
| `backend-coverage` | `ci-backend` | needs both test jobs, downloads both data files, `backend/scripts/coverage_gate.sh`: `coverage combine`, `coverage report`, `coverage xml`, and on a pull request `diff-cover` against the base branch |
| `compose` | `ci-compose` | `tests/compose/check_compose.sh` (whole stack up with throwaway values, probes, clean teardown) |
| `kong-changes` | `ci-kong` | `.github/scripts/ci_gate.py changed`: a pull request that only touches `frontend/`, `docs/` or `*.md` skips the three jobs below |
| `kong-config` | `ci-kong` | on an arm64 runner (`ubuntu-24.04-arm`): `python -m unittest discover -s tests/kong`, then `tests/kong/check_kong.sh config` (builds the image, also for arm64, and `kong config parse` with the offline route off and on) |
| `kong-integration` | `ci-kong` | on amd64: `tests/kong/check_kong.sh http` (Kong and a stub OpenAI with demo keys: the `/llm/*` routes, body cap, rate limit, logs and the upstream certificate) |
| `kong-plugin` | `ci-kong` | on amd64: `tests/kong/check_langfuse_tracer.sh` (Kong, a stub OpenAI and a stub Langfuse with demo keys: one generation per call, no text exported, a Langfuse failure never slows a call, bad host, sample flag) |
| `pip-audit` | `ci-security` | `poetry export --with dev --without-hashes` from `backend/poetry.lock`, then `pip-audit -r <file> --strict` (E0-T14) |
| `gitleaks` | `ci-security` | history reachable from the checked-out commit (`fetch-depth: 0`; other branches are not scanned), `gitleaks git --log-opts=HEAD --config .gitleaks.toml` (E0-T14) |
| `trivy` | `ci-security` | `trivy fs` (lockfiles, Dockerfiles), then `trivy image` of the backend `runtime` target and of the `kong/` image, all with `--severity HIGH,CRITICAL --exit-code 1 --ignore-unfixed` (E0-T14) |
| `backend-gate` | `ci-backend` | `.github/scripts/ci_gate.py results`: passes only if every other job of the file succeeded |
| `security-gate` | `ci-security` | `.github/scripts/ci_gate.py results`: passes only if every other job of the file succeeded |
| `compose-gate` | `ci-compose` | `.github/scripts/ci_gate.py results`: passes only if every other job of the file succeeded |
| `kong-gate` | `ci-kong` | `.github/scripts/ci_gate.py results`: passes only if every other job of the file succeeded, or was skipped because `kong-changes` said so |

Tool versions (Python 3.12, Poetry 2.1.2, and the pinned pip-audit, poetry-plugin-export,
gitleaks and trivy) live in the workflow-level `env`; each workflow holds its own. The gitleaks and trivy binaries are downloaded
from the vendor release and checked against a SHA-256 in the same block; to bump one, change the
version and the checksum together. Out of scope here: deploy and WIF (E10), the eval gate (E7), SBOM
and image signing.

## Coverage limits

`backend-coverage` applies two limits, both ASSUMPTION (arch 14.3); they only go up.

- 80% of all lines, unit and integration together (`fail_under`, `backend/pyproject.toml`).
- 90% of the changed lines in a pull request (`backend/scripts/coverage_gate.sh`).

Measured 99.11% (1568 statements, 14 missed, commit 38894fe, run on macOS) before the limit was set.
The gate also fails when a data file or a changed `src` file is missing from the report.

## Security jobs (E0-T14)

They live in `ci-security.yml`. Any finding fails the job. Exceptions are written down with a reason and an expiry date:

- `.gitleaks.toml` extends the default rules and allowlists one test fixture (the probe marker in `backend/tests/test_probes.py`) by its exact value and path.
  There is no `.gitleaksignore`.
- `.trivyignore`: every entry sits under a comment with the reason and carries `exp:YYYY-MM-DD`; after
  that date the entry stops working and the job fails again. Today the file has no entries
  (E0-T16 removed the GCP Terraform and the frontend image they covered).
- pip-audit: the `--ignore-vuln` ids in the `pip-audit` job have a comment with reason and expiry.
- Base images stay pinned by digest. A digest bump is the fix for an image finding. One exception:
  `kong/Dockerfile` upgrades `login` and `passwd` (CVE-2026-150246) until a rebuilt `kong:3.9.5`
  base exists; drop that step with the digest bump.

Run them locally with the same commands as the jobs (`gitleaks`, `trivy` and `pip-audit` at the versions
in the `env` of `ci-security.yml`):

```
gitleaks git --log-opts=HEAD --config .gitleaks.toml
trivy fs --scanners vuln,misconfig --severity HIGH,CRITICAL --exit-code 1 --ignore-unfixed .
docker build --target runtime -t finadvisor-api:scan backend && trivy image --severity HIGH,CRITICAL --exit-code 1 --ignore-unfixed finadvisor-api:scan
docker build -t finadvisor-kong:scan kong && trivy image --severity HIGH,CRITICAL --exit-code 1 --ignore-unfixed finadvisor-kong:scan
(cd backend && poetry export --with dev --without-hashes -o /tmp/req.txt && pip-audit -r /tmp/req.txt --strict)
```

### Security negative controls

Same method as above: a draft pull request into `main` per control, run link recorded, closed without a merge.
Run on 2026-12-20, draft pull requests #453 to #456, all closed after the runs.

| Control | Seeded defect | Expected red job | Run link |
| --- | --- | --- | --- |
| clean (PR #453) | none | none | `pip-audit` pass ([50701962040](https://github.com/Keshav0375/FinAdvisor/actions/runs/50701962040/job/156452671470)), `gitleaks` pass ([50701962040](https://github.com/Keshav0375/FinAdvisor/actions/runs/50701962040/job/156452671477)), `trivy` pass ([50701962040](https://github.com/Keshav0375/FinAdvisor/actions/runs/50701962040/job/156452671450)) |
| pip-audit (PR #454) | in `backend/poetry.lock` set the `urllib3` version to `1.26.4` | `pip-audit` | `pip-audit` red ([50701971868](https://github.com/Keshav0375/FinAdvisor/actions/runs/50701971868/job/156452705152)); `trivy` fs is also red on the same lock, as expected |
| gitleaks (PR #455) | add a tracked `backend/seed_leak.py` that assigns a random 32-character alphanumeric string to `api_key`; the default `generic-api-key` rule flags it and `.gitleaks.toml` does not allow it (an AWS `AKIA` key is blocked by GitHub push protection, and allowlisted examples do not fire) | `gitleaks` | `gitleaks` red ([50701982501](https://github.com/Keshav0375/FinAdvisor/actions/runs/50701982501/job/156452739470)) |
| trivy (PR #456) | in `backend/Dockerfile` change the `runtime` stage to `FROM python:3.8 AS runtime` | `trivy` (image scan) | `trivy` red ([50701998293](https://github.com/Keshav0375/FinAdvisor/actions/runs/50701998293/job/156452790631)) |

## Scripts

- `scripts/check_pg_major.sh` reads the expected PostgreSQL major from `ci/pg_major` (the one file
  that holds it, value `17`, the RDS major, ADR-040), fails unless the service container's
  `SHOW server_version_num` major matches, and fails unless `docker-compose.yml` and the workflow
  name the same pgvector image ending in `-pg<major>`. Exit 1 = wrong major or image, 2 = cannot
  check. Bumping the major is a change to `ci/pg_major`, the compose image and the workflow image
  together.
- `scripts/check_no_skips.sh <log>` fails when the pytest summary of the integration run shows
  `skipped`, `failed` or `error`, or no passed test. A skipped integration test means a service was
  missing and the run proved nothing.
- `.github/scripts/ci_gate.py` (stdlib only): `results` is what the gate jobs run; `changed` (which
  pull requests need the jobs) is used by `ci-kong`; `ci-backend` has no path skip yet.
- `.github/scripts/branch_rules.py` (stdlib only, calls `gh api`): the branch rules, run by hand
  (below).
- `tests/ci/` holds stdlib-only tests for these scripts, for the workflow policy (pinned SHAs,
  lockfile installs, job list, one postgres image, matching password expressions) and for the
  workflow rules (gate `needs`, no path filter, unique job names). Run them with
  `python -m unittest discover -s tests/ci -p "test_*.py" -v`.

## Negative controls

Each is done once on a throwaway branch from the PR branch: push, open or look at the workflow run, record
the run link in the table below, then delete the branch. Nothing is merged.

| Control | Change on the throwaway branch | Expected |
| --- | --- | --- |
| ruff | add `import os` (unused) to a file under `backend/src` | `backend-static` red at Lint |
| mypy | change a return annotation to a wrong type | `backend-static` red at Type check |
| unit test | add a test that asserts `False` | `backend-unit` red |
| integration test | add an `integration` test that asserts `False` | `backend-integration` red |
| retired model id | add `ANSWER_MODEL: gpt-not-a-model` to the `backend-static` job `env` | `backend-static` red at the model-id step; green with the default |
| PG major | change the postgres service image to `pgvector/pgvector:0.8.5-pg18` | `backend-integration` red at `check_pg_major.sh`; green on `-pg17` |

### Results

Run on 2026-12-20 (PostgreSQL 16 was the major then) from commit `dcee150`, one draft pull request per control, all closed without a merge.
The green run with the defaults is in [PR gate time](#pr-gate-time).

| Control | Run | Result |
| --- | --- | --- |
| ruff | [50674186896](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674186896) | `backend-static` red at Lint |
| mypy | [50674192226](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674192226) | `backend-static` red at Type check |
| unit test | [50674201138](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674201138) | `backend-unit` red at Unit tests |
| integration test | [50674205434](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674205434) | `backend-integration` red at Integration tests; `backend-unit` also red, because `tests/test_service_gate.py` pins the number of integration tests |
| retired model id | [50674226228](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674226228) | `backend-static` red at the model-id step |
| PG major (pg18) | [50674232141](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674232141) | `backend-integration` red at `check_pg_major.sh`; `backend-static` also red, because `tests/ci` compares the image with `docker-compose.yml` |

Checked locally with the same commands (fresh Poetry 2.1.2 environment, job env, real containers):
ruff and mypy report errors on a bad snippet (exit 1); `python -m src.model_lifecycle` exits 0 with
the default env and 1 with a retired model id; `check_pg_major.sh` exits 0
against `pgvector/pgvector:0.8.5-pg16` and `tests/ci/test_check_pg_major.py` covers 180001 (exit 1)
and an `-pg18` image (exit 1).

## Gates and branch rules

- Required checks: `ticket-title`, `backend-gate`, `security-gate`, `compose-gate` and `kong-gate`;
  `main` has no `ticket-title`, because `pr-ticket.yml` runs only for pull requests into `master`. A pull
  request is required with 0 approvals, rules apply to administrators, no force push, no deletion.
  Until the owner runs the script, the old job names stay required and still report.
- Owner step, once, after the merge and a green run of the four gates (`kong-gate` needs `ci-kong.yml`
  on `master`):

  ```
  python3 .github/scripts/branch_rules.py
  gh api repos/Keshav0375/FinAdvisor/branches/master/protection
  gh api repos/Keshav0375/FinAdvisor/branches/main/protection
  ```

  Later gates are added to `REQUIRED_CHECKS` and the script is run again, until E7-T4 takes the
  rules over.
- Once the rules are on, a pull request into `main` can merge only if the four gate workflow files
  are part of its merge result, because `main` still has the old workflow and administrators cannot
  bypass. A pull request from `master` brings them. Open pull requests update from `master` first.
  Direct pushes to `master` and `main` are rejected.
- GitHub runs `schedule` only on the default branch, `main`. The weekly security scan stays
  inactive until `ci-security.yml` is on `main`, and then scans `main`.

## PR gate time

The whole gate must stay under 12 minutes (architecture 7.4, tier PR). Measure a green run of each of the
four workflows on a pull request (the gate time is the slowest) with:

```
gh run view <run-id> --json createdAt,updatedAt
```

Wall time is `updatedAt - createdAt`.

| Run | Wall time | Status |
| --- | --- | --- |
| [50674017199](https://github.com/Keshav0375/FinAdvisor/actions/runs/50674017199) (PR #442) | 1 min 47 s | green, under 12 minutes |
