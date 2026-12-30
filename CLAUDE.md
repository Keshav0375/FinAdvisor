# FinAdvisor — Claude Code Instructions

> Owner: keshxv | Project: Compliance-Aware Wealth Advisor RAG Assistant
> This file governs all Claude Code behavior in this repository.

---

## Scope

After E0-T16 this repo holds only the E0 foundation: FastAPI probes, typed settings, logging, Langfuse
tracing, migrations, the compose stack and CI. See `docs/repo-layout.md` for what stays and why. The
product (agent, retrieval, API, UI) is built again in E1 and later epics from the architecture in the
sage repository. Do not restore v2 code from git history without a ticket.

---

## Tech Stack (Locked)

Changes to this stack require explicit human approval:

| Layer | Technology | Version |
|-------|-----------|---------|
| Backend | Python | 3.12 |
| Framework | FastAPI | latest |
| ORM | SQLAlchemy (async) | 2.x |
| Database | PostgreSQL + pgvector | 17 |
| Model calls | OpenAI via Kong `/llm/*`, own `httpx` adapter (`backend/src/llm_gateway/`), no vendor SDK | n/a |
| LLM Gateway | Kong OSS, DB-less (`kong/`) | 3.9.5 |
| Observability | Langfuse Cloud (ADR-018; not self-hosted) | n/a |
| Container | Docker Compose | 3.x |
| CI | GitHub Actions | n/a |
| Linting | ruff + mypy | n/a |

---

## Coding Standards (Enforced Always)

### Python (Backend)

- `from __future__ import annotations` on every file
- All functions have full type hints — no `Any` unless interfacing with untyped libs
- Async/await everywhere (no sync DB calls, no sync HTTP)
- Pydantic BaseModel for all cross-boundary data (API, tools, config)
- Dependency injection via FastAPI `Depends()` — no singletons, no global state
- No business logic in API layer — routers call services/agents
- Tools are pure async functions with typed Pydantic input/output
- structlog for all logging (never `print()`, never stdlib `logging`)
- Imports: stdlib → third-party → local (ruff isort handles this)

### General

- No comments unless explaining WHY (not what)
- No TODO/FIXME in committed code — use a ticket key
- Tests alongside implementation (never ship untested code)
- Commit messages: `feat:`, `fix:`, `refactor:`, `test:`, `docs:`, `chore:`

---

## Error Handling

```python
# Custom exception hierarchy
class FinAdvisorError(Exception): ...
class AuthorizationError(FinAdvisorError): ...
```

- Catch specific exceptions, never bare `except:`
- structlog context binding: `log = log.bind(user_id=user.sub, trace_id=trace.id)`
- Retry with exponential backoff for external APIs
- Graceful degradation: tracing and redaction failures never fail a request

---

## Testing Strategy

- **Unit tests**: every utility function and pydantic model; `make test-unit`
- **Integration tests**: against real Postgres and Kafka; `make test-integration` (a skipped integration test fails CI)
- **CI script tests**: `python -m unittest discover -s tests/ci`
- Fixtures in `conftest.py`; helpers in `backend/tests/helpers/` (see `docs/testing.md`)
- Use `pytest-asyncio` with `auto` mode

---

## File Naming Conventions

| Category | Pattern | Example |
|----------|---------|---------|
| Pydantic schemas | singular noun | `schemas.py` |
| API routes | resource name | `probes.py` |
| Tests | `test_` + source name | `test_probes.py` |
| Scripts | verb_noun | `check_pg_major.sh` |

---

## Key Commands

```bash
cd backend && poetry install --with dev  # Install deps (from poetry.lock)
poetry run ruff check .                  # Lint
poetry run ruff format --check .         # Format check
poetry run mypy src/                     # Type check
make test-unit                           # Unit tests
make test-integration                    # Integration tests (starts and stops compose services)
python -m unittest discover -s tests/ci  # Tests of the CI scripts and workflow (repo root)
docker compose up -d --wait              # postgres, kafka, migrate, api
tests/compose/check_compose.sh           # compose acceptance check
```

---

## Non-Negotiable Rules

1. **Secrets never in code** — all API keys via env vars. `.env` is gitignored. Use `.env.example` for documentation.
2. **Every tunable value lives in `Settings`** (`backend/src/config.py`) with an env override, and in `.env.example`.
3. **Personal data never in logs or traces** — mask it; sensitive spans export no input or output.
4. **Cost awareness** — before any bulk API call, calculate cost and flag to user.

---

## When Stuck

1. Check `docs/repo-layout.md` and `docs/ci.md`
2. Check `kong/`, `docs/spikes/S-K1.md` and `docs/spikes/S-L1.md` for model, base URL and streaming behaviour
3. Ask the user before implementing anything ambiguous
4. Never guess at financial regulations
