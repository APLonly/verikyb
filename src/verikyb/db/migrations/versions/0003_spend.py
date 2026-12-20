"""Every model call, and the prices that turn its tokens into dollars.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "llm_calls",
        sa.Column("seq", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_id", sa.String(16)),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("purpose", sa.String(16), nullable=False),
        sa.Column("task", sa.String(16), nullable=False),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("input_tokens", sa.Integer),
        sa.Column("output_tokens", sa.Integer),
        sa.Column("provider_cost_usd", sa.Numeric(14, 6)),
        sa.Column("streamed", sa.Boolean, nullable=False),
        sa.Column("seconds", sa.Float, nullable=False),
    )
    op.create_index("llm_calls_by_time", "llm_calls", ["at"])
    op.create_index("llm_calls_by_user", "llm_calls", ["user_id", "at"])
    op.create_index("llm_calls_by_request", "llm_calls", ["request_id"])

    op.create_table(
        "model_prices",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("input_usd_per_million", sa.Numeric(12, 6), nullable=False),
        sa.Column("output_usd_per_million", sa.Numeric(12, 6), nullable=False),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("set_by", sa.String(64), nullable=False),
        sa.Column("set_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("input_usd_per_million >= 0 AND output_usd_per_million >= 0", name="model_prices_not_negative"),
        sa.UniqueConstraint("model", "effective_from", name="model_prices_one_per_moment"),
    )
    op.create_index("model_prices_by_model", "model_prices", ["model", "effective_from"])


def downgrade() -> None:
    op.drop_table("model_prices")
    op.drop_table("llm_calls")
