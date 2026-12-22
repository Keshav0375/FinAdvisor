# FinAdvisor

**Compliance-Aware Wealth Advisor RAG Assistant**

This repository holds the E0 foundation of FinAdvisor v3: a small FastAPI service with health and
readiness probes, typed settings, structured logging, Langfuse tracing, a migration guard and the
CI that checks them. The v2 application code (agent, retrieval, frontend, Terraform, the stub chat
API and the sample data) was removed in E0-T16. E1 and later epics build the v3 product on this
base. See [docs/repo-layout.md](docs/repo-layout.md) for what stays and why.

## What runs today

```
docker compose up -d --wait     postgres (pgvector 16), kafka, migrate (one-shot), api
  api  GET /healthz             liveness, no dependencies
  api  GET /readyz              readiness: database reachable (cached, bounded by a timeout)
```

| Layer | Technology |
|-------|-----------|
| Backend | Python 3.12, FastAPI, SQLAlchemy 2.x async |
| Database | PostgreSQL 16 + pgvector, Alembic migrations |
| Events | Kafka (compose service, used by later epics) |
| LLM access | Anthropic SDK client built at startup (agent code arrives in E1+) |
| Observability | structlog, Langfuse Cloud tracing (off unless `LANGFUSE_ENABLED=true`) |
| CI | GitHub Actions: lint, types, unit, integration, compose, pip-audit, gitleaks, trivy |

## Quick start

Prerequisites: Python 3.12, Poetry 2.1, Docker Desktop running.

```bash
cp .env.example .env            # fill ANTHROPIC_API_KEY and the DB_* values (demo values are fine locally)
docker compose up -d --wait     # postgres, kafka, migrate, api
curl localhost:8000/healthz     # 200
curl localhost:8000/readyz      # 200 once the database answers
docker compose down -v
```

Host ports bind to `127.0.0.1` and come from `POSTGRES_HOST_PORT`, `KAFKA_HOST_PORT` and
`API_HOST_PORT` (defaults 5432, 9092, 8000; see `.env.example`), so a busy port or a second project
(`docker compose -p other up`) needs only different values. `up --wait` waits
`COMPOSE_WAIT_TIMEOUT_S` seconds (default 300).

## Entrypoints and migrations

```bash
cd backend
python -m src.entrypoint api            # serve the API: 0.0.0.0, one uvicorn process
python -m src.entrypoint jobs migrate   # alembic upgrade head on the configured database
```

`jobs migrate` builds an empty database up to the schema in `backend/db/schema.sql` (revision
`0001`); run it before the first `api`. Any other command exits 2 with usage. Migrations live in
`backend/migrations/`; the database URL is never in `alembic.ini`, it comes from the settings.
Compose runs `migrate` on the runtime image after Postgres is healthy, and `api` starts only
once it exited 0.

A database built earlier from `schema.sql` (before migrations) has the tables but no
`alembic_version` table. `jobs migrate` refuses it with exit 1 and never stamps on its own. After
checking that the schema matches `schema.sql`, mark it once, then run migrate again:

```bash
cd backend && python -m alembic stamp 0001
```

## Key commands

```bash
# Quality gate (run after every change)
cd backend && poetry install --with dev
poetry run ruff check . && poetry run ruff format --check . && poetry run mypy src/
make test-unit                  # pytest -m "not integration"
make test-integration           # starts postgres, kafka, migrate; always tears down
python -m unittest discover -s tests/ci                # tests of the CI scripts and workflow
tests/compose/check_compose.sh  # compose acceptance (RUNTIME=0 skips the Docker run)
```

## Documentation

- [docs/repo-layout.md](docs/repo-layout.md): what is in the repo and why
- [docs/ci.md](docs/ci.md): the CI jobs, security exceptions, scripts
- [docs/testing.md](docs/testing.md): test helpers (HTTP replay, race harness, Kafka stop, OTLP sink)

## License

Private. Interview project for demonstration purposes.
