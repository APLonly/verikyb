"""One summary row per request, for the admin's reports, and the record of what admins export.

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "request_summaries",
        sa.Column("request_id", sa.String(16), primary_key=True),
        sa.Column("customer_name", sa.String(200), nullable=False),
        sa.Column("company_number", sa.String(30)),
        sa.Column("jurisdiction", sa.String(2), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("suggested_risk", sa.String(16)),
        sa.Column("decided_risk", sa.String(16)),
        sa.Column("outcome", sa.String(32)),
        sa.Column("overridden", sa.Boolean, nullable=False),
        sa.Column("override_reason", sa.Text),
        sa.Column("decided_by", sa.String(64)),
        sa.Column("second_reviewer", sa.String(64)),
        sa.Column("submitted_at", sa.DateTime(timezone=True)),
        sa.Column("sent_back", sa.Integer, nullable=False),
        sa.Column("flags", sa.Integer, nullable=False),
        sa.Column("open_flags", sa.Integer, nullable=False),
        sa.Column("failed_step", sa.String(64)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("request_summaries_by_created", "request_summaries", ["created_at"])

    op.create_table(
        "admin_events",
        sa.Column("seq", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(64), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("details", JSONB, nullable=False),
    )
    op.execute("""
        CREATE FUNCTION admin_events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'admin events are append-only'; END $$
    """)
    op.execute("CREATE TRIGGER admin_events_no_update_or_delete BEFORE UPDATE OR DELETE ON admin_events FOR EACH ROW EXECUTE FUNCTION admin_events_append_only()")


def downgrade() -> None:
    op.execute("DROP TRIGGER admin_events_no_update_or_delete ON admin_events")
    op.execute("DROP FUNCTION admin_events_append_only()")
    op.drop_table("admin_events")
    op.drop_table("request_summaries")
