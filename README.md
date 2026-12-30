# FinAdvisor

**Compliance-Aware Wealth Advisor RAG Assistant**

This repository holds the E0 foundation of FinAdvisor v3: a small FastAPI service with health and
readiness probes, typed settings, structured logging, Langfuse tracing, a migration guard and the
CI that checks them. The v2 application code (agent, retrieval, frontend, Terraform, the stub chat
API and the sample data) was removed in E0-T16. E1 and later epics build the v3 product on this
base. See [docs/repo-layout.md](docs/repo-layout.md) for what stays and why.

## What runs today

```
docker compose up -d --wait     postgres (pgvector, PostgreSQL 17), kafka, valkey, kong, migrate (one-shot), api
  kong POST /llm/*              model egress to OpenAI; the only holder of the OpenAI key (needs `apikey`)
  api  GET /healthz             liveness, no dependencies
  api  GET /readyz              readiness: database reachable (cached, bounded by a timeout)
```

| Layer | Technology |
|-------|-----------|
| Backend | Python 3.12, FastAPI, SQLAlchemy 2.x async |
| Database | PostgreSQL 17 + pgvector, Alembic migrations |
| Events | Kafka (compose service, used by later epics) |
| Cache | Valkey 8 (answer cache) |
| LLM access | OpenAI models through Kong `/llm/*`; the api side is `backend/src/llm_gateway/` |
| Observability | structlog, Langfuse Cloud tracing (off unless `LANGFUSE_ENABLED=true`) |
| CI | GitHub Actions: lint, types, unit, integration, compose, kong, pip-audit, gitleaks, trivy |

## Quick start

Prerequisites: Python 3.12, Poetry 2.1, Docker Desktop running.

```bash
cp .env.example .env            # fill OPENAI_API_KEY, KONG_LLM_API_KEY, DB_* and FA_*_PASSWORD
docker compose up -d --wait     # postgres, kafka, valkey, kong, migrate, api
curl localhost:8000/healthz     # 200
curl localhost:8000/readyz      # 200 once the database answers
docker compose down -v
```

Demo values are fine locally (use `[A-Za-z0-9._-]` in the two keys); `kong` exits if one is left
`REPLACE_ME`.

Host ports bind to `127.0.0.1` and come from `POSTGRES_HOST_PORT`, `KAFKA_HOST_PORT`,
`VALKEY_HOST_PORT`, `API_HOST_PORT` and `KONG_LLM_HOST_PORT` (defaults 5432, 9092, 6379, 8000, 8100;
see `.env.example`), so a
busy port or a second project (`docker compose -p other up`) needs only different values.
`up --wait` waits
`COMPOSE_WAIT_TIMEOUT_S` seconds (default 300).

A local database volume made by the PostgreSQL 16 image does not start on PostgreSQL 17
(`postgres` exits with "database files are incompatible with server"). If you do not need
its data, `docker compose down -v` removes it (and the Kafka data), then `up` builds a new one. To
keep it, run the new stack under another project name (`docker compose -p finadvisor17 up -d --wait`),
or first dump the data with the old `pgvector/pgvector:0.8.5-pg16` image.

## Entrypoints and migrations

```bash
cd backend
python -m src.entrypoint api            # serve the API: 0.0.0.0, one uvicorn process
python -m src.entrypoint jobs migrate   # alembic upgrade head on the configured database
```

`jobs migrate` brings the database to the newest revision; run it before the first `api`. Revision
`0001` is the v2 schema of `backend/db/schema.sql`; `0002` adds the v3 tables and renames the v2
`documents` and `chunks` to `v2_documents` and `v2_chunks`, keeping their rows; `0003` creates the
roles `fa_owner`, `fa_app`, `fa_worker` and `fa_eval` (passwords from `FA_*_PASSWORD`), forces
row-level security on every table and hands the tables to `fa_owner`. Run it the first time as a
superuser, or as the database owner with `CREATEROLE` (RDS; `vector` installed). The api refuses a
role that is a superuser, an owner, has `BYPASSRLS`, `REPLICATION`, `CREATEROLE` or `CREATEDB`, or is
a member of any role: compose runs it as `fa_app`, and outside compose set `DB_USER=fa_app`. Any other command exits 2 with usage. Migrations live in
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
make test-integration           # starts postgres, kafka, valkey, migrate; always tears down
python -m unittest discover -s tests/ci                # tests of the CI scripts and workflow
tests/compose/check_compose.sh  # compose acceptance (RUNTIME=0 skips the Docker run)
```

## Documentation

- [docs/repo-layout.md](docs/repo-layout.md): what is in the repo and why
- [docs/ci.md](docs/ci.md): the CI jobs, security exceptions, scripts
- [docs/testing.md](docs/testing.md): test helpers (HTTP replay, race harness, Kafka stop, OTLP sink)

## License

Private. Interview project for demonstration purposes.
