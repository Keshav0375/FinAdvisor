"""Let fa_app find the one `users` row of a verified token (arch 08 8.2, E1-T4).

Revision ID: 0004
Revises: 0003

users_select_app needs app.user_id or the admin role, and the lookup knows neither: it has the
token's tenant and sub. With app.idp_sub unset or empty this policy gives no row.
"""

from __future__ import annotations

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE POLICY users_lookup ON users FOR SELECT TO fa_app USING ("
        "tenant_id = current_setting('app.tenant_id')::uuid "
        "AND idp_sub = nullif(current_setting('app.idp_sub', true), ''))"
    )


def downgrade() -> None:
    op.execute("DROP POLICY users_lookup ON users")
