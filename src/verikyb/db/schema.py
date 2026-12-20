"""The tables, as the code queries them. Migrations (db/migrations) create and change them; a test
checks the two agree, so a column added to one and not the other fails before it reaches a server."""

from sqlalchemy import BigInteger, Column, DateTime, Identity, Index, MetaData, String, Table, Text, text
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData()

meta = Table(
    "verikyb_meta",
    metadata,
    Column("key", String(64), primary_key=True),
    Column("value", Text, nullable=False),
)

# Append-only: triggers reject UPDATE and DELETE. `event` is kept as the exact text that was hashed
# (JSONB would reorder its keys), so the hash chain can be checked again at any time.
audit_events = Table(
    "audit_events",
    metadata,
    Column("seq", BigInteger, Identity(always=True), primary_key=True),
    Column("event_id", String(32), nullable=False, unique=True),
    Column("request_id", String(16), nullable=False),
    Column("action", String(64), nullable=False),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("event", Text, nullable=False),
    Column("hash", String(64), nullable=False),
    Index("audit_by_request", "request_id", "seq"),
    Index("one_creation_per_request", "request_id", unique=True, postgresql_where=text("action = 'request_created'")),
)

# Every question and answer, kept for good: the conversation history, and the record QA and any
# later model training read. The columns are what is searched on; `message` is the whole message.
chat_messages = Table(
    "chat_messages",
    metadata,
    Column("seq", BigInteger, Identity(always=True), primary_key=True),
    Column("message_id", String(64), nullable=False, unique=True),
    Column("request_id", String(16), nullable=False),
    Column("workspace", String(32), nullable=False),
    Column("tab", String(32), nullable=False),
    Column("role", String(16), nullable=False),
    Column("user_id", String(64), nullable=False),
    Column("reply_to", String(64)),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("content", Text, nullable=False),
    Column("evidence_ids", JSONB, nullable=False),
    Column("message", JSONB, nullable=False),
    Index("chat_by_thread", "request_id", "workspace", "tab", "seq"),
    Index("chat_by_user", "user_id", "created_at"),
    Index("chat_one_answer", "reply_to", unique=True, postgresql_where=text("reply_to IS NOT NULL")),
)
