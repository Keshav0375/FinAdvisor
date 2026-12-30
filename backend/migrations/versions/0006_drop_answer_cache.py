"""Drop `answer_cache`: the answer cache lives in Valkey (arch 05 5.3, ADR-058, E2-T10).

Revision ID: 0006
Revises: 0005

Not expand-only, as arch 05 orders: an api image from before E2-T10 does not start on a 0006
database until `alembic downgrade 0005`. No data is copied (it is a cache). The downgrade builds
the table as 0002 and 0003 left it, so that their downgrades still work.
"""

from __future__ import annotations

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP TABLE answer_cache")


def downgrade() -> None:
    op.execute(
        "CREATE UNLOGGED TABLE answer_cache ("
        "tenant_id uuid NOT NULL REFERENCES tenants (id), "
        "cache_key text NOT NULL, "
        "answer text NOT NULL, "
        "citations jsonb NOT NULL, "
        "source_document_ids uuid[] NOT NULL, "
        "expires_at timestamptz NOT NULL, "
        "PRIMARY KEY (tenant_id, cache_key))"
    )
    op.execute("ALTER TABLE answer_cache OWNER TO fa_owner")
    op.execute("ALTER TABLE answer_cache ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE answer_cache FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY answer_cache_app ON answer_cache AS PERMISSIVE FOR ALL TO fa_app "
        "USING (tenant_id = current_setting('app.tenant_id')::uuid) "
        "WITH CHECK (tenant_id = current_setting('app.tenant_id')::uuid "
        "AND tenant_id <> '00000000-0000-7000-8000-000000000001'::uuid)"
    )
    op.execute(
        "CREATE POLICY answer_cache_eval ON answer_cache AS PERMISSIVE FOR SELECT TO fa_eval "
        "USING (tenant_id = current_setting('app.tenant_id')::uuid)"
    )
    op.execute(
        "CREATE POLICY answer_cache_eval_pin ON answer_cache AS RESTRICTIVE FOR SELECT TO fa_eval "
        "USING (tenant_id IN ('00000000-0000-7000-8000-000000000002'::uuid, "
        "'00000000-0000-7000-8000-000000000001'::uuid))"
    )
    op.execute(
        "CREATE POLICY answer_cache_worker ON answer_cache AS PERMISSIVE FOR ALL TO fa_worker "
        "USING (tenant_id = current_setting('app.tenant_id')::uuid) "
        "WITH CHECK (tenant_id = current_setting('app.tenant_id')::uuid)"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON answer_cache TO fa_app")
    op.execute("GRANT SELECT ON answer_cache TO fa_eval")
    op.execute("GRANT DELETE ON answer_cache TO fa_worker")
    op.execute(
        "GRANT SELECT (tenant_id, cache_key, source_document_ids, expires_at) "
        "ON answer_cache TO fa_worker"
    )
