"""`llm_ledger`: tenant, turn, budget month and the estimate flag (arch 05 5.3, E2-T7).

Revision ID: 0007
Revises: 0006
"""

from __future__ import annotations

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE llm_ledger ADD COLUMN tenant_id uuid")
    op.execute("ALTER TABLE llm_ledger ADD COLUMN turn_id uuid")
    op.execute("ALTER TABLE llm_ledger ADD COLUMN month date")
    op.execute("ALTER TABLE llm_ledger ADD COLUMN estimated boolean NOT NULL DEFAULT false")
    # FORCE RLS binds the owner and no policy lets it update: a plain backfill matches 0 rows.
    op.execute("ALTER TABLE llm_ledger NO FORCE ROW LEVEL SECURITY")
    op.execute("UPDATE llm_ledger SET month = date_trunc('month', ts AT TIME ZONE 'UTC')::date")
    op.execute("ALTER TABLE llm_ledger FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE llm_ledger ALTER COLUMN month SET NOT NULL")


def downgrade() -> None:
    op.execute(
        "ALTER TABLE llm_ledger DROP COLUMN estimated, DROP COLUMN month, "
        "DROP COLUMN turn_id, DROP COLUMN tenant_id"
    )
