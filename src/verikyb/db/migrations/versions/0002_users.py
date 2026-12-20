"""Users and the record of what was done to their accounts.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("username", sa.String(64), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("full_name", sa.String(200), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("active", sa.Boolean, nullable=False),
        sa.Column("is_demo", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("password_hash", sa.Text),
        sa.Column("must_change_password", sa.Boolean, nullable=False),
        sa.Column("password_expires_at", sa.DateTime(timezone=True)),
        sa.Column("password_changed_at", sa.DateTime(timezone=True)),
        sa.Column("failed_logins", sa.Integer, nullable=False, server_default="0"),
        sa.Column("locked_until", sa.DateTime(timezone=True)),
        sa.Column("auth_version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("last_login_at", sa.DateTime(timezone=True)),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("role IN ('analyst', 'reviewer', 'admin')", name="users_known_role"),
    )
    # Unique whatever the case: "Asha" and "asha" are one person. A deleted user's name stays
    # taken, so the audit trail never points at two people.
    op.create_index("users_username", "users", [sa.text("lower(username)")], unique=True)
    op.create_index("users_email", "users", [sa.text("lower(email)")], unique=True, postgresql_where=sa.text("deleted_at IS NULL"))

    op.create_table(
        "account_events",
        sa.Column("seq", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(64), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("username", sa.String(64), nullable=False),
        sa.Column("details", JSONB, nullable=False),
    )
    op.create_index("account_events_by_user", "account_events", ["username", "seq"])
    op.execute("""
        CREATE FUNCTION account_events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'account events are append-only'; END $$
    """)
    op.execute("CREATE TRIGGER account_events_no_update_or_delete BEFORE UPDATE OR DELETE ON account_events FOR EACH ROW EXECUTE FUNCTION account_events_append_only()")


def downgrade() -> None:
    op.execute("DROP TRIGGER account_events_no_update_or_delete ON account_events")
    op.execute("DROP FUNCTION account_events_append_only()")
    op.drop_table("account_events")
    op.drop_table("users")
