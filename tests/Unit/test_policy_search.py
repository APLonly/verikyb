"""Hybrid search and policy search, on real in-memory Qdrant with small fake encoders: the fusion,
filters and reranking run for real, offline, without downloading the models."""

import asyncio
import re
import zlib
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pytest
from qdrant_client import models

from verikyb.rag.chunking import chunk_rules
from verikyb.rag.corpus import PolicyChunk
from verikyb.rag.hybrid import SHORTLIST, HybridIndex
from verikyb.rag.retriever import PolicyIndex, PolicySearchUnavailableError

POLICY = Path(__file__).resolve().parents[2] / "data" / "policies" / "internal_risk_policy.md"
SIZE = 64


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _bucket(word: str, buckets: int) -> int:
    return zlib.crc32(word.encode()) % buckets


class FakeEncoders:
    """Dense: a hashed bag of words, or a fixed vector per text. Sparse: exact words. Rerank: how
    many query words a passage shares, or a given scorer."""

    dense_size = SIZE

    def __init__(self, vectors: dict[str, list[float]] | None = None, scorer: Callable[[str, str], float] | None = None, fail: bool = False) -> None:
        self._vectors = vectors or {}
        self._scorer = scorer
        self._fail = fail
        self.dense_calls = 0

    def dense(self, texts: list[str]) -> list[list[float]]:
        self.dense_calls += 1
        if self._fail:
            raise OSError("could not download BAAI/bge-small-en-v1.5")
        return [self._vectors.get(text) or self._bag(text) for text in texts]

    def dense_query(self, query: str) -> list[float]:
        return self._vectors.get(query) or self._bag(query)

    def sparse(self, texts: list[str]) -> list[models.SparseVector]:
        return [self.sparse_query(text) for text in texts]

    def sparse_query(self, query: str) -> models.SparseVector:
        counts = Counter(_bucket(word, 1 << 20) for word in _words(query))
        indices = sorted(counts)
        return models.SparseVector(indices=indices, values=[float(counts[i]) for i in indices])

    def rerank(self, query: str, passages: list[str]) -> list[float]:
        if self._scorer:
            return [self._scorer(query, passage) for passage in passages]
        return [float(len(set(_words(query)) & set(_words(passage)))) for passage in passages]

    @staticmethod
    def _bag(text: str) -> list[float]:
        vector = [0.0] * SIZE
        vector[0] = 0.01  # never the zero vector, which has no direction
        for word in _words(text):
            vector[_bucket(word, SIZE - 1) + 1] += 1
        return vector


def _axis(n: int) -> list[float]:
    return [1.0 if i == n else 0.0 for i in range(SIZE)]


# HybridIndex


def test_fusion_keeps_the_best_of_each_retriever() -> None:
    """A passage only keyword search finds, and one only dense search finds, both make the list."""
    keyword_only, dense_only, query = "Register of PSC filings", "Persons who control the company", "PSC"
    fillers = [f"filler {n}" for n in range(SHORTLIST + 5)]
    vectors = {query: _axis(1), dense_only: _axis(1), keyword_only: _axis(2)} | {f: [0.9 if i == 1 else 0.1 for i in range(SIZE)] for f in fillers}
    index = HybridIndex(FakeEncoders(vectors, scorer=lambda q, p: 1.0), "test")
    index.add([(n, text, {"n": n}) for n, text in enumerate([keyword_only, dense_only, *fillers])])

    found = index.search(query, [], limit=2)

    assert {payload["text"] for payload, _ in found} == {keyword_only, dense_only}


def test_the_reranker_has_the_last_word() -> None:
    index = HybridIndex(FakeEncoders(scorer=lambda q, p: 1.0 if "insolvency" in p else 0.0), "test")
    index.add([(1, "overdue accounts are medium risk", {}), (2, "insolvency proceedings are high risk", {})])

    found = index.search("overdue accounts", [], limit=1)

    assert found[0][0]["text"] == "insolvency proceedings are high risk"
    assert found[0][1] == 1.0


def test_conditions_filter_before_ranking() -> None:
    index = HybridIndex(FakeEncoders(), "test")
    index.add([(1, "sanctions match", {"jurisdictions": ["GB"]}), (2, "sanctions match exactly", {"jurisdictions": ["IN"]})])
    only_india = models.FieldCondition(key="jurisdictions", match=models.MatchAny(any=["IN"]))

    found = index.search("sanctions match", [only_india], limit=5)

    assert [payload["text"] for payload, _ in found] == ["sanctions match exactly"]


@pytest.mark.parametrize(("query", "limit"), [("", 3), ("   ", 3), ("sanctions", 0)])
def test_an_empty_query_or_limit_finds_nothing(query: str, limit: int) -> None:
    index = HybridIndex(FakeEncoders(), "test")
    index.add([(1, "sanctions", {})])

    assert index.search(query, [], limit) == []


def test_an_empty_index_finds_nothing() -> None:
    index = HybridIndex(FakeEncoders(), "test")
    index.add([])

    assert index.search("sanctions", [], 3) == []


# PolicyIndex


def _policy_chunks() -> list[PolicyChunk]:
    rules = chunk_rules(POLICY.read_text(encoding="utf-8"))
    internal = [PolicyChunk(chunk_id=f"internal#{rule_id}", document_id="internal", title="Internal policy", jurisdictions=["GB", "IN"], text=text) for rule_id, text in rules]
    fatf = PolicyChunk(chunk_id="fatf#p3-0", document_id="fatf", title="FATF guidance", jurisdictions=["international"], page=3, text="Circular ownership structures obscure the beneficial owner.")
    rbi = PolicyChunk(chunk_id="rbi#p9-0", document_id="rbi", title="RBI KYC direction", jurisdictions=["IN"], page=9, text="Circular ownership must be reported by Indian banks.")
    return [*internal, fatf, rbi]


@pytest.mark.anyio
async def test_a_flag_finds_the_rule_it_applies() -> None:
    index = PolicyIndex(_policy_chunks(), FakeEncoders())

    hits = await index.search("circular ownership through a chain of other entities", "GB")

    assert hits[0].chunk.chunk_id == "internal#POL-2.1"


@pytest.mark.anyio
async def test_only_the_customers_jurisdiction_and_international_guidance_are_searched() -> None:
    index = PolicyIndex(_policy_chunks(), FakeEncoders())

    gb = {hit.chunk.document_id for hit in await index.search("circular ownership", "GB", limit=50)}
    india = {hit.chunk.document_id for hit in await index.search("circular ownership", "IN", limit=50)}
    us = {hit.chunk.document_id for hit in await index.search("circular ownership", "US", limit=50)}

    assert gb == {"internal", "fatf"}  # never India's RBI direction
    assert india == {"internal", "fatf", "rbi"}
    assert us == {"fatf"}


@pytest.mark.anyio
async def test_a_search_can_be_limited_to_one_document() -> None:
    index = PolicyIndex(_policy_chunks(), FakeEncoders())

    hits = await index.search("circular ownership", "IN", limit=50, document_id="fatf")

    assert [hit.chunk.chunk_id for hit in hits] == ["fatf#p3-0"]


@pytest.mark.anyio
async def test_the_index_is_built_once_on_the_first_search_even_when_searches_race() -> None:
    encoders = FakeEncoders()
    index = PolicyIndex(_policy_chunks(), encoders)
    assert encoders.dense_calls == 0  # nothing is embedded at startup

    await asyncio.gather(*(index.search("sanctions", "GB") for _ in range(5)))

    assert encoders.dense_calls == 1


@pytest.mark.anyio
async def test_models_that_cannot_load_give_an_error_callers_can_handle() -> None:
    index = PolicyIndex(_policy_chunks(), FakeEncoders(fail=True))

    with pytest.raises(PolicySearchUnavailableError, match="could not download"):
        await index.search("sanctions", "GB")
