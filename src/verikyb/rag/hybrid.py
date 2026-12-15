"""Hybrid retrieval in Qdrant: dense and keyword search fused, then reranked.

Dense vectors (bge-small) find paraphrases; BM25 sparse vectors find exact terms such as "PSC"
or "GSTIN". Reciprocal rank fusion merges the two ranked lists without weights to tune, and a
cross-encoder reranks the fused shortlist. The index lives in memory; a Qdrant server would take
the same calls. The models sit behind `Encoders`, so tests run the real fusion and filtering
offline with small fake encoders.
"""

from collections.abc import Sequence
from functools import cached_property
from pathlib import Path
from typing import Any, Protocol

from fastembed import SparseEmbedding, SparseTextEmbedding, TextEmbedding
from qdrant_client import QdrantClient, models

from verikyb.rag.reranker import Reranker

DENSE_MODEL, DENSE_SIZE = "BAAI/bge-small-en-v1.5", 384
SPARSE_MODEL = "Qdrant/bm25"
SHORTLIST = 12  # per retriever, before fusion and reranking


class Encoders(Protocol):
    """The three models a hybrid index needs. Each call blocks while a model runs."""

    dense_size: int

    def dense(self, texts: list[str]) -> list[list[float]]: ...

    def dense_query(self, query: str) -> list[float]: ...

    def sparse(self, texts: list[str]) -> list[models.SparseVector]: ...

    def sparse_query(self, query: str) -> models.SparseVector: ...

    def rerank(self, query: str, passages: list[str]) -> list[float]:
        """One relevance score per passage, in the passages' order."""
        ...


class FastEmbedEncoders:
    """The CPU models, each downloaded into `models_dir` and loaded on first use, then shared by
    every index."""

    dense_size = DENSE_SIZE

    def __init__(self, models_dir: Path) -> None:
        self._models_dir = models_dir

    def dense(self, texts: list[str]) -> list[list[float]]:
        return [vector.tolist() for vector in self._dense.embed(texts)]

    def dense_query(self, query: str) -> list[float]:
        vector: list[float] = next(iter(self._dense.query_embed(query))).tolist()
        return vector

    def sparse(self, texts: list[str]) -> list[models.SparseVector]:
        return [_sparse(embedding) for embedding in self._sparse.embed(texts)]

    def sparse_query(self, query: str) -> models.SparseVector:
        return _sparse(next(iter(self._sparse.query_embed(query))))

    def rerank(self, query: str, passages: list[str]) -> list[float]:
        return self._reranker.scores(query, passages)

    @cached_property
    def _dense(self) -> TextEmbedding:
        return TextEmbedding(DENSE_MODEL, cache_dir=str(self._models_dir))

    @cached_property
    def _sparse(self) -> SparseTextEmbedding:
        return SparseTextEmbedding(SPARSE_MODEL, cache_dir=str(self._models_dir))

    @cached_property
    def _reranker(self) -> Reranker:
        return Reranker(self._models_dir)


class HybridIndex:
    """One collection: a dense and a BM25 vector per text, and a payload to filter on.

    The calls block while the models run, so async callers run them in a thread.
    """

    def __init__(self, encoders: Encoders, collection: str) -> None:
        self._encoders = encoders
        self._collection = collection
        self._client = QdrantClient(":memory:")
        self._client.create_collection(
            collection,
            vectors_config={"dense": models.VectorParams(size=encoders.dense_size, distance=models.Distance.COSINE)},
            sparse_vectors_config={"bm25": models.SparseVectorParams(modifier=models.Modifier.IDF)},
        )

    def add(self, items: Sequence[tuple[int | str, str, dict[str, Any]]]) -> None:
        """Adds or replaces (point ID, text, payload) items; the text is kept for reranking."""
        if not items:
            return
        texts = [text for _, text, _ in items]
        dense, sparse = self._encoders.dense(texts), self._encoders.sparse(texts)
        self._client.upsert(
            self._collection,
            [models.PointStruct(id=point_id, vector={"dense": dense_vector, "bm25": sparse_vector}, payload={**payload, "text": text}) for (point_id, text, payload), dense_vector, sparse_vector in zip(items, dense, sparse, strict=True)],
        )

    def search(self, query: str, conditions: list[models.Condition], limit: int) -> list[tuple[dict[str, Any], float]]:
        """The payloads of the best matches among points meeting every condition, best first,
        with their reranker scores."""
        if not query.strip() or limit < 1:
            return []
        shortlist = max(SHORTLIST, limit)
        fused = self._client.query_points(
            self._collection,
            prefetch=[
                models.Prefetch(query=self._encoders.dense_query(query), using="dense", limit=shortlist),
                models.Prefetch(query=self._encoders.sparse_query(query), using="bm25", limit=shortlist),
            ],
            query=models.FusionQuery(fusion=models.Fusion.RRF),
            query_filter=models.Filter(must=conditions) if conditions else None,
            limit=shortlist,
        ).points
        payloads = [point.payload or {} for point in fused]
        if not payloads:
            return []
        scores = self._encoders.rerank(query, [payload["text"] for payload in payloads])
        ranked = sorted(zip(payloads, scores, strict=True), key=lambda pair: pair[1], reverse=True)
        return ranked[:limit]


def _sparse(embedding: SparseEmbedding) -> models.SparseVector:
    return models.SparseVector(indices=embedding.indices.tolist(), values=embedding.values.tolist())
