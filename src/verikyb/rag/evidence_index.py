"""The chat's evidence search: every request's evidence in Postgres (evidence_vectors), searched
only within a scope, the records of one request that a model may read.

A row is one evidence record: its text is the evidence ID, the source and the excerpt (the ID's
words, such as "owners" or "officers", help keyword search), keyed by the request and the evidence
ID. A search is filtered to the scope's request and to the scope's evidence IDs, so nothing outside
it can come back, also when another request about the same company holds records with the
same IDs. Records are embedded the first time a search needs them, and again only if their text
(or the model) changes; the embeddings are kept across restarts and shared by every process.

Every scope of more than one record is ranked, also one within the limit: the order is the answer
(the chat without a model lists the first records as the closest, and the evaluation scores the
ranking), so the scope's own order is never passed off as one. Each comes with the cross-encoder's
score, for whoever must tell a record about the question from the best of a bad lot. A single record
needs no models.
"""

import asyncio
from typing import NamedTuple, Protocol

from sqlalchemy import Engine, select

from verikyb.db.engine import at_once
from verikyb.db.schema import evidence_vectors
from verikyb.models import Evidence
from verikyb.rag.hybrid import Encoders, check_dimensions, fused, reranked, text_hash, upsert


class EvidenceSearchUnavailableError(Exception):
    """The search models or the database could not be used; the next search tries again."""


class Ranked(NamedTuple):
    evidence: Evidence
    score: float  # the cross-encoder's, from about -11 to 10: the higher, the more it is about the question


class EvidenceSearch(Protocol):
    async def search(self, query: str, scope: list[Evidence], limit: int) -> list[Ranked]:
        """The records of `scope`, all from one request, that best answer the query, best first."""
        ...


class EvidenceIndex:
    def __init__(self, encoders: Encoders, engine: Engine) -> None:
        check_dimensions(encoders)
        self._encoders = encoders
        self._engine = engine

    async def search(self, query: str, scope: list[Evidence], limit: int) -> list[Ranked]:
        """At most `limit` records of `scope`, best first. A scope that mixes requests is a bug in
        the caller, and refused: filtering it to one of them would drop the rest unseen."""
        requests = {e.request_id for e in scope}
        if len(requests) > 1:
            raise ValueError(f"a scope is one request's evidence, not {sorted(requests)}")
        scope = list({e.evidence_id: e for e in scope}.values())  # one record per ID, in the scope's order
        if limit < 1 or not scope:
            return []
        if len(scope) == 1:
            return [Ranked(scope[0], 0.0)]
        try:
            return await asyncio.to_thread(self._search, query, scope, limit)
        except Exception as error:  # a model download or load failed, or the database: any library's error
            raise EvidenceSearchUnavailableError(f"evidence search unavailable ({type(error).__name__}: {error})") from error

    def _search(self, query: str, scope: list[Evidence], limit: int) -> list[Ranked]:
        request_id, model = scope[0].request_id, self._encoders.model_id
        by_id = {e.evidence_id: e for e in scope}
        texts = {e.evidence_id: _text(e) for e in scope}
        with at_once(self._engine) as connection:
            stored = {row.evidence_id: (row.text_hash, row.model) for row in connection.execute(select(evidence_vectors.c.evidence_id, evidence_vectors.c.text_hash, evidence_vectors.c.model).where(evidence_vectors.c.request_id == request_id, evidence_vectors.c.evidence_id.in_(list(by_id))))}
        changed = [evidence_id for evidence_id, value in texts.items() if stored.get(evidence_id) != (text_hash(value), model)]
        if changed:  # embedded before anything is written: a failure embeds them again next time
            vectors = self._encoders.dense([texts[evidence_id] for evidence_id in changed])
            with self._engine.begin() as connection:
                rows = [{"request_id": request_id, "evidence_id": i, "text": texts[i], "text_hash": text_hash(texts[i]), "model": model} for i in changed]
                upsert(connection, evidence_vectors, ("request_id", "evidence_id"), rows, vectors)
        if not query.strip():
            return []
        vector = self._encoders.dense_query(query)
        with self._engine.begin() as connection:
            keys = fused(connection, table="evidence_vectors", key="evidence_id", where="request_id = :request AND evidence_id = ANY(:ids)", params={"request": request_id, "ids": list(by_id)}, query=query, vector=vector)
        records = [Record(key, texts[key]) for key in keys]
        return [Ranked(by_id[record.evidence_id], score) for record, score in reranked(self._encoders, query, records, keys, "evidence_id", limit)]


class Record(NamedTuple):
    evidence_id: str
    text: str


def _text(evidence: Evidence) -> str:
    return f"{evidence.evidence_id} ({evidence.source}): {evidence.excerpt}"
