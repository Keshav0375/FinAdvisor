"""v3 schema: the tables, keys and indexes of arch 05 5.3, 5.12 and 5.13.

Revision ID: 0002
Revises: 0001

Every tenant table starts its key with tenant_id and every foreign key between tenant tables is
composite: FK checks bypass RLS, so a single-column key would let a tenant probe another tenant's
ids. Ids are UUIDv7 made by the application, so no column has an id default. Roles, grants and RLS
are a later revision. The v2 `documents` and `chunks` tables are renamed to `v2_*`, not dropped.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Statements stay separate because asyncpg runs one statement per execute. Parents come first.
UPGRADE_STATEMENTS: tuple[str, ...] = (
    "CREATE EXTENSION IF NOT EXISTS btree_gist",
    # The v2 tables keep their data. Their primary-key index names would clash with the v3 ones.
    "ALTER TABLE documents RENAME TO v2_documents",
    "ALTER TABLE v2_documents RENAME CONSTRAINT documents_pkey TO v2_documents_pkey",
    "ALTER TABLE chunks RENAME TO v2_chunks",
    "ALTER TABLE v2_chunks RENAME CONSTRAINT chunks_pkey TO v2_chunks_pkey",
    # Global reference data, written by migrations only.
    """CREATE TABLE embedding_generations (
    gen       smallint PRIMARY KEY,
    model_id  text NOT NULL,
    dim       integer NOT NULL,
    status    text NOT NULL CHECK (status IN ('building', 'validating', 'active', 'retired'))
)""",
    """INSERT INTO embedding_generations (gen, model_id, dim, status)
    VALUES (1, 'voyage-4', 1024, 'active')""",
    """CREATE TABLE tenants (
    id                uuid PRIMARY KEY,
    slug              text NOT NULL UNIQUE,
    kind              text NOT NULL CHECK (kind IN ('firm', 'public', 'eval')),
    home_cell         text NOT NULL DEFAULT 'use1-a',
    corpus_epoch      bigint NOT NULL DEFAULT 0,
    acl_version       bigint NOT NULL DEFAULT 0,
    active_embed_gen  smallint NOT NULL DEFAULT 1 REFERENCES embedding_generations (gen),
    llm_egress_ack    boolean NOT NULL DEFAULT false
)""",
    """CREATE TABLE users (
    tenant_id      uuid NOT NULL REFERENCES tenants (id),
    id             uuid NOT NULL,
    idp_sub        text NOT NULL,
    role           text NOT NULL CHECK (role IN ('advisor', 'compliance', 'admin')),
    tier           smallint NOT NULL CHECK (tier BETWEEN 1 AND 3),
    jurisdictions  text[] NOT NULL CHECK (jurisdictions <@ ARRAY['US', 'EU', 'UK']),
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, idp_sub)
)""",
    """CREATE TABLE documents (
    tenant_id      uuid NOT NULL REFERENCES tenants (id),
    id             uuid NOT NULL,
    doc_key        text NOT NULL,
    source_id      text NOT NULL,
    title          text NOT NULL,
    doc_type       text NOT NULL,
    jurisdiction   text NOT NULL,
    tier_required  smallint NOT NULL CHECK (tier_required BETWEEN 1 AND 3),
    licence_class  text NOT NULL,
    source_class   text NOT NULL,
    status         text NOT NULL,
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, doc_key)
)""",
    """CREATE TABLE document_versions (
    tenant_id         uuid NOT NULL REFERENCES tenants (id),
    version_id        uuid NOT NULL,
    doc_id            uuid NOT NULL,
    version_key       text NOT NULL,
    valid_range       daterange NOT NULL,
    system_range      tstzrange NOT NULL,
    bronze_sha256     text NOT NULL,
    parser_version    text NOT NULL,
    attribution_text  text,
    scan_passed       boolean NOT NULL DEFAULT false,
    status            text NOT NULL
        CHECK (status IN ('ingesting', 'active', 'superseded', 'quarantined', 'erased')),
    PRIMARY KEY (tenant_id, version_id),
    FOREIGN KEY (tenant_id, doc_id) REFERENCES documents (tenant_id, id),
    CONSTRAINT document_versions_no_overlap
        EXCLUDE USING gist (tenant_id WITH =, doc_id WITH =, valid_range WITH &&)
        WHERE (upper_inf(system_range) AND status NOT IN ('ingesting', 'quarantined', 'erased'))
)""",
    """CREATE UNIQUE INDEX document_versions_idem
    ON document_versions (tenant_id, doc_id, version_key, bronze_sha256)
    WHERE upper_inf(system_range)""",
    """CREATE TABLE chunks (
    tenant_id         uuid NOT NULL REFERENCES tenants (id),
    id                uuid NOT NULL,
    document_id       uuid NOT NULL,
    version_first_id  uuid NOT NULL,
    version_last_id   uuid NOT NULL,
    parent_id         uuid,
    kind              text NOT NULL CHECK (kind IN ('child', 'parent')),
    chunk_index       integer NOT NULL,
    section_path      text NOT NULL,
    content           text NOT NULL,
    context_prefix    text,
    chunk_hash        text NOT NULL,
    valid_range       daterange NOT NULL,
    system_range      tstzrange NOT NULL,
    embed_gen         smallint NOT NULL REFERENCES embedding_generations (gen),
    embedding         halfvec(1024),
    tsv               tsvector
        GENERATED ALWAYS AS (to_tsvector('simple', section_path || ' ' || content)) STORED,
    tier_required     smallint NOT NULL CHECK (tier_required BETWEEN 1 AND 3),
    jurisdiction      text NOT NULL,
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id),
    FOREIGN KEY (tenant_id, version_first_id)
        REFERENCES document_versions (tenant_id, version_id),
    FOREIGN KEY (tenant_id, version_last_id)
        REFERENCES document_versions (tenant_id, version_id),
    FOREIGN KEY (tenant_id, parent_id) REFERENCES chunks (tenant_id, id),
    CONSTRAINT chunks_embedding_child_only CHECK (embedding IS NULL OR kind = 'child'),
    CONSTRAINT chunks_no_overlap
        EXCLUDE USING gist (tenant_id WITH =, document_id WITH =, section_path WITH =,
                            chunk_index WITH =, kind WITH =, embed_gen WITH =,
                            valid_range WITH &&)
        WHERE (upper_inf(system_range))
)""",
    # valid_from is the lower bound of valid_range; NULL (unbounded) counts as one value. Current
    # rows only, so a reverted edit can come back; kind, so a parent and its child may share text.
    """CREATE UNIQUE INDEX chunks_identity
    ON chunks (tenant_id, document_id, section_path, chunk_index, kind, chunk_hash,
               lower(valid_range), embed_gen)
    NULLS NOT DISTINCT
    WHERE upper_inf(system_range)""",
    # One partial HNSW index per embedding generation (05 5.12).
    """CREATE INDEX chunks_embedding_gen1_hnsw ON chunks
    USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)
    WHERE kind = 'child' AND embed_gen = 1""",
    "CREATE INDEX chunks_tsv_gin ON chunks USING gin (tsv)",
    "CREATE INDEX chunks_document_idx ON chunks (tenant_id, document_id)",
    "CREATE INDEX chunks_parent_idx ON chunks (tenant_id, parent_id)",
    "CREATE INDEX chunks_access_idx ON chunks (tenant_id, tier_required, jurisdiction)",
    "CREATE INDEX chunks_hash_idx ON chunks (tenant_id, chunk_hash, embed_gen)",
    """CREATE TABLE conversations (
    tenant_id   uuid NOT NULL REFERENCES tenants (id),
    id          uuid NOT NULL,
    user_id     uuid NOT NULL,
    title       text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, user_id) REFERENCES users (tenant_id, id)
)""",
    """CREATE TABLE messages (
    tenant_id            uuid NOT NULL REFERENCES tenants (id),
    id                   uuid NOT NULL,
    conversation_id      uuid NOT NULL,
    turn_id              uuid NOT NULL,
    role                 text NOT NULL,
    content              text NOT NULL,
    status               text NOT NULL
        CHECK (status IN ('complete', 'refused', 'interrupted', 'failed')),
    model                text,
    prompt_version       text,
    citations            jsonb,
    retrieval_chunk_ids  uuid[],
    retrieval_degraded   boolean NOT NULL DEFAULT false,
    usage                jsonb,
    refusal_code         text,
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, conversation_id) REFERENCES conversations (tenant_id, id)
)""",
    # No FK to messages: seq 0 is inserted before the message exists.
    """CREATE TABLE turn_events (
    tenant_id     uuid NOT NULL REFERENCES tenants (id),
    turn_id       uuid NOT NULL,
    seq           integer NOT NULL,
    user_id       uuid NOT NULL,
    event         text NOT NULL,
    data          jsonb NOT NULL,
    request_hash  text,
    expires_at    timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, turn_id, seq),
    FOREIGN KEY (tenant_id, user_id) REFERENCES users (tenant_id, id)
)""",
    """CREATE UNLOGGED TABLE answer_cache (
    tenant_id            uuid NOT NULL REFERENCES tenants (id),
    cache_key            text NOT NULL,
    answer               text NOT NULL,
    citations            jsonb NOT NULL,
    source_document_ids  uuid[] NOT NULL,
    expires_at           timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, cache_key)
)""",
    """CREATE TABLE ingest_jobs (
    tenant_id   uuid NOT NULL REFERENCES tenants (id),
    id          uuid NOT NULL,
    source_id   text NOT NULL,
    connector   text NOT NULL,
    state       text NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed')),
    attempts    integer NOT NULL DEFAULT 0,
    claimed_at  timestamptz,
    PRIMARY KEY (tenant_id, id)
)""",
    """CREATE TABLE outbox (
    tenant_id       uuid NOT NULL REFERENCES tenants (id),
    id              uuid NOT NULL,
    aggregate_id    uuid NOT NULL,
    aggregate_seq   bigint NOT NULL,
    event_type      text NOT NULL,
    schema_version  integer NOT NULL,
    payload         jsonb NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    published_at    timestamptz,
    PRIMARY KEY (tenant_id, id)
)""",
    """CREATE TABLE quarantine_items (
    tenant_id      uuid NOT NULL REFERENCES tenants (id),
    id             uuid NOT NULL,
    document_id    uuid,
    bronze_sha256  text NOT NULL,
    stage          text NOT NULL CHECK (stage IN ('scan', 'contract')),
    rule           text NOT NULL,
    detail         text,
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id)
)""",
    """CREATE TABLE erasure_ledger (
    tenant_id     uuid NOT NULL REFERENCES tenants (id),
    doc_key_hash  text NOT NULL,
    sha256        text NOT NULL,
    request_id    uuid NOT NULL,
    requested_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, doc_key_hash, sha256)
)""",
    # One request may tombstone several sha256, so request_id cannot be a foreign key.
    """CREATE TABLE erasure_proof (
    tenant_id        uuid NOT NULL REFERENCES tenants (id),
    request_id       uuid NOT NULL,
    stores_checked   text[] NOT NULL,
    rows_removed     jsonb NOT NULL,
    s3_probe_result  jsonb NOT NULL,
    proved_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, request_id)
)""",
    """CREATE TABLE llm_ledger (
    id          uuid PRIMARY KEY,
    ts          timestamptz NOT NULL DEFAULT now(),
    provider    text NOT NULL,
    model       text NOT NULL,
    tokens_in   integer NOT NULL,
    tokens_out  integer NOT NULL,
    cost_usd    numeric NOT NULL,
    request_id  text
)""",
    """CREATE TABLE langfuse_usage (
    month  date PRIMARY KEY CHECK (EXTRACT(DAY FROM month) = 1),
    units  bigint NOT NULL DEFAULT 0
)""",
    """CREATE TABLE eval_scores (
    tenant_id    uuid NOT NULL REFERENCES tenants (id),
    id           uuid NOT NULL,
    message_id   uuid NOT NULL,
    judge_model  text NOT NULL,
    metric       text NOT NULL,
    score        double precision NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, message_id) REFERENCES messages (tenant_id, id)
)""",
    """CREATE TABLE feedback (
    tenant_id   uuid NOT NULL REFERENCES tenants (id),
    id          uuid NOT NULL,
    message_id  uuid NOT NULL,
    user_id     uuid NOT NULL,
    score       smallint NOT NULL CHECK (score IN (-1, 1)),
    comment     text,
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, message_id) REFERENCES messages (tenant_id, id),
    FOREIGN KEY (tenant_id, user_id) REFERENCES users (tenant_id, id)
)""",
)

# Children first. The v3 rows are lost; the v2 tables come back exactly as 0001 left them.
# btree_gist stays, like the extensions of 0001: it may have existed before this revision.
DOWNGRADE_STATEMENTS: tuple[str, ...] = (
    "DROP TABLE feedback, eval_scores, langfuse_usage, llm_ledger, erasure_proof, "
    "erasure_ledger, quarantine_items, outbox, ingest_jobs, answer_cache, turn_events, "
    "messages, conversations, chunks, document_versions, documents, users, tenants, "
    "embedding_generations",
    "ALTER TABLE v2_documents RENAME CONSTRAINT v2_documents_pkey TO documents_pkey",
    "ALTER TABLE v2_documents RENAME TO documents",
    "ALTER TABLE v2_chunks RENAME CONSTRAINT v2_chunks_pkey TO chunks_pkey",
    "ALTER TABLE v2_chunks RENAME TO chunks",
)


def upgrade() -> None:
    connection = op.get_bind()
    for statement in UPGRADE_STATEMENTS:
        connection.exec_driver_sql(statement)


def downgrade() -> None:
    connection = op.get_bind()
    for statement in DOWNGRADE_STATEMENTS:
        connection.exec_driver_sql(statement)
