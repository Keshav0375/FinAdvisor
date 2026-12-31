# Repository layout

E0-T16 removed the v2 application code. This is what stays and why. Everything else is built again
in E1 and later epics.

| Path | Why it stays |
|------|--------------|
| `backend/src/main.py`, `api/probes.py` | The FastAPI app and the `/healthz` and `/readyz` probes (E0-T2). |
| `backend/src/config.py` | The one typed `Settings` class; every knob and its env var (E0-T3). |
| `backend/src/entrypoint.py` | `api` and `jobs migrate` entrypoints used by the image and compose (E0-T5). |
| `backend/src/errors.py` | `FinAdvisorError` base and `AuthorizationError`, mapped to HTTP in `main.py`; `ApiError`, the refusal of a request before its stream starts. |
| `backend/src/api/chat.py`, `api/envelope.py` | `POST /v1/chat` and `GET /v1/chat/{turn_id}/events`, the server-sent answer stream and its resume, and the error envelope both use (E2-T11). |
| `backend/src/api/rate_limit.py` | Request limits per user and tenant on `POST /v1/chat`, counted in Valkey (E2-T14). |
| `backend/src/api/me.py`, `api/conversations.py`, `backend/src/conversations.py` | `GET /v1/me`; the user's conversations and messages, soft delete and feedback on an answer (routers, then models and SQL) (E2-T17). |
| `backend/src/api/edge.py` | The api edge, one plain ASGI middleware: forged headers stripped, request id, body limit, request fuse, access log (E2-T16). |
| `backend/src/chat_pipeline/` | The answer workflow of a turn, its SSE events and framing, the turn's SQL and the Valkey resume stream (E2-T11). |
| `backend/src/textmatch.py` | Finds a model's quote in a passage after normalization (E2-T11). |
| `backend/src/db/` | Async engine builder and the migration guard (E0-T5). |
| `backend/src/observability/` | structlog setup and the Langfuse SDK 5.x tracing wrapper (E0-T8). |
| `backend/src/model_lifecycle.py` | Retired-model check run in CI (E0-T4). |
| `backend/src/llm_gateway/` | Model-call types, the adapter through Kong, the answer parser and the static policy prompt (E2-T6); the price table, the cost meter and the `llm_ledger` appends (E2-T7); the per-tenant monthly budget in `budget.py` and the ledger export, import and month-to-date check in `ledger_export.py` (E2-T13); the circuit breaker in `breaker.py` and the token shed ladder in `shed.py` (E2-T12). |
| `backend/src/pii/` | Redactor interface and regex fallback, used by the tracing masker. `redactor.py` and `PII_MODE` (the DLP mode) are pruned later. |
| `backend/migrations/`, `backend/db/schema.sql`, `backend/alembic.ini` | Baseline v2 schema (revision `0001`) and the v3 tables (`0002`, E1-T2); `schema.sql` is the baseline only. |
| `backend/tests/` | Tests of the above, the helpers in `tests/helpers/` (HTTP replay, race harness, Kafka stop, OTLP sink) and the Docker image check. |
| `backend/Dockerfile`, `backend/pyproject.toml`, `backend/poetry.lock`, `backend/ruff.toml` | Image and tooling of the backend. |
| `docker-compose.yml`, `docker-compose.override.yml`, `.env.example`, `.env.integration` | Local stack: postgres, kafka, valkey, kong, migrate, api. |
| `.github/workflows/ci-backend.yml`, `ci-security.yml`, `ci-compose.yml`, `ci-kong.yml`, `.github/scripts/ci_gate.py`, `branch_rules.py`, `.gitleaks.toml`, `.trivyignore`, `ci/pg_major`, `backend/scripts/coverage_gate.sh` | PR gates, one workflow per job with one gate check each, the branch rules script, and the coverage limits: 80% of lines, 90% of changed lines (E0-T13, E0-T14, E2-T3, E2-T4). |
| `.github/workflows/epic-flow.yml`, `pr-ticket.yml`, `.github/scripts/epic_flow.py` | Board automation: PR to ticket link, one ticket in progress at a time, next epic start; sets an empty `Ticket type` from the ticket's label. |
| `kong/` | The Kong 3.9.5 image of the `/llm/*` model egress: a DB-less config template, the entrypoint that renders it and the `plugins/langfuse-tracer/` plugin, which sends one Langfuse generation per call without text (E2-T15). Only this container holds the OpenAI key (E2-T5). |
| `scripts/` | the ADR-005 gateway policy guard, `check_pg_major.sh`, `check_no_skips.sh`. |
| `tests/ci/`, `tests/compose/` | Stdlib tests of the CI scripts and workflows, and the compose acceptance check. |
| `tests/kong/` | Tests of the Kong render and image settings, `check_kong.sh` (the routes against a stub OpenAI) and `check_langfuse_tracer.sh` (the langfuse-tracer plugin against a stub Langfuse). |
| `Makefile`, `pyproject.toml`, `poetry.lock` | Test entry points and the root tooling environment. |
| `docs/` | CI, testing and this page. |
| `docs/contracts/` | Generated contracts the frontend builds on: `sse-events.json`, the events of the answer stream (E2-T11). |

Removed in E0-T16: the agent, retrieval, auth and ingest code, the Vite frontend, the Terraform
(GCP) stack, `tools/stub-chat-api`, the synthetic corpus and eval data, and the v2 tests and
docs that covered them. Git history keeps all of it.

## Architecture references

The v3 architecture lives in the sage repository (`context/finadvisor/arch/`):

- `deep-dive/00-as-built-baseline.md#3-containers-and-components`
- `deep-dive/00-as-built-baseline.md#13-gap-register`
- `deep-dive/11-tech-stack.md#111-runtime-and-application`
- `deep-dive/11-tech-stack.md#115-compute-network-iac-delivery`
- `deep-dive/11-tech-stack.md#117-rejected-or-retired-history-not-current`
- `deep-dive/14-delivery-workflows.md#143-pr-ci-d17`
- `deep-dive/14-delivery-workflows.md#1412-superseded-v2-gcp`
- `decision-logs.md#adr-053`
