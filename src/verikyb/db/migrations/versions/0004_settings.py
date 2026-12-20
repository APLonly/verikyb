"""Settings an admin changes in the console, each change kept.

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "settings",
        sa.Column("seq", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("value", JSONB, nullable=False),
        sa.Column("set_by", sa.String(64), nullable=False),
        sa.Column("set_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("settings_by_key", "settings", ["key", "seq"])
    # Append-only: a setting's value is its newest row, and the rows before are its history.
    op.execute("""
        CREATE FUNCTION settings_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'settings are append-only: add a row to change one'; END $$
    """)
    op.execute("CREATE TRIGGER settings_no_update_or_delete BEFORE UPDATE OR DELETE ON settings FOR EACH ROW EXECUTE FUNCTION settings_append_only()")


def downgrade() -> None:
    op.execute("DROP TRIGGER settings_no_update_or_delete ON settings")
    op.execute("DROP FUNCTION settings_append_only()")
    op.drop_table("settings")
