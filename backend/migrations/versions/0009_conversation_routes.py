"""Conversation routes: soft delete, message time and steps, display name, one feedback row per
user and message, and the read indexes (arch 05 5.3, ADR-081, E2-T17).

Expand only, so the previous api image runs on this schema. The downgrade loses `deleted_at`
(deleted conversations show again), `steps`, `created_at` and `display_name`.

Revision ID: 0009
Revises: 0008
"""

from __future__ import annotations

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE conversations ADD COLUMN deleted_at timestamptz")
    # now() is not volatile: PostgreSQL stores it once and rewrites no row.
    op.execute(
        "ALTER TABLE messages ADD COLUMN created_at timestamptz NOT NULL DEFAULT now(), "
        "ADD COLUMN steps jsonb"
    )
    op.execute("ALTER TABLE users ADD COLUMN display_name text")
    op.execute("ALTER TABLE feedback ADD UNIQUE (tenant_id, user_id, message_id)")
    # shortcut: plain CREATE INDEX blocks writes until commit; use CONCURRENTLY once a live
    # environment holds enough rows for that to matter.
    op.execute(
        "CREATE INDEX messages_conversation_idx ON messages (tenant_id, conversation_id, id)"
    )
    op.execute("CREATE INDEX messages_turn_idx ON messages (tenant_id, turn_id)")
    op.execute(
        "CREATE INDEX conversations_list_idx ON conversations (tenant_id, user_id, updated_at, id) "
        "WHERE deleted_at IS NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX conversations_list_idx")
    op.execute("DROP INDEX messages_turn_idx")
    op.execute("DROP INDEX messages_conversation_idx")
    op.execute("ALTER TABLE feedback DROP CONSTRAINT feedback_tenant_id_user_id_message_id_key")
    op.execute("ALTER TABLE users DROP COLUMN display_name")
    op.execute("ALTER TABLE messages DROP COLUMN steps, DROP COLUMN created_at")
    op.execute("ALTER TABLE conversations DROP COLUMN deleted_at")
