"""The chat's evidence search, in Postgres with small fake encoders: it ranks within its scope and
never returns a record outside it, nor another request's; embeddings are kept."""

from datetime import UTC, datetime
from functools import cache

import pytest
from sqlalchemy import Engine

from verikyb.db import create_db_engine
from verikyb.models import Evidence, Source
from verikyb.rag.evidence_index import EvidenceIndex, EvidenceSearchUnavailableError
from verikyb.services import Services
from verikyb.settings import Settings

from .test_policy_search import SHORTLIST, FakeEncoders

EXCERPTS = {
    "companies_house:1:profile": "Larkfield Ventures Ltd, incorporated 2014, registered in Manchester",
    "companies_house:1:owners": "Eleanor Marsh holds 50 to 75 percent of the shares; Tomas Varga 25 to 50",
    "companies_house:1:officers": "Directors: Eleanor Marsh, appointed 2019; secretary Priya Ash",
    "ch_accounts:1:2024": "Turnover 4.2 million pounds, net assets 1.1 million, year to March 2024",
    "fca:900001:firm": "Authorised payment institution since 2018",
    "news:larkfield-fine": "Regulator fines Larkfield for late reporting of transactions",
    "sanctions:screening:KYB-01": "No candidate matches on the lists searched",
}


@cache
def _engine() -> Engine:
    """The test database (each test starts on empty tables), shared by the tests here."""
    return create_db_engine(Settings())


def _evidence(request_id: str = "KYB-01", excerpts: dict[str, str] | None = None) -> list[Evidence]:
    return [Evidence(evidence_id=i, request_id=request_id, source=Source(i.split(":")[0]), locator=i, excerpt=text, retrieved_at=datetime.now(UTC)) for i, text in (excerpts or EXCERPTS).items()]


async def _found(index: EvidenceIndex, query: str, scope: list[Evidence], limit: int) -> list[Evidence]:
    return [evidence for evidence, _ in await index.search(query, scope, limit)]


@pytest.mark.anyio
async def test_the_best_records_in_scope_come_first_each_with_its_score() -> None:
    index = EvidenceIndex(FakeEncoders(), _engine())

    found = await index.search("Who holds the shares?", _evidence(), limit=2)

    assert found[0].evidence.evidence_id == "companies_house:1:owners"
    assert len(found) == 2
    assert found[0].score > found[1].score  # what the reranker gave it, for a reader to judge by


@pytest.mark.anyio
async def test_nothing_outside_the_scope_comes_back_even_once_indexed() -> None:
    index = EvidenceIndex(FakeEncoders(), _engine())
    everything = _evidence()
    await index.search("Who holds the shares?", everything, limit=2)  # every record is in the index now
    finances = [e for e in everything if e.evidence_id.startswith(("ch_accounts", "fca", "news"))]

    found = await _found(index, "Who holds the shares?", finances, limit=2)

    assert {e.evidence_id for e in found} <= {e.evidence_id for e in finances}
    assert "companies_house:1:owners" not in {e.evidence_id for e in found}


@pytest.mark.anyio
async def test_another_requests_records_with_the_same_ids_never_come_back() -> None:
    index = EvidenceIndex(FakeEncoders(), _engine())
    theirs = _evidence("KYB-02", {i: f"{text} shares holds shares" for i, text in EXCERPTS.items()})  # a better match for the question
    await index.search("Who holds the shares?", theirs, limit=2)

    found = await _found(index, "Who holds the shares?", _evidence("KYB-01"), limit=3)

    assert {e.request_id for e in found} == {"KYB-01"}
    assert all("holds shares" not in e.excerpt for e in found)
    assert len({e.evidence_id for e in found}) == len(found) == 3  # their points never take a place in the ranking


@pytest.mark.anyio
async def test_another_requests_records_never_crowd_the_right_one_out_of_the_shortlist() -> None:
    """A scope bigger than the shortlist: another request holds the same evidence IDs, with texts
    that match the question better. Only a search kept to its own request still finds the one
    record of this request that answers it."""
    ids = [f"companies_house:{n:02d}:filing" for n in range(SHORTLIST + 3)]  # ours last, also when ties are broken by ID
    ours = dict.fromkeys(ids, "an ordinary filing of accounts") | {ids[-1]: "a charge was registered as a pledge over the shares"}
    theirs = dict.fromkeys(ids, "Is there a pledge over the shares? A pledge over shares, shares in pledge") | {ids[-1]: "an ordinary filing of accounts"}  # closer in meaning, and more of the words
    index = EvidenceIndex(FakeEncoders(), _engine())
    await index.search("Is there a pledge over the shares?", _evidence("KYB-02", theirs), limit=1)

    [found] = await _found(index, "Is there a pledge over the shares?", _evidence("KYB-01", ours), limit=1)

    assert (found.request_id, found.evidence_id) == ("KYB-01", ids[-1])


@pytest.mark.anyio
async def test_a_record_is_embedded_once_and_again_only_when_its_text_changes() -> None:
    encoders = FakeEncoders()
    index = EvidenceIndex(encoders, _engine())
    await index.search("turnover", _evidence(), limit=2)
    await index.search("directors", _evidence(), limit=2)
    assert encoders.dense_calls == 1

    changed = _evidence(excerpts=EXCERPTS | {"news:larkfield-fine": "Larkfield wins an export award for logistics"})
    found = await _found(index, "export award", changed, limit=1)

    assert encoders.dense_calls == 2
    assert [e.evidence_id for e in found] == ["news:larkfield-fine"]
    assert found[0].excerpt.startswith("Larkfield wins")


@pytest.mark.anyio
async def test_two_requests_about_one_company_keep_their_own_records() -> None:
    encoders = FakeEncoders()
    index = EvidenceIndex(encoders, _engine())
    ours, theirs = _evidence("KYB-01"), _evidence("KYB-02", {i: f"{text}, as refiled" for i, text in EXCERPTS.items()})

    for scope in (ours, theirs, ours, theirs):
        await index.search("Who holds the shares?", scope, limit=2)

    assert encoders.dense_calls == 2  # each request's records embedded once, never overwritten by the other's


@pytest.mark.anyio
async def test_a_scope_within_the_limit_is_still_ranked() -> None:
    small = _evidence()[:3]  # profile, owners, officers: the owners are not first in the scope's own order

    found = await _found(EvidenceIndex(FakeEncoders(), _engine()), "Who holds the shares?", small, limit=6)

    assert found[0].evidence_id == "companies_house:1:owners"  # the closest first, never just the scope's order
    assert sorted(e.evidence_id for e in found) == sorted(e.evidence_id for e in small)  # all of it: within the limit


@pytest.mark.anyio
async def test_a_single_record_is_returned_without_the_models() -> None:
    encoders = FakeEncoders(fail=True)  # the models could not even be loaded
    one = _evidence()[:1]

    assert await _found(EvidenceIndex(encoders, _engine()), "anything", one, limit=6) == one
    assert encoders.dense_calls == 0


@pytest.mark.anyio
async def test_models_that_fail_say_so_and_the_next_search_embeds_again() -> None:
    encoders = FakeEncoders(fail=True)
    index = EvidenceIndex(encoders, _engine())

    with pytest.raises(EvidenceSearchUnavailableError, match=r"evidence search unavailable \(OSError: could not download"):
        await index.search("Who holds the shares?", _evidence(), limit=2)
    encoders._fail = False  # the download works now
    found = await _found(index, "Who holds the shares?", _evidence(), limit=2)

    assert found[0].evidence_id == "companies_house:1:owners"


@pytest.mark.anyio
async def test_a_scope_that_mixes_requests_is_refused() -> None:
    with pytest.raises(ValueError, match="a scope is one request's evidence"):
        await EvidenceIndex(FakeEncoders(), _engine()).search("shares", [*_evidence("KYB-01")[:1], *_evidence("KYB-02")[:1]], limit=6)


@pytest.mark.anyio
@pytest.mark.parametrize(("scope", "limit"), [([], 6), (None, 0)])
async def test_an_empty_scope_or_no_limit_finds_nothing(scope: list[Evidence] | None, limit: int) -> None:
    assert await EvidenceIndex(FakeEncoders(), _engine()).search("shares", _evidence() if scope is None else scope, limit) == []


@pytest.mark.anyio
async def test_a_record_listed_twice_comes_back_once() -> None:
    two = _evidence()[:2]

    found = await _found(EvidenceIndex(FakeEncoders(), _engine()), "shares", two * 2, limit=6)

    assert sorted(e.evidence_id for e in found) == sorted(e.evidence_id for e in two)


def test_the_services_build_one_evidence_search_on_the_shared_models() -> None:
    services = Services.from_settings(Settings())

    search = services.evidence

    assert isinstance(search, EvidenceIndex)
    assert services.evidence is search
    assert search._encoders is services.encoders
