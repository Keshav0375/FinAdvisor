"""Let fa_worker read `embedding_generations` (arch 05-1 5.14, E1-T10).

Revision ID: 0005
Revises: 0004

0003 gave fa_worker UPDATE (status) only; an UPDATE with a WHERE, a row lock and the status check
of a flip also need SELECT on these columns and a SELECT policy.
"""

from __future__ import annotations

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

_COLUMNS = "SELECT (gen, model_id, dim, status) ON embedding_generations"


def upgrade() -> None:
    op.execute(f"GRANT {_COLUMNS} TO fa_worker")
    op.execute(
        "CREATE POLICY embedding_generations_select_worker ON embedding_generations "
        "FOR SELECT TO fa_worker USING (true)"
    )


def downgrade() -> None:
    op.execute("DROP POLICY embedding_generations_select_worker ON embedding_generations")
    op.execute(f"REVOKE {_COLUMNS} FROM fa_worker")
