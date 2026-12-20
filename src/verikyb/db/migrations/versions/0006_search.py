"""Search in Postgres: the policy passages and the chat's evidence, each with its embedding
(pgvector) and its words (full-text search).

Needs pgvector 0.8 or later on the server (Supabase has it; a local server needs it built once:
see the README).

Revision ID: 0006
Revises: 0005
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

DIMENSIONS = 384  # BAAI/bge-small-en-v1.5


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute(f"""
        CREATE TABLE policy_chunks (
            chunk_id varchar(300) PRIMARY KEY,
            document_id varchar(200) NOT NULL,
            title text NOT NULL,
            jurisdictions text[] NOT NULL,
            page integer,
            text text NOT NULL,
            origin varchar(16) NOT NULL,
            text_hash char(64) NOT NULL,
            model varchar(200) NOT NULL,
            embedding vector({DIMENSIONS}) NOT NULL,
            tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
            CONSTRAINT policy_chunks_known_origin CHECK (origin IN ('corpus', 'library'))
        )
    """)
    op.execute("CREATE INDEX policy_chunks_embedding ON policy_chunks USING hnsw (embedding vector_cosine_ops)")
    op.execute("CREATE INDEX policy_chunks_words ON policy_chunks USING gin (tsv)")
    op.execute("CREATE INDEX policy_chunks_by_document ON policy_chunks (document_id)")
    op.execute(f"""
        CREATE TABLE evidence_vectors (
            request_id varchar(16) NOT NULL,
            evidence_id varchar(300) NOT NULL,
            text text NOT NULL,
            text_hash char(64) NOT NULL,
            model varchar(200) NOT NULL,
            embedding vector({DIMENSIONS}) NOT NULL,
            tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
            PRIMARY KEY (request_id, evidence_id)
        )
    """)
    op.execute("CREATE INDEX evidence_vectors_words ON evidence_vectors USING gin (tsv)")


def downgrade() -> None:
    op.execute("DROP TABLE evidence_vectors")
    op.execute("DROP TABLE policy_chunks")
