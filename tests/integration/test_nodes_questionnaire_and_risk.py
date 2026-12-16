"""The questionnaire and the risk officer at the end of the pipeline so far, on every UK demo
scenario: the flags each one should raise, the tier the rules set, and answers that cite evidence."""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from litellm.types.llms.openai import AllMessageValues

from verikyb.agents import screening_agent_raw_sdk as screening
from verikyb.agents.deps import Deps
from verikyb.agents.nodes import adverse_media, entity_resolver, financials, ownership, questionnaire, registry_verifier, risk_officer
from verikyb.case import CaseState
from verikyb.llm.gateway import LLMResult, ModelTask
from verikyb.models import AnswerStatus, KYBRequest, RiskLevel
from verikyb.rag.corpus import PolicyChunk
from verikyb.rag.retriever import PolicyHit, PolicySearchUnavailableError
from verikyb.rules.risk_rules import INTERNAL_POLICY
from verikyb.services import Services

PIPELINE = (entity_resolver.run, registry_verifier.run, ownership.run, screening.run, adverse_media.run, financials.run, questionnaire.run, risk_officer.run)
PRIOR_PERMISSIONS = {"99000106": ["Issuing electronic money", "Payment services - money remittance", "Payment services - issuing payment instruments"]}


class SchemaModel:
    """Answers each structured call by its schema: the screening verdicts, the news assessments
    (every article adverse) and the nature of business. It never asks for a tool itself."""

    def __init__(self, verdicts: list[dict[str, Any]]) -> None:
        self.verdicts = verdicts

    async def complete(self, task: ModelTask, messages: list[AllMessageValues], *, tools: list[dict[str, Any]] | None = None, response_format: dict[str, Any] | None = None) -> LLMResult:
        schema = response_format["json_schema"]["name"] if response_format else None
        if schema == "Verdicts":
            content = json.dumps({"verdicts": self.verdicts})
        elif schema == "Assessments":
            listing = json.loads(str(messages[-1]["content"]).split("\n", 1)[1].rsplit("\n", 1)[0])
            content = json.dumps({"articles": [{"url": a["url"], "adverse": True, "category": "sanctions", "summary": a["title"]} for a in listing]})
        elif schema == "NatureOfBusiness":
            content = json.dumps({"nature_of_business": "Freight forwarding and logistics.", "evidence_ids": ["companies_house:99000103:profile", "invented:id"]})
        else:
            content = ""  # the screening loop: no tool calls, so the code screens every party
        return LLMResult(content=content, model="scripted", input_tokens=None, output_tokens=None, cost_usd=None)


@pytest.fixture
def assess(deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> Callable[..., Any]:
    """Runs the pipeline so far on a request and returns the case."""

    async def run(name: str, number: str | None = None, jurisdiction: str = "GB", **deps_changes: Any) -> CaseState:
        deps = deps_factory(prior_permissions=PRIOR_PERMISSIONS, **deps_changes)
        request = KYBRequest(request_id="KYB-01", customer_name=name, company_number=number, jurisdiction=jurisdiction, created_by="analyst-1", created_at=datetime(2026, 12, 1, tzinfo=UTC))
        case = CaseState(request=request)
        for node in PIPELINE:
            case = await run_node(node, case, deps)
        return case

    return run


def _flags(case: CaseState) -> set[tuple[str, RiskLevel]]:
    return {(flag.rule_id, flag.severity) for flag in case.flags}


def _answers(case: CaseState) -> dict[str, Any]:
    return {answer.question_id: answer for answer in case.answers}


def _every_fact_is_backed(case: CaseState) -> None:
    assert case.unresolved_citations() == []
    assert all(flag.policy_citations[0].startswith(f"{INTERNAL_POLICY}#POL-") for flag in case.flags)


@pytest.mark.anyio
async def test_ardent_with_a_model_is_high_risk_for_its_shared_director_and_the_news(assess: Callable[..., Any]) -> None:
    verdict = {"list_name": "synthetic", "list_entry_id": "SYN-0001", "adjudication": "true_match", "rationale": "Same company; Kasimir Vondrel directs both."}

    case = await assess("Ardent Freight Services Ltd", "99000103", llm=SchemaModel([verdict]))

    assert {("screening.shared_director", RiskLevel.HIGH), ("media.adverse", RiskLevel.HIGH)} <= _flags(case)
    assert case.request.risk_tier is RiskLevel.HIGH
    answers = _answers(case)
    assert answers["sanctions_exposure"].value.startswith("Yes: Tarnov Shipping Ltd (other company of director Kasimir Vondrel) matches")
    assert answers["nature_of_business"].evidence_ids == ["companies_house:99000103:profile"]  # the invented ID is dropped
    _every_fact_is_backed(case)


@pytest.mark.anyio
async def test_ardent_without_a_model_is_medium_risk_and_nothing_is_cleared(assess: Callable[..., Any]) -> None:
    """The demo script's warning: with no LLM key, the hit stays unadjudicated and the tier medium."""
    case = await assess("Ardent Freight Services Ltd", "99000103")

    assert {("screening.unresolved", RiskLevel.MEDIUM), ("media.adverse", RiskLevel.MEDIUM)} <= _flags(case)
    assert case.request.risk_tier is RiskLevel.MEDIUM
    nature = _answers(case)["nature_of_business"]
    assert (nature.value, nature.confidence) == ("Activity codes: 52290", 0.5)
    _every_fact_is_backed(case)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "number", "expected", "tier"),
    [
        ("Larkfield Ventures Ltd", "99000101", {("ownership.possible_ubo", RiskLevel.MEDIUM)}, RiskLevel.MEDIUM),  # Tomas Varga's band straddles 25%
        ("Quillon Trade Finance Ltd", "99000102", {("ownership.circular", RiskLevel.HIGH)}, RiskLevel.HIGH),
        ("Brookmere Analytics Ltd", "99000104", {("screening.unresolved", RiskLevel.MEDIUM)}, RiskLevel.MEDIUM),  # Viktor Halvorsen, left for review
        ("Calder & Finch Payments Ltd", "99000105", {("filing.overdue", RiskLevel.MEDIUM)}, RiskLevel.MEDIUM),
        ("Hollin Bay Money Ltd", "99000106", {("regulatory.permissions_changed", RiskLevel.MEDIUM)}, RiskLevel.MEDIUM),
        ("Nonexistent Widgets Ltd", None, {("assessment.no_registry_record", RiskLevel.HIGH)}, RiskLevel.HIGH),
    ],
)
async def test_each_demo_scenario_raises_its_flags(assess: Callable[..., Any], name: str, number: str | None, expected: set[tuple[str, RiskLevel]], tier: RiskLevel) -> None:
    case = await assess(name, number)

    assert expected <= _flags(case)
    assert case.request.risk_tier is tier
    assert ("assessment.incomplete_checks", RiskLevel.MEDIUM) not in _flags(case)  # every check ran
    _every_fact_is_backed(case)


@pytest.mark.anyio
async def test_a_company_that_cannot_be_found_is_high_risk_and_answers_nothing(assess: Callable[..., Any]) -> None:
    case = await assess("Nonexistent Widgets Ltd")

    assert _flags(case) == {("assessment.no_registry_record", RiskLevel.HIGH)}
    assert case.answers == []


@pytest.mark.anyio
async def test_each_answer_cites_evidence_or_says_it_is_missing(assess: Callable[..., Any], deps_factory: Callable[..., Deps]) -> None:
    case = await assess("Hollin Bay Money Ltd", "99000106")

    answers = _answers(case)
    assert set(answers) == {question.id for question in deps_factory().questionnaire.questions}
    for answer in case.answers:
        if answer.status is AnswerStatus.AUTO_FILLED:
            assert answer.value, answer.question_id
            assert answer.evidence_ids, answer.question_id
            assert answer.source, answer.question_id
        else:
            assert (answer.status, answer.value, answer.evidence_ids) == (AnswerStatus.NEEDS_CUSTOMER_INPUT, None, []), answer.question_id
    assert {q for q, a in answers.items() if a.status is AnswerStatus.NEEDS_CUSTOMER_INPUT} == {"trading_names", "website", "source_of_funds", "expected_volumes"}
    assert answers["fca_status"].value == "FRN 9900006: Authorised"
    assert answers["ubos"].value == "Fenella Hollis (75-100%)"
    _every_fact_is_backed(case)


@pytest.mark.anyio
async def test_an_indian_customer_without_documents_and_registry_only_answers(assess: Callable[..., Any]) -> None:
    case = await assess("Vindhya Textiles Private Limited", "U13209MP2018PTC990108", "IN")

    assert [flag.rule_id for flag in case.flags].count("documents.missing") == 4
    answers = _answers(case)
    assert answers["fca_status"].value == "Not applicable: not a UK firm"
    assert answers["overdue_filings"].status is AnswerStatus.NEEDS_CUSTOMER_INPUT  # the mock registry cannot say: never guessed
    _every_fact_is_backed(case)


# Policy citations


class Guidance:
    async def search(self, query: str, jurisdiction: str, limit: int = 3, document_id: str | None = None) -> list[PolicyHit]:
        chunk = PolicyChunk(chunk_id="fatf-bo-legal-persons-2023#p12-3", document_id="fatf-bo-legal-persons-2023", title="FATF guidance", jurisdictions=["international"], page=12, text="...")
        internal = PolicyChunk(chunk_id=f"{INTERNAL_POLICY}#POL-2.1", document_id=INTERNAL_POLICY, title="Internal policy", jurisdictions=["GB", "IN"], text="...")
        return [PolicyHit(chunk=internal, score=2.0), PolicyHit(chunk=chunk, score=1.0)]


class NoSearch:
    calls = 0

    async def search(self, query: str, jurisdiction: str, limit: int = 3, document_id: str | None = None) -> list[PolicyHit]:
        NoSearch.calls += 1
        raise PolicySearchUnavailableError("could not download BAAI/bge-small-en-v1.5")


@pytest.mark.anyio
async def test_flags_cite_the_internal_rule_and_regulator_guidance(assess: Callable[..., Any], services: Services) -> None:
    services.policy_search = Guidance()

    case = await assess("Quillon Trade Finance Ltd", "99000102")

    circular = next(flag for flag in case.flags if flag.rule_id == "ownership.circular")
    assert circular.policy_citations == [f"{INTERNAL_POLICY}#POL-2.1", "fatf-bo-legal-persons-2023#p12-3"]  # no duplicate


@pytest.mark.anyio
async def test_without_policy_search_flags_still_cite_the_internal_rule(assess: Callable[..., Any], services: Services) -> None:
    services.policy_search, NoSearch.calls = NoSearch(), 0

    case = await assess("Quillon Trade Finance Ltd", "99000102")

    assert case.flags
    assert all(len(flag.policy_citations) == 1 and flag.policy_citations[0].startswith(f"{INTERNAL_POLICY}#POL-") for flag in case.flags)
    [note] = [note for note in case.unavailable if note.startswith("policy search: ")]
    assert "could not download" in note
    assert note.endswith("flags cite the internal policy only")
    assert NoSearch.calls == 1  # not asked again for every flag
