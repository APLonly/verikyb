"""The end of the pipeline: the report on every demo scenario, the critic's checks, the pause for
a reviewer and the decision it records."""

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from litellm.types.llms.openai import AllMessageValues

from verikyb.agents import critic
from verikyb.agents.deps import Deps
from verikyb.agents.nodes import decision, human_review, report_writer
from verikyb.case import CaseState, CaseView, ReturnedReview
from verikyb.config import load_questionnaire
from verikyb.guardrails.output_checks import supported
from verikyb.llm.gateway import LLMResult, ModelTask
from verikyb.models import Claim, Decision, DecisionOutcome, FlagStatus, KYBRequest, Report, ReportSection, RequestStatus, RiskCategory, RiskFlag, RiskLevel
from verikyb.reports.render import report_view
from verikyb.wording import case_summary

from .conftest import ROOT

SCENARIOS = [
    ("Larkfield Ventures Ltd", "99000101"),
    ("Quillon Trade Finance Ltd", "99000102"),
    ("Ardent Freight Services Ltd", "99000103"),
    ("Brookmere Analytics Ltd", "99000104"),
    ("Calder & Finch Payments Ltd", "99000105"),
    ("Hollin Bay Money Ltd", "99000106"),
    ("Nonexistent Widgets Ltd", None),
]


@pytest.fixture
def report(assess: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> Callable[..., Any]:
    """Runs the pipeline on a request, then the report writer (with `llm`, if given) and the critic."""

    async def run(name: str, number: str | None, llm: Any = None, jurisdiction: str = "GB") -> CaseState:
        case = await assess(name, number, jurisdiction)
        deps = deps_factory(llm=llm)
        case = await run_node(report_writer.run, case, deps)
        return await run_node(critic.run, case, deps)

    return run


def _claims(case: CaseState) -> dict[str, list[Claim]]:
    assert case.report is not None
    return {section.title: section.claims for section in case.report.sections}


def _not_completed(case: CaseState) -> list[str]:
    """What the report page lists under "Checks not completed"."""
    notes = {group.title: group.lines for group in report_view(CaseView(case=case, waiting_for=None), load_questionnaire(ROOT / "config")).notes}
    return notes["Checks not completed"]


# The report and the critic


@pytest.mark.anyio
@pytest.mark.parametrize(("name", "number"), SCENARIOS)
async def test_without_a_model_every_scenario_gets_a_report_whose_claims_cite_evidence(report: Callable[..., Any], name: str, number: str | None) -> None:
    case = await report(name, number)

    known = {e.evidence_id for e in case.evidence}
    assert case.report is not None
    assert case.report.version == 1
    assert case.report.is_draft
    assert all(supported(claim, known) for claims in _claims(case).values() for claim in claims)
    assert list(_claims(case)) == [title for title in report_writer.SECTIONS if title in _claims(case)]  # in order
    assert "Risk assessment" in _claims(case)  # every scenario raises a flag
    assert case.report.summary == case_summary(case)  # the case in words
    assert not re.search(r"Error|https?://|answered \d|\bNone\b|_", case.report.summary)  # and in nothing but words
    assert f"{len(_not_completed(case))} checks were not completed" in case.report.summary  # as many as the report lists
    assert any(note.startswith("report writer: ") for note in case.unavailable)
    assert case.critic_notes == []  # nothing to remove, and every citation in the case resolves
    assert case.request.status is RequestStatus.READY_FOR_REVIEW


@pytest.mark.anyio
async def test_the_code_report_says_what_was_searched_and_what_was_not(report: Callable[..., Any]) -> None:
    case = await report("Larkfield Ventures Ltd", "99000101")

    [screened, news] = _claims(case)["Screening and adverse media"]
    assert "lists searched: Demo list; 0 candidate matches" in screened.text  # not a bare "no match"
    assert screened.evidence_ids == ["sanctions:screening:KYB-01"]
    assert news.text == "No adverse news found in 3 news searches."
    assert any(line.startswith("Sanctions lists not searched (not downloaded)") for line in _not_completed(case))


@pytest.mark.anyio
async def test_each_holding_cites_the_ownership_records_on_its_own_paths(report: Callable[..., Any]) -> None:
    case = await report("Quillon Trade Finance Ltd", "99000102")

    owners = _claims(case)["Ownership and control"]
    claims = {claim.text.split(" holds ")[0]: claim.evidence_ids for claim in owners}
    assert [claim.text for claim in owners][:2] == ["Priya Raman holds 25-50% (beneficial owner).", "Gideon Ashworth holds 12.5-42.2% (possible beneficial owner)."]
    assert claims["Priya Raman"] == ["companies_house:99000102:owners"]  # held directly
    assert claims["Gideon Ashworth"] == ["companies_house:99000102:owners", "companies_house:99000204:owners", "companies_house:99000205:owners"]


@pytest.mark.anyio
async def test_the_worst_risk_comes_first_whatever_order_the_rules_ran_in(report: Callable[..., Any]) -> None:
    case = await report("Quillon Trade Finance Ltd", "99000102")

    levels = [claim.text.split(":")[0] for claim in _claims(case)["Risk assessment"]]

    assert [flag.severity.upper() for flag in case.flags] == ["MEDIUM", "HIGH"]
    assert levels == ["HIGH", "MEDIUM"]


@pytest.mark.anyio
async def test_an_indian_company_s_status_reads_on_in_its_sentence(report: Callable[..., Any]) -> None:
    case = await report("Deccan Polymer Works Private Limited", "U22209MH2017PTC990110", jurisdiction="IN")

    [identity] = _claims(case)["Identity and registration"]
    assert identity.text == "Deccan Polymer Works Private Limited is registered under number U22209MH2017PTC990110, incorporated 2017-02-15, status active."


@pytest.mark.anyio
async def test_a_possible_match_names_its_list_as_people_do(report: Callable[..., Any]) -> None:
    case = await report("Brookmere Analytics Ltd", "99000104")
    [hit] = case.screening_hits

    lines = [claim.text for claim in _claims(case)["Screening and adverse media"]]

    assert f"{hit.screened_name} ({hit.party_role}) against {hit.matched_name} on Demo list: needs review." in lines


@pytest.mark.anyio
async def test_hollin_bay_reports_its_fca_record_and_three_periods_of_accounts(report: Callable[..., Any]) -> None:
    case = await report("Hollin Bay Money Ltd", "99000106")

    identity = _claims(case)["Identity and registration"]
    assert (identity[1].text, identity[1].evidence_ids) == ("FCA register: FRN 9900006, Authorised.", ["fca:9900006:firm"])
    periods = [claim.text.split(":")[0] for claim in _claims(case)["Financials"]]
    assert periods == ["Period ending 2025-03-31", "Period ending 2024-03-31", "Period ending 2023-03-31"]


@pytest.mark.anyio
async def test_a_company_not_in_the_registry_still_gets_a_report_of_why(report: Callable[..., Any]) -> None:
    case = await report("Nonexistent Widgets Ltd", None)

    [flag] = _claims(case)["Risk assessment"]
    assert list(_claims(case)) == ["Risk assessment"]
    assert flag.evidence_ids == ["companies_house:search:nonexistent-widgets"]
    assert case.report is not None
    assert case.report.summary.startswith("Nonexistent Widgets Ltd was not identified in the company registers, so the checks that need a registry record could not be made. ")
    assert "Report: the AI model was not available, so it was written from the facts alone." in _not_completed(case)


class ReportModel:
    """Writes a report that mixes backed and unbacked claims, and insights right and wrong."""

    async def complete(self, task: ModelTask, messages: list[AllMessageValues], *, tools: list[dict[str, Any]] | None = None, response_format: dict[str, Any] | None = None) -> LLMResult:
        assert response_format is not None
        assert response_format["json_schema"]["name"] == "ReportDraft"
        assert "news:search:hollin-bay-money" in str(messages[-1]["content"])  # searches are facts to cite
        profile, accounts = "companies_house:99000106:profile", "companies_house:99000106:KltcjjqG02RBN8R-l2LpTexp-ko"
        draft = {
            "summary": "Hollin Bay Money Ltd is an authorised e-money institution.",
            "sections": [
                {
                    "title": "Identity and registration",
                    "claims": [
                        {"text": "Registered as 99000106.", "evidence_ids": [profile]},
                        {"text": "Founded by a famous banker.", "evidence_ids": ["invented:id"]},
                        {"text": "Well regarded in the market.", "evidence_ids": []},
                        {"text": "Authorised since 2019.", "evidence_ids": [profile, "fca:invented"]},
                    ],
                },
                {"title": "Financials", "claims": [{"text": "Profitable every year.", "evidence_ids": []}]},
            ],
            "insights": [
                {"kind": "revenue_trend", "text": "Revenue rose to 4.8m.", "figures": [{"name": "revenue", "period_end": "2025-03-31", "value": "4815000"}], "evidence_ids": [accounts]},
                {"kind": "revenue_trend", "text": "Revenue was 4.8m in 2024.", "figures": [{"name": "revenue", "period_end": "2024-03-31", "value": "4815200"}], "evidence_ids": [accounts]},
                {"kind": "leverage_change", "text": "Leverage fell.", "figures": [], "evidence_ids": ["invented:id"]},
                {"kind": "late_filings", "text": "Filings are on time.", "figures": [], "evidence_ids": []},
            ],
        }
        return LLMResult(content=json.dumps(draft), model="scripted", input_tokens=None, output_tokens=None, cost_usd=None)


@pytest.mark.anyio
async def test_the_critic_removes_what_the_evidence_does_not_back_and_says_so(report: Callable[..., Any]) -> None:
    case = await report("Hollin Bay Money Ltd", "99000106", llm=ReportModel())

    assert _claims(case) == {"Identity and registration": [Claim(text="Registered as 99000106.", evidence_ids=["companies_house:99000106:profile"])]}
    assert [(i.insight_id, i.text) for i in case.insights] == [("INS-1", "Revenue rose to 4.8m.")]  # within rounding
    assert case.critic_notes == [
        "Removed from 'Identity and registration', as it cites evidence that is not in the case file (invented:id): Founded by a famous banker.",
        "Removed from 'Identity and registration', as it cites no evidence: Well regarded in the market.",
        "Removed from 'Identity and registration', as it cites evidence that is not in the case file (fca:invented): Authorised since 2019.",
        "Removed from 'Financials', as it cites no evidence: Profitable every year.",
        "Removed insight 'Revenue was 4.8m in 2024.': revenue 4815200 for 2024-03-31 differs from the computed 3902750",
        "Removed insight 'Leverage fell.': it cites evidence that is not in the case file (invented:id)",
    ]  # the insight citing nothing never reached the critic
    assert not any(note.startswith("report writer: ") for note in case.unavailable)


@pytest.mark.anyio
async def test_a_regenerated_report_is_a_new_version(assess: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    case, deps = await assess("Larkfield Ventures Ltd", "99000101"), deps_factory()

    for _ in range(2):
        case = await run_node(report_writer.run, case, deps)

    assert case.report is not None
    assert case.report.version == 2


# The reviewer's pause and the decision

RID = "KYB-01"


def _case(tier: RiskLevel | None = RiskLevel.MEDIUM) -> CaseState:
    request = KYBRequest(request_id=RID, customer_name="Larkfield Ventures Ltd", company_number="99000101", jurisdiction="GB", status=RequestStatus.READY_FOR_REVIEW, risk_tier=tier, created_by="analyst-1", created_at=datetime(2026, 12, 1, tzinfo=UTC))
    flag = RiskFlag(flag_id="FLAG-1", rule_id="ownership.possible_ubo", category=RiskCategory.OWNERSHIP, severity=RiskLevel.MEDIUM, title="Possible beneficial owner", evidence_ids=["companies_house:99000101:owners"], policy_citations=["verikyb-internal-risk-policy#POL-1.2"])
    report = Report(request_id=RID, version=1, generated_at=datetime(2026, 12, 1, tzinfo=UTC), summary="x", sections=[ReportSection(title="Risk assessment", claims=[])])
    return CaseState(request=request, flags=[flag], report=report)


class Review:
    """The reviewer's pause and the decision node, in a graph that checkpoints between answers."""

    def __init__(self, deps: Deps) -> None:
        builder = StateGraph(CaseState)
        for name, node in (("human_review", human_review.run), ("decision", decision.run)):
            builder.add_node(name, _bound(node, deps))
        builder.add_edge(START, "human_review")
        builder.add_edge("human_review", "decision")
        builder.add_edge("decision", END)
        self.graph = builder.compile(checkpointer=InMemorySaver())
        self.config: Any = {"configurable": {"thread_id": "t"}}
        self.audit = deps.audit

    async def start(self, case: CaseState) -> dict[str, Any]:
        return await self._question(await self.graph.ainvoke(case, self.config))

    async def answer(self, answer: Any) -> dict[str, Any] | None:
        result = await self.graph.ainvoke(Command(resume=answer), self.config)
        return await self._question(result) if "__interrupt__" in result else None

    async def case(self) -> CaseState:
        return CaseState.model_validate((await self.graph.aget_state(self.config)).values)

    def actions(self) -> list[str]:
        return [event.action for event in self.audit.events(RID)]

    async def _question(self, result: dict[str, Any]) -> dict[str, Any]:
        [question] = result["__interrupt__"]
        value: dict[str, Any] = question.value
        return value


def _bound(node: Callable[..., Any], deps: Deps) -> Callable[[CaseState], Any]:
    async def step(case: CaseState) -> dict[str, Any]:
        result: dict[str, Any] = await node(case, deps)
        return result

    return step


@pytest.fixture
def review(deps_factory: Callable[..., Deps]) -> Review:
    return Review(deps_factory())


def _answer(outcome: str = "approve", level: str = "medium", reviewer: str = "reviewer-1", **more: Any) -> dict[str, Any]:
    return {"outcome": outcome, "risk_level": level, "decided_by": reviewer} | more


@pytest.mark.anyio
async def test_the_run_stops_for_a_reviewer_before_any_decision(review: Review) -> None:
    question = await review.start(_case())

    assert question == {"kind": "human_review", "request_id": RID, "suggested_risk_level": "medium", "flags": 1}
    case = await review.case()
    assert case.decision is None
    assert case.request.status is RequestStatus.READY_FOR_REVIEW
    assert review.actions() == []  # nothing recorded until the reviewer answers


@pytest.mark.anyio
async def test_the_reviewers_decision_submits_the_request(review: Review) -> None:
    await review.start(_case())

    assert await review.answer(_answer()) is None

    case = await review.case()
    assert case.decision is not None
    assert (case.decision.outcome, case.decision.risk_level, case.decision.decided_by) == ("approve", RiskLevel.MEDIUM, "reviewer-1")
    assert case.request.status is RequestStatus.SUBMITTED
    assert case.report is not None
    assert not case.report.is_draft
    assert review.actions() == ["decision_submitted"]


@pytest.mark.anyio
async def test_an_override_needs_a_reason_and_is_audited(review: Review) -> None:
    await review.start(_case())

    question = await review.answer(_answer(level="low"))
    assert question is not None
    assert "overriding the suggested risk level needs a reason" in question["error"]
    assert await review.answer(_answer(level="low", override_reason="Owner verified in person")) is None

    [overridden, submitted] = review.audit.events(RID)
    assert (overridden.action, overridden.old_value, overridden.new_value, overridden.reason) == ("risk_level_overridden", "medium", "low", "Owner verified in person")
    assert (submitted.action, submitted.new_value) == ("decision_submitted", "submitted (approve)")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ("approve", "the answer must give outcome, risk_level and decided_by"),
        ({"outcome": "approve", "risk_level": "medium"}, "decided_by: Field required"),
        (_answer(reviewer="   "), "decided_by: String should have at least 1 character"),
        (_answer(outcome="maybe"), "outcome: Input should be"),
        (_answer(colour="blue"), "colour: Extra inputs are not permitted"),
        (_answer(second_reviewer="reviewer-2"), "set by the system, not the reviewer: second_reviewer"),  # no self-made second review
        (_answer(suggested_risk_level="low"), "set by the system, not the reviewer: suggested_risk_level"),
    ],
)
async def test_an_answer_that_breaks_a_review_rule_is_sent_back_with_the_error(review: Review, answer: Any, error: str) -> None:
    await review.start(_case())

    question = await review.answer(answer)

    assert question is not None
    assert question["kind"] == "human_review"
    assert error in question["error"]
    assert (await review.case()).decision is None
    assert review.actions() == []


@pytest.mark.anyio
async def test_a_high_risk_approval_waits_for_a_second_different_reviewer(review: Review) -> None:
    await review.start(_case(RiskLevel.HIGH))

    question = await review.answer(_answer(level="high"))
    assert question == {"kind": "second_review", "request_id": RID, "first_reviewer": "reviewer-1", "outcome": "approve", "risk_level": "high"}
    assert review.actions() == []  # not in effect yet

    for answer, error in (({"reviewer": "reviewer-1"}, "the second reviewer must be a different person"), ({"name": "reviewer-2"}, "reviewer: Field required"), ("yes", "the answer must name the reviewer")):
        question = await review.answer(answer)
        assert question is not None
        assert question["kind"] == "second_review"
        assert error in question["error"]

    assert await review.answer({"reviewer": "reviewer-2"}) is None
    case = await review.case()
    assert case.decision is not None
    assert case.decision.second_reviewer == "reviewer-2"
    assert case.request.status is RequestStatus.SUBMITTED
    assert review.actions() == ["second_review_approved", "decision_submitted"]


@pytest.mark.anyio
async def test_a_high_risk_rejection_needs_no_second_reviewer(review: Review) -> None:
    await review.start(_case(RiskLevel.HIGH))

    assert await review.answer(_answer(outcome="reject", level="high")) is None

    assert (await review.case()).request.status is RequestStatus.SUBMITTED


@pytest.mark.anyio
async def test_without_a_tier_from_the_rules_the_suggestion_is_high_never_low(review: Review) -> None:
    question = await review.start(_case(tier=None))

    assert question["suggested_risk_level"] == "high"
    question_after = await review.answer(_answer(level="low"))
    assert question_after is not None
    assert "needs a reason" in question_after["error"]  # treating it as low is an override


@pytest.mark.anyio
async def test_the_decision_node_does_nothing_without_a_decision_in_effect(deps_factory: Callable[..., Deps]) -> None:
    deps = deps_factory()
    pending = _case(RiskLevel.HIGH).model_copy(update={"decision": Decision(request_id=RID, outcome=DecisionOutcome.APPROVE, suggested_risk_level=RiskLevel.HIGH, risk_level=RiskLevel.HIGH, decided_by="reviewer-1", decided_at=datetime(2026, 12, 2, tzinfo=UTC))})

    assert await decision.run(_case(), deps) == {}
    assert await decision.run(pending, deps) == {}  # still awaiting its second reviewer
    assert deps.audit.events(RID) == []


@pytest.mark.anyio
async def test_the_second_reviewer_may_send_the_decision_back_with_a_reason(review: Review) -> None:
    await review.start(_case(RiskLevel.HIGH))
    await review.answer(_answer(level="high"))

    for answer, error in (({"reviewer": "reviewer-2", "approve": False}, "sending a decision back needs a reason"), ({"reviewer": "reviewer-1", "approve": False, "reason": "No"}, "the second reviewer must be a different person")):
        question = await review.answer(answer)
        assert question is not None
        assert error in question["error"]

    assert await review.answer({"reviewer": "reviewer-2", "approve": False, "reason": " Owner not verified "}) is None  # the node ends

    case = await review.case()
    assert case.decision is None  # nothing decided: the graph turns back to the first review
    assert case.returned_reviews == [ReturnedReview(first_reviewer="reviewer-1", outcome=DecisionOutcome.APPROVE, risk_level=RiskLevel.HIGH, returned_by="reviewer-2", reason="Owner not verified")]
    [event] = review.audit.events(RID)
    assert (event.action, event.user_id, event.old_value, event.reason) == ("second_review_returned", "reviewer-2", "approve at high risk by reviewer-1", "Owner not verified")


@pytest.mark.anyio
async def test_the_first_review_shows_a_return_and_counts_only_open_flags(review: Review) -> None:
    returned = ReturnedReview(first_reviewer="reviewer-1", outcome=DecisionOutcome.APPROVE, risk_level=RiskLevel.HIGH, returned_by="reviewer-2", reason="Owner not verified")
    case = _case(RiskLevel.HIGH)
    cleared = case.flags[0].model_copy(update={"status": FlagStatus.CLEARED, "cleared_reason": "Explained"})

    question = await review.start(case.model_copy(update={"returned_reviews": [returned], "flags": [cleared]}))

    assert question == {"kind": "human_review", "request_id": RID, "suggested_risk_level": "high", "flags": 0, "returned_by": "reviewer-2", "returned_reason": "Owner not verified"}
