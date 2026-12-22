"""The tables, as the code queries them. Migrations (db/migrations) create and change them; a test
checks the two agree, so a column added to one and not the other fails before it reaches a server."""

from typing import Any

from sqlalchemy import CHAR, BigInteger, Boolean, CheckConstraint, Column, Computed, DateTime, Float, Identity, Index, Integer, MetaData, Numeric, String, Table, Text, UniqueConstraint, false, text
from sqlalchemy.dialects.postgresql import ARRAY, BYTEA, JSONB, TSVECTOR
from sqlalchemy.types import UserDefinedType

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

# The people who sign in. A deleted user keeps their row (and their name): the audit trail names
# them. `auth_version` goes up whenever a session should end (a new password, deactivation, a new
# role), and every session carries the version it began with.
users = Table(
    "users",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("username", String(64), nullable=False),
    Column("email", String(254), nullable=False),
    Column("full_name", String(200), nullable=False),
    Column("role", String(16), nullable=False),
    Column("active", Boolean, nullable=False),
    Column("is_demo", Boolean, nullable=False, server_default=false()),
    Column("password_hash", Text),
    Column("must_change_password", Boolean, nullable=False),
    Column("password_expires_at", DateTime(timezone=True)),
    Column("password_changed_at", DateTime(timezone=True)),
    Column("failed_logins", Integer, nullable=False, server_default="0"),
    Column("locked_until", DateTime(timezone=True)),
    Column("auth_version", Integer, nullable=False, server_default="1"),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("created_by", String(64), nullable=False),
    Column("last_login_at", DateTime(timezone=True)),
    Column("deleted_at", DateTime(timezone=True)),
    CheckConstraint("role IN ('analyst', 'reviewer', 'admin')", name="users_known_role"),
    Index("users_username", text("lower(username)"), unique=True),
    Index("users_email", text("lower(email)"), unique=True, postgresql_where=text("deleted_at IS NULL")),
)

# Append-only, like the audit log: who created, changed, deactivated or deleted an account, and
# every sign-in, successful or not.
account_events = Table(
    "account_events",
    metadata,
    Column("seq", BigInteger, Identity(always=True), primary_key=True),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("actor", String(64), nullable=False),
    Column("action", String(64), nullable=False),
    Column("username", String(64), nullable=False),
    Column("details", JSONB, nullable=False),
    Index("account_events_by_user", "username", "seq"),
)

# Every model call: who it was for, what it used, and the provider's own cost when it reports one.
# Dollars for the rest come from `model_prices` when the spend is read (observability/spend.py).
llm_calls = Table(
    "llm_calls",
    metadata,
    Column("seq", BigInteger, Identity(always=True), primary_key=True),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("request_id", String(16)),
    Column("user_id", String(64), nullable=False),
    Column("purpose", String(16), nullable=False),
    Column("task", String(16), nullable=False),
    Column("model", String(200), nullable=False),
    Column("input_tokens", Integer),
    Column("output_tokens", Integer),
    Column("provider_cost_usd", Numeric(14, 6)),
    Column("streamed", Boolean, nullable=False),
    Column("seconds", Float, nullable=False),
    Column("error", Text),  # why no model answered: such a call cost nothing
    Index("llm_calls_by_time", "at"),
    Index("llm_calls_by_user", "user_id", "at"),
    Index("llm_calls_by_request", "request_id"),
)

# What a model costs, from a moment on: a new price is a new row, so past calls keep the price they
# were made at. Set by an admin, from the provider's price list.
model_prices = Table(
    "model_prices",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("model", String(200), nullable=False),
    Column("input_usd_per_million", Numeric(12, 6), nullable=False),
    Column("output_usd_per_million", Numeric(12, 6), nullable=False),
    Column("effective_from", DateTime(timezone=True), nullable=False),
    Column("set_by", String(64), nullable=False),
    Column("set_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("input_usd_per_million >= 0 AND output_usd_per_million >= 0", name="model_prices_not_negative"),
    UniqueConstraint("model", "effective_from", name="model_prices_one_per_moment"),
    Index("model_prices_by_model", "model", "effective_from"),
)

# Settings an admin changes in the console. Append-only: a setting's value is its newest row, and
# the rows before it are who changed it, when, and from what.
settings = Table(
    "settings",
    metadata,
    Column("seq", BigInteger, Identity(always=True), primary_key=True),
    Column("key", String(64), nullable=False),
    Column("value", JSONB, nullable=False),
    Column("set_by", String(64), nullable=False),
    Column("set_at", DateTime(timezone=True), nullable=False),
    Index("settings_by_key", "key", "seq"),
)

# One row per request, as it stands: what the admin's reports count. Written whenever a request
# changes (overview.py); the cases themselves stay in the checkpoints, this is only their summary.
request_summaries = Table(
    "request_summaries",
    metadata,
    Column("request_id", String(16), primary_key=True),
    Column("customer_name", String(200), nullable=False),
    Column("company_number", String(30)),
    Column("jurisdiction", String(2), nullable=False),
    Column("created_by", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("status", String(32), nullable=False),
    Column("suggested_risk", String(16)),
    Column("decided_risk", String(16)),
    Column("outcome", String(32)),
    Column("overridden", Boolean, nullable=False),
    Column("override_reason", Text),
    Column("decided_by", String(64)),
    Column("second_reviewer", String(64)),
    Column("submitted_at", DateTime(timezone=True)),
    Column("sent_back", Integer, nullable=False),
    Column("flags", Integer, nullable=False),
    Column("open_flags", Integer, nullable=False),
    Column("failed_step", String(64)),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("request", JSONB),  # the request as it is now; empty while a run is changing it
    Column("portfolio", JSONB),  # what the portfolio measures compare (finance/concentration.py)
    Index("request_summaries_by_created", "created_at"),
)

# Append-only: what admins took out of the system (a report's rows, every chat message), by whom.
admin_events = Table(
    "admin_events",
    metadata,
    Column("seq", BigInteger, Identity(always=True), primary_key=True),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("actor", String(64), nullable=False),
    Column("action", String(64), nullable=False),
    Column("details", JSONB, nullable=False),
)


class Vector(UserDefinedType[list[float]]):
    """pgvector's `vector(n)`. Embeddings are written and compared in SQL (rag/hybrid.py), as text
    cast to vector, so no Python-side conversion is needed."""

    cache_ok = True

    def __init__(self, dimensions: int) -> None:
        self.dimensions = dimensions

    def get_col_spec(self, **kwargs: Any) -> str:
        return f"vector({self.dimensions})"


EMBEDDING_DIMENSIONS = 384  # BAAI/bge-small-en-v1.5

# The policy passages search finds, with their embedding and their words. `origin` says who keeps
# them: "corpus" (config/policy_corpus.yaml, synced by the code) or "library" (uploaded by admins).
policy_chunks = Table(
    "policy_chunks",
    metadata,
    Column("chunk_id", String(300), primary_key=True),
    Column("document_id", String(200), nullable=False),
    Column("title", Text, nullable=False),
    Column("jurisdictions", ARRAY(Text), nullable=False),
    Column("page", Integer),
    Column("text", Text, nullable=False),
    Column("origin", String(16), nullable=False),
    Column("text_hash", CHAR(64), nullable=False),
    Column("model", String(200), nullable=False),
    Column("embedding", Vector(EMBEDDING_DIMENSIONS), nullable=False),
    Column("tsv", TSVECTOR, Computed("to_tsvector('english'::regconfig, text)", persisted=True)),
    CheckConstraint("origin IN ('corpus', 'library')", name="policy_chunks_known_origin"),
    Index("policy_chunks_embedding", "embedding", postgresql_using="hnsw", postgresql_ops={"embedding": "vector_cosine_ops"}),
    Index("policy_chunks_words", "tsv", postgresql_using="gin"),
    Index("policy_chunks_by_document", "document_id"),
)

# The chat's evidence, embedded the first time a search needs a record and again only if its text
# (or the model) changes: kept across restarts and shared by every process.
evidence_vectors = Table(
    "evidence_vectors",
    metadata,
    Column("request_id", String(16), primary_key=True),
    Column("evidence_id", String(300), primary_key=True),
    Column("text", Text, nullable=False),
    Column("text_hash", CHAR(64), nullable=False),
    Column("model", String(200), nullable=False),
    Column("embedding", Vector(EMBEDDING_DIMENSIONS), nullable=False),
    Column("tsv", TSVECTOR, Computed("to_tsvector('english'::regconfig, text)", persisted=True)),
    Index("evidence_vectors_words", "tsv", postgresql_using="gin"),
)

# The shared library: each file an admin uploaded, its bytes, and how its indexing went. Its
# passages are in policy_chunks (origin "library"). A deleted document keeps this row, without
# its bytes, so the record of who uploaded and deleted what stays.
library_documents = Table(
    "library_documents",
    metadata,
    Column("document_id", String(40), primary_key=True),
    Column("title", String(300), nullable=False),
    Column("description", Text, nullable=False),
    Column("filename", String(255), nullable=False),
    Column("content_type", String(100), nullable=False),
    Column("size_bytes", BigInteger, nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("content", BYTEA),
    Column("jurisdictions", ARRAY(Text), nullable=False),
    Column("status", String(16), nullable=False),
    Column("passages", Integer, nullable=False),
    Column("held_back", Integer, nullable=False),
    Column("held_back_example", Text),
    Column("notes", JSONB, nullable=False),
    Column("error", Text),
    Column("model", String(200)),
    Column("uploaded_by", String(64), nullable=False),
    Column("uploaded_at", DateTime(timezone=True), nullable=False),
    Column("indexed_at", DateTime(timezone=True)),
    Column("deleted_by", String(64)),
    Column("deleted_at", DateTime(timezone=True)),
    CheckConstraint("status IN ('indexing', 'indexed', 'failed', 'deleted')", name="library_documents_known_status"),
    Index("library_documents_by_upload", "uploaded_at"),
)
