"""Per-tenant monthly budgets: the limit, the month row, the open reservations, and the ledger
access of fa_worker and fa_eval (arch 05 5.3 and 5.4, ADR-062, E2-T13).

Expand only, so the previous api image runs on this schema. The downgrade drops the limits, the
budget rows and the open reservations; the ledger rows stay.

Revision ID: 0010
Revises: 0009
"""

from __future__ import annotations

from alembic import op

from src.db.rls import EVAL_TENANT_ID

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

_OWN = "tenant_id = current_setting('app.tenant_id')::uuid"
_IS_EVAL = f"tenant_id = '{EVAL_TENANT_ID}'::uuid"
_ROLES = "fa_app, fa_worker, fa_eval"


def upgrade() -> None:
    op.execute("ALTER TABLE tenants ADD COLUMN monthly_budget_usd numeric(12,6) NOT NULL DEFAULT 0")
    op.execute(
        "CREATE TABLE tenant_budget ("
        "tenant_id uuid NOT NULL REFERENCES tenants (id), "
        "month date NOT NULL, "
        "used_usd numeric(12,6) NOT NULL DEFAULT 0, "
        "PRIMARY KEY (tenant_id, month))"
    )
    op.execute(
        "CREATE TABLE budget_reservation ("
        "turn_id uuid PRIMARY KEY, "
        "tenant_id uuid NOT NULL REFERENCES tenants (id), "
        "month date NOT NULL, "
        "amount_usd numeric(12,6) NOT NULL, "
        "created_at timestamptz NOT NULL DEFAULT now())"
    )
    for table in ("tenant_budget", "budget_reservation"):
        # fa_owner owns every table, whoever runs this (superuser, RDS admin or fa_owner).
        op.execute(f"ALTER TABLE {table} OWNER TO fa_owner")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        for suffix in ("app", "worker", "eval"):
            op.execute(
                f"CREATE POLICY {table}_{suffix} ON {table} FOR ALL TO fa_{suffix} "
                f"USING ({_OWN}) WITH CHECK ({_OWN})"
            )
        # fa_eval reads and writes the eval tenant's budget only, whatever app.tenant_id says.
        op.execute(
            f"CREATE POLICY {table}_eval_pin ON {table} AS RESTRICTIVE FOR ALL TO fa_eval "
            f"USING ({_IS_EVAL}) WITH CHECK ({_IS_EVAL})"
        )
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON tenant_budget TO {_ROLES}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON budget_reservation TO {_ROLES}")
    op.execute("GRANT SELECT (monthly_budget_usd) ON tenants TO fa_worker")

    # shortcut: plain CREATE INDEX blocks writes until commit; use CONCURRENTLY once a live
    # environment holds enough rows for that to matter.
    op.execute("CREATE INDEX llm_ledger_turn_idx ON llm_ledger (turn_id)")
    op.execute("GRANT SELECT, INSERT ON llm_ledger TO fa_worker")
    op.execute("GRANT INSERT ON llm_ledger TO fa_eval")
    op.execute(
        "CREATE POLICY llm_ledger_read_worker ON llm_ledger FOR SELECT TO fa_worker USING (true)"
    )
    op.execute(
        "CREATE POLICY llm_ledger_insert_worker ON llm_ledger FOR INSERT TO fa_worker "
        "WITH CHECK (true)"
    )
    # A literal, not app.tenant_id: `Ledger.append` sets no setting.
    op.execute(
        "CREATE POLICY llm_ledger_insert_eval ON llm_ledger FOR INSERT TO fa_eval "
        f"WITH CHECK ({_IS_EVAL})"
    )


def downgrade() -> None:
    for name in ("insert_eval", "insert_worker", "read_worker"):
        op.execute(f"DROP POLICY llm_ledger_{name} ON llm_ledger")
    op.execute("REVOKE INSERT ON llm_ledger FROM fa_eval")
    op.execute("REVOKE SELECT, INSERT ON llm_ledger FROM fa_worker")
    op.execute("DROP INDEX llm_ledger_turn_idx")
    op.execute("DROP TABLE budget_reservation, tenant_budget")
    # The column grant of fa_worker goes with the column.
    op.execute("ALTER TABLE tenants DROP COLUMN monthly_budget_usd")
