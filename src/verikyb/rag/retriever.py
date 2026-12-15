"""Policy search: hybrid retrieval over the policy corpus, filtered by jurisdiction and, when asked,
limited to one document.

The index is built on the first search, not at startup: embedding the corpus takes seconds, and
the first search may download the models. If they cannot be loaded, the search raises
`PolicySearchUnavailableError`, which callers handle by citing no guidance and saying so.
"""

import asyncio
from typing import Protocol

from qdrant_client import models

from verikyb.models import DomainModel
from verikyb.rag.corpus import PolicyChunk
from verikyb.rag.hybrid import Encoders, HybridIndex

INTERNATIONAL = "international"  # a document that applies in every jurisdiction


class PolicySearchUnavailableError(Exception):
    """The search models could not be loaded or run; the next search tries again."""


class PolicyHit(DomainModel):
    chunk: PolicyChunk
    score: float  # cross-encoder relevance; only the order matters


class PolicySearch(Protocol):
    async def search(self, query: str, jurisdiction: str, limit: int = 3, document_id: str | None = None) -> list[PolicyHit]: ...


class PolicyIndex:
    def __init__(self, chunks: list[PolicyChunk], encoders: Encoders) -> None:
        self._chunks = chunks
        self._encoders = encoders
        self._lock = asyncio.Lock()
        self._index: HybridIndex | None = None

    async def search(self, query: str, jurisdiction: str, limit: int = 3, document_id: str | None = None) -> list[PolicyHit]:
        """The `limit` passages most relevant to `query` among the documents for `jurisdiction`
        (and international ones), best first; only from `document_id` when given."""
        conditions: list[models.Condition] = [models.FieldCondition(key="jurisdictions", match=models.MatchAny(any=[jurisdiction, INTERNATIONAL]))]
        if document_id is not None:
            conditions.append(models.FieldCondition(key="document_id", match=models.MatchValue(value=document_id)))
        try:
            async with self._lock:  # two first searches must not build the index twice
                if self._index is None:
                    self._index = await asyncio.to_thread(self._build)
                index = self._index
            found = await asyncio.to_thread(index.search, query, conditions, limit)
        except Exception as error:  # a model download or load failed: any library's error
            raise PolicySearchUnavailableError(f"policy search unavailable ({type(error).__name__}: {error})") from error
        return [PolicyHit(chunk=self._chunks[payload["chunk"]], score=score) for payload, score in found]

    def _build(self) -> HybridIndex:
        index = HybridIndex(self._encoders, "policy")
        index.add([(number, chunk.text, {"chunk": number, "jurisdictions": chunk.jurisdictions, "document_id": chunk.document_id}) for number, chunk in enumerate(self._chunks)])
        return index
