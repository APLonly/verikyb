"""Hybrid retrieval in Postgres: dense and keyword search fused, then reranked.

Dense vectors (bge-small, in pgvector) find paraphrases; Postgres full-text search finds the exact
terms, such as "PSC" or "GSTIN". The query's words are joined with OR, as BM25 would score them,
not AND, which would find nothing for most questions. Reciprocal rank fusion merges the two ranked
lists without weights to tune, and a cross-encoder reranks the fused shortlist.

The rows and their embeddings live in Postgres (policy_chunks, evidence_vectors), so the index is
built once and shared by every process, rather than rebuilt in each. The models sit behind
`Encoders`, so tests run the real SQL, fusion and filtering offline with small fake encoders.
"""

import hashlib
from collections.abc import Sequence
from functools import cached_property
from pathlib import Path
from typing import Any, Protocol

from fastembed import TextEmbedding
from sqlalchemy import Connection, Table, text
from sqlalchemy.dialects.postgresql import insert

from verikyb.db.schema import EMBEDDING_DIMENSIONS
from verikyb.rag.reranker import Reranker

DENSE_MODEL, DENSE_SIZE = "BAAI/bge-small-en-v1.5", EMBEDDING_DIMENSIONS
SHORTLIST = 12  # per retriever, before fusion and reranking
RRF_K = 60  # reciprocal rank fusion's constant: 1 / (60 + rank)


class Encoders(Protocol):
    """The models a hybrid search needs. Each call blocks while a model runs."""

    model_id: str  # names the dense model: an embedding made by another is made again
    dense_size: int

    def dense(self, texts: list[str]) -> list[list[float]]: ...

    def dense_query(self, query: str) -> list[float]: ...

    def rerank(self, query: str, passages: list[str]) -> list[float]:
        """One relevance score per passage, in the passages' order."""
        ...


class FastEmbedEncoders:
    """The CPU models, each downloaded into `models_dir` and loaded on first use, then shared by
    every search."""

    model_id = DENSE_MODEL
    dense_size = DENSE_SIZE

    def __init__(self, models_dir: Path) -> None:
        self._models_dir = models_dir

    def dense(self, texts: list[str]) -> list[list[float]]:
        return [vector.tolist() for vector in self._dense.embed(texts)]

    def dense_query(self, query: str) -> list[float]:
        vector: list[float] = next(iter(self._dense.query_embed(query))).tolist()
        return vector

    def rerank(self, query: str, passages: list[str]) -> list[float]:
        return self._reranker.scores(query, passages)

    @cached_property
    def _dense(self) -> TextEmbedding:
        return TextEmbedding(DENSE_MODEL, cache_dir=str(self._models_dir))

    @cached_property
    def _reranker(self) -> Reranker:
        return Reranker(self._models_dir)


def check_dimensions(encoders: Encoders) -> None:
    """The table's vectors have a fixed size: a model of another fails here, plainly, not at the
    first insert."""
    if encoders.dense_size != EMBEDDING_DIMENSIONS:
        raise ValueError(f"the dense model gives {encoders.dense_size} dimensions; the search tables hold {EMBEDDING_DIMENSIONS}")


def text_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def vector_literal(vector: Sequence[float]) -> str:
    """A vector as pgvector reads it: "[0.1,0.2,...]"."""
    return "[" + ",".join(repr(float(value)) for value in vector) + "]"


def upsert(connection: Connection, table: Table, keys: Sequence[str], rows: Sequence[dict[str, Any]], vectors: Sequence[Sequence[float]]) -> None:
    """Stores the rows with their vectors, each over the one with its keys, all in one go: a
    statement each would be a round trip each."""
    if not rows:
        return
    statement = insert(table).values(embedding=text("CAST(:vector AS vector)"))
    replaced = {name: statement.excluded[name] for name in (*rows[0], "embedding") if name not in keys}
    connection.execute(statement.on_conflict_do_update(index_elements=[table.c[key] for key in keys], set_=replaced), [{**row, "vector": vector_literal(vector)} for row, vector in zip(rows, vectors, strict=True)])


def fused(connection: Connection, *, table: str, key: str, where: str, params: dict[str, Any], query: str, vector: Sequence[float], shortlist: int = SHORTLIST) -> list[str]:
    """The keys of the rows meeting `where` that best match the query, best first: the `shortlist`
    nearest by meaning and the `shortlist` best by words, fused by reciprocal rank.

    `table`, `key` and `where` come from this code, never from a request; every value is a bound
    parameter. The nearest rows come from pgvector's index; with a filter, its iterative scan keeps
    looking until it has enough rows that pass (pgvector 0.8), rather than returning too few."""
    connection.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
    statement = text(f"""
        WITH nearest AS (
            SELECT key, row_number() OVER (ORDER BY distance) AS rank FROM (
                SELECT {key} AS key, embedding <=> CAST(:vector AS vector) AS distance FROM {table}
                WHERE {where} ORDER BY distance LIMIT :shortlist
            ) found
        ), worded AS (
            SELECT key, row_number() OVER (ORDER BY score DESC, key) AS rank FROM (
                SELECT {table}.{key} AS key, ts_rank({table}.tsv, words.query) AS score
                FROM {table}, (SELECT nullif(replace(plainto_tsquery('english', :query)::text, '&', '|'), '')::tsquery AS query) words
                WHERE {where} AND words.query IS NOT NULL AND {table}.tsv @@ words.query
                ORDER BY score DESC, key LIMIT :shortlist
            ) found
        )
        SELECT key, sum(1.0 / (:rrf_k + rank)) AS score FROM (SELECT * FROM nearest UNION ALL SELECT * FROM worded) ranked
        GROUP BY key ORDER BY score DESC, key LIMIT :shortlist
    """)
    rows = connection.execute(statement, params | {"vector": vector_literal(vector), "query": query, "shortlist": shortlist, "rrf_k": RRF_K})
    return [row.key for row in rows]


def reranked(encoders: Encoders, query: str, rows: Sequence[Any], keys: list[str], key: str, limit: int) -> list[tuple[Any, float]]:
    """The rows (each with a `text`) in the cross-encoder's order, best first, with its scores.
    The rows are put back in the fused order first (a query by key returns them in any order), so
    passages the cross-encoder scores alike keep the order fusion gave them."""
    if not rows:
        return []
    position = {value: number for number, value in enumerate(keys)}
    ordered = sorted(rows, key=lambda row: position[getattr(row, key)])
    scores = encoders.rerank(query, [row.text for row in ordered])
    return sorted(zip(ordered, scores, strict=True), key=lambda pair: pair[1], reverse=True)[:limit]
