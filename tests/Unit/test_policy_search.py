"""Policy search in Postgres (pgvector and full-text search), with small fake encoders: the SQL,
fusion, filters and reranking run for real, offline, without downloading the models; and the corpus
is embedded once, kept, and brought up to date."""

import asyncio
import re
import zlib
from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy import Engine, func, insert, select, text

from verikyb.db.schema import policy_chunks
from verikyb.rag.chunking import chunk_rules
from verikyb.rag.corpus import PolicyChunk
from verikyb.rag.hybrid import DENSE_SIZE, SHORTLIST, text_hash, vector_literal
from verikyb.rag.retriever import PolicyIndex, PolicySearchUnavailableError

POLICY = Path(__file__).resolve().parents[2] / "data" / "policies" / "internal_risk_policy.md"
SIZE = DENSE_SIZE  # the tables' vectors have the real model's size


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _bucket(word: str, buckets: int) -> int:
    return zlib.crc32(word.encode()) % buckets


class FakeEncoders:
    """Dense: a hashed bag of words, or a fixed vector per text. Rerank: how many query words a
    passage shares, or a given scorer."""

    dense_size = SIZE

    def __init__(self, vectors: dict[str, list[float]] | None = None, scorer: Callable[[str, str], float] | None = None, fail: bool = False, model_id: str = "fake-bag-of-words") -> None:
        self._vectors = vectors or {}
        self._scorer = scorer
        self._fail = fail
        self.model_id = model_id
        self.dense_calls = 0
        self.embedded: list[str] = []

    def dense(self, texts: list[str]) -> list[list[float]]:
        self.dense_calls += 1
        if self._fail:
            raise OSError("could not download BAAI/bge-small-en-v1.5")
        self.embedded += texts
        return [self._vectors.get(text) or self._bag(text) for text in texts]

    def dense_query(self, query: str) -> list[float]:
        return self._vectors.get(query) or self._bag(query)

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


def _chunk(chunk_id: str, text: str, jurisdictions: list[str] | None = None, document_id: str = "doc") -> PolicyChunk:
    return PolicyChunk(chunk_id=chunk_id, document_id=document_id, title="A policy", jurisdictions=jurisdictions or ["GB"], text=text)


def _policy_chunks() -> list[PolicyChunk]:
    rules = chunk_rules(POLICY.read_text(encoding="utf-8"))
    internal = [PolicyChunk(chunk_id=f"internal#{rule_id}", document_id="internal", title="Internal policy", jurisdictions=["GB", "IN"], text=text) for rule_id, text in rules]
    fatf = PolicyChunk(chunk_id="fatf#p3-0", document_id="fatf", title="FATF guidance", jurisdictions=["international"], page=3, text="Circular ownership structures obscure the beneficial owner.")
    rbi = PolicyChunk(chunk_id="rbi#p9-0", document_id="rbi", title="RBI KYC direction", jurisdictions=["IN"], page=9, text="Circular ownership must be reported by Indian banks.")
    return [*internal, fatf, rbi]


# Fusion and reranking


@pytest.mark.anyio
async def test_fusion_keeps_the_best_of_each_retriever(db_engine: Engine) -> None:
    """A passage only keyword search finds, and one only dense search finds, both make the list."""
    keyword_only, dense_only, query = "Register of PSC filings", "Persons who control the company", "PSC"
    fillers = [f"filler {n}" for n in range(SHORTLIST + 5)]
    vectors = {query: _axis(1), dense_only: _axis(1), keyword_only: _axis(2)} | {f: [0.9 if i == 1 else 0.1 for i in range(SIZE)] for f in fillers}
    chunks = [_chunk(f"c{n}", passage) for n, passage in enumerate([keyword_only, dense_only, *fillers])]

    hits = await PolicyIndex(chunks, FakeEncoders(vectors, scorer=lambda q, p: 1.0), db_engine).search(query, "GB", limit=2)

    assert {hit.chunk.text for hit in hits} == {keyword_only, dense_only}


@pytest.mark.anyio
async def test_the_reranker_has_the_last_word(db_engine: Engine) -> None:
    chunks = [_chunk("a", "overdue accounts are medium risk"), _chunk("b", "insolvency proceedings are high risk")]
    index = PolicyIndex(chunks, FakeEncoders(scorer=lambda q, p: 1.0 if "insolvency" in p else 0.0), db_engine)

    [hit] = await index.search("overdue accounts", "GB", limit=1)

    assert (hit.chunk.text, hit.score) == ("insolvency proceedings are high risk", 1.0)


@pytest.mark.anyio
async def test_any_of_the_querys_words_can_find_a_passage_as_bm25_would(db_engine: Engine) -> None:
    """Dense search cannot find it: closer passages fill its shortlist. Only one shared word can, so
    the words must be joined with OR: with AND, "threshold" alone would not match this question."""
    passage, query = "The threshold for a beneficial owner", "what threshold applies to indian companies"
    fillers = [f"filler {n}" for n in range(SHORTLIST + 3)]
    vectors = {passage: _axis(5), query: _axis(9)} | dict.fromkeys(fillers, _axis(9))
    chunks = [_chunk("target", passage), *(_chunk(f"f{n}", filler) for n, filler in enumerate(fillers))]

    hits = await PolicyIndex(chunks, FakeEncoders(vectors, scorer=lambda q, p: 1.0 if "threshold" in p else 0.0), db_engine).search(query, "GB", limit=1)

    assert hits[0].chunk.chunk_id == "target"


@pytest.mark.anyio
@pytest.mark.parametrize(("query", "limit"), [("", 3), ("   ", 3), ("sanctions", 0)])
async def test_an_empty_query_or_limit_finds_nothing(db_engine: Engine, query: str, limit: int) -> None:
    assert await PolicyIndex([_chunk("a", "sanctions")], FakeEncoders(), db_engine).search(query, "GB", limit) == []


@pytest.mark.anyio
async def test_a_query_of_stop_words_still_searches_by_meaning(db_engine: Engine) -> None:
    hits = await PolicyIndex([_chunk("a", "sanctions screening")], FakeEncoders(), db_engine).search("the of and is", "GB")

    assert [hit.chunk.chunk_id for hit in hits] == ["a"]


@pytest.mark.anyio
async def test_a_query_with_sql_in_it_is_only_words(db_engine: Engine) -> None:
    index = PolicyIndex([_chunk("a", "sanctions screening")], FakeEncoders(), db_engine)

    await index.search("'; DROP TABLE policy_chunks; -- sanctions", "GB")

    with db_engine.connect() as connection:
        assert connection.execute(select(func.count()).select_from(policy_chunks)).scalar_one() == 1


@pytest.mark.anyio
async def test_an_empty_corpus_finds_nothing(db_engine: Engine) -> None:
    assert await PolicyIndex([], FakeEncoders(), db_engine).search("sanctions", "GB") == []


# Filters


@pytest.mark.anyio
async def test_a_flag_finds_the_rule_it_applies(db_engine: Engine) -> None:
    hits = await PolicyIndex(_policy_chunks(), FakeEncoders(), db_engine).search("circular ownership through a chain of other entities", "GB")

    assert hits[0].chunk.chunk_id == "internal#POL-2.1"


@pytest.mark.anyio
async def test_only_the_customers_jurisdiction_and_international_guidance_are_searched(db_engine: Engine) -> None:
    index = PolicyIndex(_policy_chunks(), FakeEncoders(), db_engine)

    gb = {hit.chunk.document_id for hit in await index.search("circular ownership", "GB", limit=50)}
    india = {hit.chunk.document_id for hit in await index.search("circular ownership", "IN", limit=50)}
    us = {hit.chunk.document_id for hit in await index.search("circular ownership", "US", limit=50)}

    assert gb == {"internal", "fatf"}  # never India's RBI direction
    assert india == {"internal", "fatf", "rbi"}
    assert us == {"fatf"}


@pytest.mark.anyio
async def test_a_search_can_be_limited_to_one_document(db_engine: Engine) -> None:
    hits = await PolicyIndex(_policy_chunks(), FakeEncoders(), db_engine).search("circular ownership", "IN", limit=50, document_id="fatf")

    assert [hit.chunk.chunk_id for hit in hits] == ["fatf#p3-0"]


@pytest.mark.anyio
async def test_a_hit_carries_its_passage_as_stored(db_engine: Engine) -> None:
    [hit] = await PolicyIndex(_policy_chunks(), FakeEncoders(), db_engine).search("circular ownership", "IN", limit=1, document_id="rbi")

    assert hit.chunk == _policy_chunks()[-1]


# The corpus, embedded once and kept up to date


@pytest.mark.anyio
async def test_the_corpus_is_embedded_once_on_the_first_search_even_when_searches_race(db_engine: Engine) -> None:
    encoders = FakeEncoders()
    index = PolicyIndex(_policy_chunks(), encoders, db_engine)
    assert encoders.dense_calls == 0  # nothing is embedded at startup

    await asyncio.gather(*(index.search("sanctions", "GB") for _ in range(5)))

    assert encoders.dense_calls == 1


@pytest.mark.anyio
async def test_a_restart_embeds_nothing_already_embedded(db_engine: Engine) -> None:
    await PolicyIndex(_policy_chunks(), FakeEncoders(), db_engine).search("sanctions", "GB")
    restarted = FakeEncoders()

    await PolicyIndex(_policy_chunks(), restarted, db_engine).search("sanctions", "GB")  # another process, another day

    assert restarted.embedded == []


@pytest.mark.anyio
async def test_a_changed_passage_is_embedded_again_and_a_removed_one_is_gone(db_engine: Engine) -> None:
    await PolicyIndex([_chunk("a", "first text"), _chunk("b", "kept as it is"), _chunk("c", "to be removed")], FakeEncoders(), db_engine).search("text", "GB")
    later = FakeEncoders()

    await PolicyIndex([_chunk("a", "second text"), _chunk("b", "kept as it is")], later, db_engine).search("text", "GB")

    assert later.embedded == ["second text"]
    with db_engine.connect() as connection:
        assert dict(connection.execute(select(policy_chunks.c.chunk_id, policy_chunks.c.text)).tuples().all()) == {"a": "second text", "b": "kept as it is"}


@pytest.mark.anyio
async def test_another_model_embeds_the_corpus_again(db_engine: Engine) -> None:
    await PolicyIndex([_chunk("a", "sanctions")], FakeEncoders(model_id="model-1"), db_engine).search("sanctions", "GB")
    newer = FakeEncoders(model_id="model-2")

    await PolicyIndex([_chunk("a", "sanctions")], newer, db_engine).search("sanctions", "GB")

    assert newer.embedded == ["sanctions"]


@pytest.mark.anyio
async def test_the_corpus_sync_never_touches_an_admins_uploaded_passages(db_engine: Engine) -> None:
    uploaded = {"chunk_id": "upload#1", "document_id": "upload", "title": "Uploaded", "jurisdictions": ["GB"], "page": None, "text": "uploaded sanctions guidance", "origin": "library", "text_hash": text_hash("x"), "model": "fake-bag-of-words"}
    with db_engine.begin() as connection:
        connection.execute(insert(policy_chunks).values(**uploaded, embedding=text("CAST(:v AS vector)").bindparams(v=vector_literal(FakeEncoders._bag("uploaded sanctions guidance")))))

    hits = await PolicyIndex([], FakeEncoders(), db_engine).search("sanctions guidance", "GB")  # a corpus with nothing in it

    assert [hit.chunk.chunk_id for hit in hits] == ["upload#1"]  # still there, and found


# Failures


@pytest.mark.anyio
async def test_models_that_cannot_load_give_an_error_callers_can_handle(db_engine: Engine) -> None:
    index = PolicyIndex(_policy_chunks(), FakeEncoders(fail=True), db_engine)

    with pytest.raises(PolicySearchUnavailableError, match="could not download"):
        await index.search("sanctions", "GB")


def test_a_model_of_another_size_is_refused_at_once(db_engine: Engine) -> None:
    small = FakeEncoders()
    small.dense_size = 64  # type: ignore[misc]

    with pytest.raises(ValueError, match="gives 64 dimensions; the search tables hold 384"):
        PolicyIndex([], small, db_engine)
