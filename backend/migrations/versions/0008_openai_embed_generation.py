"""Embedding generation 2, `text-embedding-3-small` (arch 05-1 5.14, ADR-056, E2-T8).

Every tenant and the column default move to generation 2 and the `voyage-4` generation is retired.
The downgrade fails while generation 2 chunks exist. An api image rollback across this revision
needs `alembic downgrade 0007` first: the old image would search generation 2 with `voyage-4`
vectors.

Revision ID: 0008
Revises: 0007
"""

from __future__ import annotations

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # shortcut: a plain CREATE INDEX blocks writes to chunks until commit; fine while nothing
    # writes them.
    op.execute(
        "CREATE INDEX chunks_embedding_gen2_hnsw ON chunks "
        "USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64) "
        "WHERE kind = 'child' AND embed_gen = 2"
    )
    # FORCE RLS binds the owner and no policy lets it write: a plain UPDATE matches 0 rows.
    op.execute("ALTER TABLE embedding_generations NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE tenants NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "INSERT INTO embedding_generations (gen, model_id, dim, status) "
        "VALUES (2, 'text-embedding-3-small', 1024, 'active')"
    )
    op.execute("UPDATE tenants SET active_embed_gen = 2")
    op.execute("ALTER TABLE tenants ALTER COLUMN active_embed_gen SET DEFAULT 2")
    op.execute("UPDATE embedding_generations SET status = 'retired' WHERE model_id = 'voyage-4'")
    op.execute("ALTER TABLE tenants FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE embedding_generations FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.execute("DROP INDEX chunks_embedding_gen2_hnsw")
    op.execute("ALTER TABLE embedding_generations NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE tenants NO FORCE ROW LEVEL SECURITY")
    op.execute("UPDATE embedding_generations SET status = 'active' WHERE gen = 1")
    op.execute("UPDATE tenants SET active_embed_gen = 1")
    op.execute("ALTER TABLE tenants ALTER COLUMN active_embed_gen SET DEFAULT 1")
    op.execute("DELETE FROM embedding_generations WHERE gen = 2")
    op.execute("ALTER TABLE tenants FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE embedding_generations FORCE ROW LEVEL SECURITY")
