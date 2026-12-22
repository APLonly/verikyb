"""Fewer round trips, and calls that failed.

- `append_audit_event` appends to the audit log in one call: the lock, the last hash and the insert
  used to take a trip each, on every action. The chain is the same (a test checks it both ways).
- `request_summaries` also keeps the request itself and what the portfolio measures compare, so a
  list of requests is one query, not one per request. Rows from before have neither, and are read
  from the case until they are next written.
- `llm_calls.error`: why no model answered, so the spend page can say why nothing was spent.

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("request_summaries", sa.Column("request", JSONB))
    op.add_column("request_summaries", sa.Column("portfolio", JSONB))
    op.add_column("llm_calls", sa.Column("error", sa.Text))
    # Statements of their own inside the function, not one: each sees what was committed before it
    # began, so the hash is read after the lock is held, never before.
    op.execute("""
        CREATE FUNCTION append_audit_event(new_event_id text, new_request_id text, new_action text, new_at timestamptz, new_event text) RETURNS void
        LANGUAGE plpgsql AS $$
        DECLARE previous text;
        BEGIN
            LOCK TABLE audit_events IN SHARE ROW EXCLUSIVE MODE;
            SELECT hash INTO previous FROM audit_events ORDER BY seq DESC LIMIT 1;
            INSERT INTO audit_events (event_id, request_id, action, at, event, hash)
            VALUES (new_event_id, new_request_id, new_action, new_at, new_event,
                    encode(sha256(convert_to(coalesce(previous, '') || chr(10) || new_event, 'UTF8')), 'hex'));
        END $$
    """)


def downgrade() -> None:
    op.execute("DROP FUNCTION append_audit_event(text, text, text, timestamptz, text)")
    op.drop_column("llm_calls", "error")
    op.drop_column("request_summaries", "portfolio")
    op.drop_column("request_summaries", "request")
