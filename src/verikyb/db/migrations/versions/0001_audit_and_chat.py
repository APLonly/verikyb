"""The environment marker, the audit log and the chat.

Revision ID: 0001
Revises:
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "verikyb_meta",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value", sa.Text, nullable=False),
    )

    op.create_table(
        "audit_events",
        sa.Column("seq", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("event_id", sa.String(32), nullable=False, unique=True),
        sa.Column("request_id", sa.String(16), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event", sa.Text, nullable=False),
        sa.Column("hash", sa.String(64), nullable=False),
    )
    op.create_index("audit_by_request", "audit_events", ["request_id", "seq"])
    op.create_index("one_creation_per_request", "audit_events", ["request_id"], unique=True, postgresql_where=sa.text("action = 'request_created'"))
    # History cannot be rewritten through the application, not even by a bug: UPDATE and DELETE
    # are refused by the database itself. (TRUNCATE needs the table's owner: keep backups.)
    op.execute("""
        CREATE FUNCTION audit_events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'audit events are append-only'; END $$
    """)
    op.execute("CREATE TRIGGER audit_no_update_or_delete BEFORE UPDATE OR DELETE ON audit_events FOR EACH ROW EXECUTE FUNCTION audit_events_append_only()")

    op.create_table(
        "chat_messages",
        sa.Column("seq", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("message_id", sa.String(64), nullable=False, unique=True),
        sa.Column("request_id", sa.String(16), nullable=False),
        sa.Column("workspace", sa.String(32), nullable=False),
        sa.Column("tab", sa.String(32), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("reply_to", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("evidence_ids", JSONB, nullable=False),
        sa.Column("message", JSONB, nullable=False),
    )
    op.create_index("chat_by_thread", "chat_messages", ["request_id", "workspace", "tab", "seq"])
    op.create_index("chat_by_user", "chat_messages", ["user_id", "created_at"])
    op.create_index("chat_one_answer", "chat_messages", ["reply_to"], unique=True, postgresql_where=sa.text("reply_to IS NOT NULL"))


def downgrade() -> None:
    op.drop_table("chat_messages")
    op.execute("DROP TRIGGER audit_no_update_or_delete ON audit_events")
    op.execute("DROP FUNCTION audit_events_append_only()")
    op.drop_table("audit_events")
    op.drop_table("verikyb_meta")
