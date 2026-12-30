# FinAdvisor

**Compliance-Aware Wealth Advisor RAG Assistant**

FinAdvisor answers the questions of wealth advisors from regulations and fund documents. Each
sentence of an answer cites a source and a quote, and code checks both before the user sees the
sentence. If the evidence is weak, the user gets a refusal, not a guess.

> **Status: in build.** The design below is the target (v3.4). The foundation (E0) and the RAG core
> (E1) are merged, and the LLM gateway (E2) is in progress. There is no chat endpoint, frontend or
> AWS environment yet, and the latency targets are not measured. See
> [What runs today](#what-runs-today).

## Design

![FinAdvisor target design, from the question to the response: the edge, api steps 1 to 8, Postgres, Kong, OpenAI and the document pipeline](docs/architecture.svg)

"Redis" in the picture is Valkey, which uses the same commands.

### How a question becomes an answer

The api runs one fixed sequence. There is no agent loop.

1. **Check the user.** Verify the Cognito token, find the tenant and role, apply the request limits.
2. **Check the question.** Hide personal data, look for prompt injection, find the as-of date.
3. **Cache and embed.** Reserve money from the tenant budget, look in the answer cache, embed the
   question. A cache hit is verified again and goes to step 8.
4. **Hybrid search.** Vector and full-text search in Postgres, only on documents the user may see and
   that are valid on the as-of date. Keep 30 passages.
5. **Rerank.** Score the first 15 passages and keep the best 6.
6. **Evidence gate.** Weak evidence gives a refusal, with no answer call.
7. **Answer.** Stream a JSON answer with a source and a quote for each sentence.
8. **Verify and send.** Check the source, quote, numbers and personal data of each sentence, then send
   it over SSE.

If the reranker or OpenAI is not available, the user gets the source passages with no model text. (A
similarity limit, set only after evaluation, can later allow an answer without rerank scores.)

### Main decisions

| Topic | Decision |
|-------|----------|
| Model access | OpenAI is the only provider. Every call goes through Kong, which is internal only and is the one holder of the OpenAI key. Users never reach Kong; the api is the edge. |
| Models | `gpt-6.1-terra` answers. `gpt-6-luna` reranks and is the fallback for answers. `text-embedding-3-small` (1024 dimensions) embeds. `gpt-6.2-sol` is for offline evaluation only. |
| Tenants | Forced row-level security in Postgres on every table. Identity comes only from a verified token. |
| Time | Documents keep their valid dates, so a question can ask for the rules on a past date. |
| Data | PostgreSQL 17 with pgvector is the source of truth. Valkey holds only the answer cache, the request limits and the stream for a resumed answer. |
| Documents | A job reads public sources (eCFR, SEC, EUR-Lex, legislation.gov.uk), scans, chunks and embeds them, and publishes each document in one transaction. |
| Frontend | A React app, separate from the backend. They share only a REST and SSE contract, and each side deploys alone. |
| Platform | AWS ECS Fargate (ARM) behind CloudFront and WAF, all in Terraform. The demo is built and destroyed on demand; production is a separate account in two zones. |
| Images | `fa-api` (api, worker, jobs) and `fa-kong`, built once and promoted by digest. |
| Observability | Langfuse for model calls, X-Ray for traces, CloudWatch for metrics and alarms. |

The full design is in the [sage repository](https://github.com/Keshav0375/sage):
[architecture](https://github.com/Keshav0375/sage/blob/main/context/finadvisor/arch/architecture.md),
[15 diagrams](https://github.com/Keshav0375/sage/blob/main/context/finadvisor/arch/architecture-diagram.md) and
[decisions](https://github.com/Keshav0375/sage/blob/main/context/finadvisor/arch/decision-logs.md).

### Build order

Epics are built one at a time. All code comes first and the end-to-end demo is last.

| Epic | Scope |
|------|-------|
| E0 | Foundation: config, probes, migrations, compose, CI |
| E1 | RAG core: schema, row-level security, identity, retrieval, evidence gate, cache |
| E2 | LLM gateway and answer workflow |
| E3 | Frontend |
| E4 | Data platform |
| E5 | Evaluation and LLMOps |
| E6 | Safety: verifiers and guards |
| E7 | Infrastructure and delivery |
| E8 | Observability and production |
| E9 | End-to-end demo |

## What runs today

```
docker compose up -d --wait     postgres (pgvector, PostgreSQL 17), kafka, valkey, kong, migrate (one-shot), api
  kong POST /llm/*              model egress to OpenAI; the only holder of the OpenAI key (needs `apikey`)
  api  GET /healthz             liveness, no dependencies
  api  GET /readyz              readiness: database and model ids (cached, bounded by a timeout)
```

These parts are merged and tested, but no api route calls them yet: Cognito token checks, tenant
sessions under row-level security, hybrid search, rerank, the evidence gate, embedding generations and
the answer cache.

Where the code still differs from the design:

- Embeddings and rerank still call Voyage directly. E2-T8 and E2-T9 move them to OpenAI through Kong.
- The gateway code that calls Kong is in `backend/src/llm_gateway/`, but no api route calls it yet;
  E2-T11 builds it at runtime.
- Kafka is in the compose stack, but the design has no Kafka runtime.

| Layer | Technology |
|-------|-----------|
| Backend | Python 3.12, FastAPI, SQLAlchemy 2.x async |
| Database | PostgreSQL 17 + pgvector, Alembic migrations |
| Cache | Valkey 8 |
| Model egress | Kong 3.9.5, no database |
| Observability | structlog, Langfuse Cloud tracing (off unless `LANGFUSE_ENABLED=true`) |
| CI | GitHub Actions: lint, types, unit, integration, coverage, compose, kong, pip-audit, gitleaks, trivy |

## Quick start

Prerequisites: Python 3.12, Poetry 2.1, Docker Desktop running.

```bash
cp .env.example .env            # fill OPENAI_API_KEY, KONG_LLM_API_KEY, DB_* and FA_*_PASSWORD
docker compose up -d --wait     # postgres, kafka, valkey, kong, migrate, api
curl localhost:8000/healthz     # 200
curl localhost:8000/readyz      # 200 once all checks pass
docker compose down -v
```

Demo values are fine locally (use `[A-Za-z0-9._-]` in the two keys); `kong` exits if one is left
`REPLACE_ME`.

Host ports bind to `127.0.0.1` and come from `POSTGRES_HOST_PORT`, `KAFKA_HOST_PORT`,
`VALKEY_HOST_PORT`, `API_HOST_PORT` and `KONG_LLM_HOST_PORT` (defaults 5432, 9092, 6379, 8000, 8100;
see `.env.example`), so a busy port or a second project (`docker compose -p other up`) needs only
different values. To limit the wait, add `--wait-timeout <seconds>`. The `make` targets and
`check_compose.sh` do this with `COMPOSE_WAIT_TIMEOUT_S` (default 300).

A local database volume made by the PostgreSQL 16 image does not start on PostgreSQL 17
(`postgres` exits with "database files are incompatible with server"). If you do not need
its data, `docker compose down -v` removes it (and the Kafka data), then `up` builds a new one. To
keep it, run the new stack under another project name (`docker compose -p finadvisor17 up -d --wait`),
or first dump the data with the old `pgvector/pgvector:0.8.5-pg16` image.

## Entrypoints and migrations

Outside compose, the settings come from the environment or from `backend/.env`, not from the `.env` in
the repo root. Copy `.env.example` to `backend/.env` and fill `DB_*`, `FA_*_PASSWORD` and
`KONG_LLM_API_KEY` first. `migrate` uses the admin login of that file. The api refuses that login, so
give it `fa_app`.

```bash
cd backend && poetry install --with dev
# alembic upgrade head on the configured database
poetry run python -m src.entrypoint jobs migrate
# serve the API: 0.0.0.0, one uvicorn process
DB_USER=fa_app DB_PASSWORD='<value of FA_APP_PASSWORD>' poetry run python -m src.entrypoint api
```

`jobs migrate` brings the database to the newest revision; run it before the first `api`. Revision
`0001` is the v2 schema of `backend/db/schema.sql`; `0002` adds the v3 tables and renames the v2
`documents` and `chunks` to `v2_documents` and `v2_chunks`, keeping their rows; `0003` creates the
roles `fa_owner`, `fa_app`, `fa_worker` and `fa_eval` (passwords from `FA_*_PASSWORD`), forces
row-level security on every table and hands the tables to `fa_owner`. Later revisions are in
`backend/migrations/versions/`. Run it the first time as a
superuser, or as the database owner with `CREATEROLE` (RDS; `vector` installed). The api refuses a
role that is a superuser, an owner, has `BYPASSRLS`, `REPLICATION`, `CREATEROLE` or `CREATEDB`, or is
a member of any role: compose runs it as `fa_app`, and outside compose set `DB_USER=fa_app` and
`DB_PASSWORD` to the value of `FA_APP_PASSWORD`. Any other command exits 2 with usage. Migrations live
in `backend/migrations/`; the database URL is never in `alembic.ini`, it comes from the settings.
Compose runs `migrate` on the runtime image after Postgres is healthy, and `api` starts only
once it exited 0.

A database built earlier from `schema.sql` (before migrations) has the tables but no
`alembic_version` table. `jobs migrate` refuses it with exit 1 and never stamps on its own. After
checking that the schema matches `schema.sql`, mark it once, then run migrate again:

```bash
cd backend && poetry run python -m alembic stamp 0001
```

## Key commands

Move `backend/.env` away before you run the unit tests: some tests expect settings that are not set, and
that file sets them.

```bash
# Quality gate (run after every change), in backend/
cd backend && poetry install --with dev
poetry run ruff check . && poetry run ruff format --check . && poetry run mypy src/
cd ..                           # the commands below run from the repo root
make test-unit                  # pytest -m "not integration"
make test-integration           # starts postgres, kafka, valkey, migrate; always tears down
python3 -m unittest discover -s tests/ci               # tests of the CI scripts and workflow
tests/compose/check_compose.sh  # compose acceptance (RUNTIME=0 skips the Docker run)
```

## Documentation

- [docs/repo-layout.md](docs/repo-layout.md): what is in the repo and why
- [docs/ci.md](docs/ci.md): the CI jobs, security exceptions, scripts
- [docs/spikes/](docs/spikes/): spike results and their fallbacks
- [docs/testing.md](docs/testing.md): test helpers (HTTP replay, race harness, Kafka stop, OTLP sink)

## License

[GPL v3](LICENSE). Interview project for demonstration purposes.
