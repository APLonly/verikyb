"""Policy search: hybrid retrieval over the policy passages in Postgres, filtered by jurisdiction
and, when asked, limited to one document.

The corpus (config/policy_corpus.yaml) is synced to `policy_chunks` on a process's first search,
not at startup: a passage new or changed since it was embedded (or embedded by another model) is
embedded now, and a corpus passage no longer in the corpus is removed. Passages already there are
not embedded again, so a restart costs nothing, and every process shares them. Passages an admin
uploaded (origin "library") are never touched by the sync. If the models cannot be loaded, or the
database cannot be reached, the search raises `PolicySearchUnavailableError`, which callers handle
by citing no guidance and saying so.
"""

import asyncio
from typing import Protocol

from sqlalchemy import Engine, delete, select, text, true
from sqlalchemy.dialects.postgresql import insert

from verikyb.db.schema import policy_chunks
from verikyb.models import DomainModel
from verikyb.rag.corpus import PolicyChunk
from verikyb.rag.hybrid import Encoders, check_dimensions, fused, reranked, text_hash, vector_literal

INTERNATIONAL = "international"  # a document that applies in every jurisdiction
CORPUS = "corpus"


class PolicySearchUnavailableError(Exception):
    """The search models or the database could not be used; the next search tries again."""


class PolicyHit(DomainModel):
    chunk: PolicyChunk
    score: float  # cross-encoder relevance; only the order matters


class PolicySearch(Protocol):
    async def search(self, query: str, jurisdiction: str, limit: int = 3, document_id: str | None = None) -> list[PolicyHit]: ...


class PolicyIndex:
    def __init__(self, chunks: list[PolicyChunk], encoders: Encoders, engine: Engine) -> None:
        check_dimensions(encoders)
        self._chunks = chunks
        self._encoders = encoders
        self._engine = engine
        self._lock = asyncio.Lock()
        self._synced = False

    async def search(self, query: str, jurisdiction: str, limit: int = 3, document_id: str | None = None) -> list[PolicyHit]:
        """The `limit` passages most relevant to `query` among the documents for `jurisdiction`
        (and international ones), best first; only from `document_id` when given."""
        if not query.strip() or limit < 1:
            return []
        try:
            async with self._lock:  # two first searches must not sync the corpus twice
                if not self._synced:
                    await asyncio.to_thread(self.sync)
                    self._synced = True
            return await asyncio.to_thread(self._search, query, jurisdiction, limit, document_id)
        except Exception as error:  # a model download or load failed, or the database: any library's error
            raise PolicySearchUnavailableError(f"policy search unavailable ({type(error).__name__}: {error})") from error

    def sync(self) -> int:
        """Brings the corpus's passages in the table up to date; returns how many were embedded."""
        model = self._encoders.model_id
        with self._engine.connect() as connection:
            stored = {row.chunk_id: (row.text_hash, row.model) for row in connection.execute(select(policy_chunks.c.chunk_id, policy_chunks.c.text_hash, policy_chunks.c.model).where(policy_chunks.c.origin == CORPUS))}
        todo = [chunk for chunk in self._chunks if stored.get(chunk.chunk_id) != (text_hash(chunk.text), model)]
        vectors = self._encoders.dense([chunk.text for chunk in todo]) if todo else []
        with self._engine.begin() as connection:
            for chunk, vector in zip(todo, vectors, strict=True):
                row = {"chunk_id": chunk.chunk_id, "document_id": chunk.document_id, "title": chunk.title, "jurisdictions": chunk.jurisdictions, "page": chunk.page, "text": chunk.text, "origin": CORPUS, "text_hash": text_hash(chunk.text), "model": model}
                statement = insert(policy_chunks).values(**row, embedding=text("CAST(:vector AS vector)").bindparams(vector=vector_literal(vector)))
                connection.execute(statement.on_conflict_do_update(index_elements=[policy_chunks.c.chunk_id], set_={**row, "embedding": statement.excluded.embedding}))
            current = [chunk.chunk_id for chunk in self._chunks]
            connection.execute(delete(policy_chunks).where(policy_chunks.c.origin == CORPUS, policy_chunks.c.chunk_id.not_in(current) if current else true()))  # an empty corpus keeps none
        return len(todo)

    def _search(self, query: str, jurisdiction: str, limit: int, document_id: str | None) -> list[PolicyHit]:
        where = "jurisdictions && CAST(:jurisdictions AS text[])" + (" AND document_id = :document" if document_id is not None else "")
        params = {"jurisdictions": [jurisdiction, INTERNATIONAL], "document": document_id}
        vector = self._encoders.dense_query(query)
        with self._engine.begin() as connection:  # a transaction: the scan setting is local to it
            keys = fused(connection, table="policy_chunks", key="chunk_id", where=where, params=params, query=query, vector=vector)
            rows = connection.execute(select(policy_chunks.c.chunk_id, policy_chunks.c.document_id, policy_chunks.c.title, policy_chunks.c.jurisdictions, policy_chunks.c.page, policy_chunks.c.text).where(policy_chunks.c.chunk_id.in_(keys))).all() if keys else []
        return [PolicyHit(chunk=PolicyChunk(chunk_id=row.chunk_id, document_id=row.document_id, title=row.title, jurisdictions=list(row.jurisdictions), page=row.page, text=row.text), score=score) for row, score in reranked(self._encoders, query, rows, keys, "chunk_id", limit)]
