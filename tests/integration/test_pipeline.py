"""The whole pipeline, offline: a request runs to the reviewer's pause, survives a restart, and is
resumed to a decision, through the runner and through the `verikyb` command."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from litellm.types.llms.openai import AllMessageValues
from pydantic import ValidationError

from verikyb import cli
from verikyb.agents import runner
from verikyb.agents.graph import STEPS, checkpoint_serializer
from verikyb.agents.runner import Pipeline, WrongStepError, open_pipeline
from verikyb.case import CaseState, ConfirmEntityPause, HumanReviewPause, SecondReviewPause
from verikyb.config import Question
from verikyb.llm.gateway import LLMResult, LLMUnavailableError, ModelTask
from verikyb.models import Adjudication, DecisionOutcome, FlagStatus, RequestStatus, RiskLevel
from verikyb.services import Services
from verikyb.settings import Settings

from .conftest import TODAY, NoGuidance, NoModel


class ScriptedModel:
    """Confirms the screening hit, finds every article adverse, describes the business and writes a
    report with one claim the evidence does not back. Anything else gets no answer."""

    async def complete(self, task: ModelTask, messages: list[AllMessageValues], *, tools: list[dict[str, Any]] | None = None, response_format: dict[str, Any] | None = None) -> LLMResult:
        schema = response_format["json_schema"]["name"] if response_format else None
        if schema == "Verdicts":
            content = json.dumps({"verdicts": [{"list_name": "synthetic", "list_entry_id": "SYN-0001", "adjudication": "true_match", "rationale": "Kasimir Vondrel directs both."}]})
        elif schema == "Assessments":
            listing = json.loads(str(messages[-1]["content"]).split("\n", 1)[1].rsplit("\n", 1)[0])
            content = json.dumps({"articles": [{"url": a["url"], "adverse": True, "category": "sanctions", "summary": a["title"]} for a in listing]})
        elif schema == "NatureOfBusiness":
            content = json.dumps({"nature_of_business": "Freight forwarding.", "evidence_ids": ["companies_house:99000103:profile"]})
        elif schema == "ReportDraft":
            claims = [{"text": "Registered in England.", "evidence_ids": ["companies_house:99000103:profile"]}, {"text": "The company is highly profitable.", "evidence_ids": []}]
            content = json.dumps({"summary": "Ardent Freight Services Ltd, a freight forwarder.", "sections": [{"title": "Identity and registration", "claims": claims}]})
        elif schema is None and tools:
            content = ""  # the screening loop: no tool calls, so the code screens every party
        else:
            raise LLMUnavailableError(f"no scripted answer for {schema}")
        return LLMResult(content=content, model="scripted", input_tokens=None, output_tokens=None, cost_usd=None)


def _pipeline(settings: Settings, services: Services, llm: Any = None) -> Any:
    return open_pipeline(settings, llm=llm or NoModel(), services=services, today=TODAY)


def _actions(pipeline: Pipeline, request_id: str) -> list[str]:
    """The trail of what happened, without the usage each run records."""
    return [event.action for event in pipeline.deps.audit.events(request_id) if event.action != "run_usage"]


@pytest.mark.anyio
async def test_request_pauses_for_review_and_resumes_to_a_decision(settings: Settings, services: Services) -> None:
    async with _pipeline(settings, services, ScriptedModel()) as pipeline:
        paused = await pipeline.start("Ardent Freight Services Ltd", "GB", None, [], "analyst-1")

        case = paused.case
        flags = {flag.rule_id: flag for flag in case.flags}
        assert paused.waiting_for is not None
        assert paused.waiting_for.kind == "human_review"
        assert case.decision is None  # nothing decided before the reviewer answers
        assert case.request.status is RequestStatus.READY_FOR_REVIEW
        assert case.request.risk_tier is RiskLevel.HIGH
        assert case.screening_hits[0].adjudication is Adjudication.TRUE_MATCH
        assert flags["screening.shared_director"].policy_citations[0] == "verikyb-internal-risk-policy#POL-3.2"
        assert "media.adverse" in flags
        assert any("highly profitable" in note for note in case.critic_notes)

        done = await pipeline.resume(case.request.request_id, "human_review", {"outcome": "reject", "risk_level": "high", "decided_by": "reviewer-1"})

        assert done.waiting_for is None
        assert done.case.request.status is RequestStatus.SUBMITTED
        assert done.case.report is not None
        assert not done.case.report.is_draft
        actions = _actions(pipeline, case.request.request_id)
        assert (actions[0], actions[-1]) == ("request_created", "decision_submitted")
        assert actions.count("status_changed") == 2  # agents running, then ready for review
        assert [e.action for e in pipeline.deps.audit.events(case.request.request_id)].count("run_usage") == 2  # the run to review, and the one resumed to the decision


@pytest.mark.anyio
async def test_a_paused_run_survives_a_restart(settings: Settings, services: Services) -> None:
    async with _pipeline(settings, services) as first:
        paused = await first.start("Calder & Finch Payments Ltd", "GB", "99000105", [], "analyst-1")
    assert paused.waiting_for is not None

    async with _pipeline(settings, services) as second:  # a new process: only the files remain
        reloaded = await second.load("KYB-01")
        assert reloaded.waiting_for == paused.waiting_for
        assert reloaded.case == paused.case

        done = await second.resume("KYB-01", "human_review", {"outcome": "approve", "risk_level": "medium", "decided_by": "reviewer-1"})
        assert done.case.request.status is RequestStatus.SUBMITTED
        assert second.create("Larkfield Ventures Ltd", "GB", None, "analyst-1").request_id == "KYB-02"


@pytest.mark.anyio
async def test_the_progress_callback_hears_each_step_before_the_pause(settings: Settings, services: Services) -> None:
    heard: list[str] = []

    async def progress(step: str) -> None:
        heard.append(step)

    async with _pipeline(settings, services) as pipeline:
        request = pipeline.create("Calder & Finch Payments Ltd", "GB", "99000105", "analyst-1")
        await pipeline.run(request, [], progress)

    assert heard == [name for name, _ in STEPS[: STEPS.index(next(s for s in STEPS if s[0] == "human_review"))]]


@pytest.mark.anyio
async def test_an_unclear_match_pauses_for_the_analyst_then_runs_on(settings: Settings, services: Services) -> None:
    async with _pipeline(settings, services) as pipeline:
        paused = await pipeline.start("Ardent Freight Services Ltd", "GB", "99000101", [], "analyst-1")  # Larkfield's number
        assert paused.waiting_for is not None
        assert isinstance(paused.waiting_for, ConfirmEntityPause)

        [offered] = [candidate.number for candidate in paused.waiting_for.candidates]

        resumed = await pipeline.resume("KYB-01", "confirm_entity", offered)

    assert resumed.waiting_for is not None
    assert resumed.waiting_for.kind == "human_review"
    assert resumed.case.registry is not None
    assert resumed.case.registry.number == offered == "99000101"  # the analyst's choice is taken


@pytest.mark.anyio
async def test_a_high_risk_approval_goes_to_a_second_reviewer(settings: Settings, services: Services) -> None:
    async with _pipeline(settings, services) as pipeline:
        paused = await pipeline.start("Quillon Trade Finance Ltd", "GB", "99000102", [], "analyst-1")
        assert paused.case.request.risk_tier is RiskLevel.HIGH

        waiting = await pipeline.resume("KYB-01", "human_review", {"outcome": "approve", "risk_level": "high", "decided_by": "reviewer-1"})
        assert waiting.waiting_for == SecondReviewPause(request_id="KYB-01", first_reviewer="reviewer-1", outcome=DecisionOutcome.APPROVE, risk_level=RiskLevel.HIGH)
        assert waiting.case.request.status is RequestStatus.READY_FOR_REVIEW

        done = await pipeline.resume("KYB-01", "second_review", {"reviewer": "reviewer-2"})

        assert done.case.request.status is RequestStatus.SUBMITTED
        assert _actions(pipeline, "KYB-01")[-2:] == ["second_review_approved", "decision_submitted"]


@pytest.mark.anyio
async def test_an_answer_for_another_step_or_request_is_refused(settings: Settings, services: Services) -> None:
    async with _pipeline(settings, services) as pipeline:
        await pipeline.start("Calder & Finch Payments Ltd", "GB", "99000105", [], "analyst-1")

        with pytest.raises(WrongStepError, match="not waiting for second_review; it is waiting for human_review"):
            await pipeline.resume("KYB-01", "second_review", {"reviewer": "reviewer-2"})
        with pytest.raises(LookupError, match="no request KYB-09"):
            await pipeline.load("KYB-09")
        await pipeline.resume("KYB-01", "human_review", {"outcome": "reject", "risk_level": "medium", "decided_by": "reviewer-1"})
        with pytest.raises(WrongStepError, match="it is waiting for nothing"):
            await pipeline.resume("KYB-01", "human_review", {"outcome": "approve", "risk_level": "medium", "decided_by": "reviewer-1"})


@pytest.mark.anyio
async def test_without_the_synthetic_company_list_the_pipeline_does_not_start(settings: Settings, services: Services, tmp_path: Any) -> None:
    empty = settings.model_copy(update={"fixtures_dir": tmp_path / "fixtures"})

    with pytest.raises(FileNotFoundError, match="make data"):
        async with _pipeline(empty, services):
            pass


def test_a_checkpoint_revives_only_the_case_files_own_types() -> None:
    serializer = checkpoint_serializer()
    question = Question(id="x", section="identity", text="t", customer_input=True)

    assert serializer.loads_typed(serializer.dumps_typed(RiskLevel.HIGH)) is RiskLevel.HIGH
    assert serializer.loads_typed(serializer.dumps_typed(question)) == question.model_dump()  # data, not an object


def test_the_graph_has_its_fourteen_steps_in_order() -> None:
    names = [name for name, _ in STEPS]

    assert len(names) == len(set(names)) == 14
    assert (names[0], names[-2], names[-1]) == ("intake", "human_review", "decision")
    assert CaseState.model_fields  # the state the graph checkpoints


# The command line


@pytest.fixture
def offline_cli(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """`verikyb` on the test settings, without a model or the policy search's model download."""

    @asynccontextmanager
    async def offline(given: Settings) -> AsyncIterator[Pipeline]:
        services = Services.from_settings(given)
        services.policy_search = NoGuidance()
        try:
            async with runner.open_pipeline(given, llm=NoModel(), services=services, today=TODAY) as pipeline:
                yield pipeline
        finally:
            await services.aclose()

    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "open_pipeline", offline)


@pytest.mark.usefixtures("offline_cli")
def test_verikyb_run_pauses_and_review_resumes_it_to_a_decision(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["run", "Calder & Finch Payments Ltd", "--number", "99000105"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("KYB-01  Calder & Finch Payments Ltd  |  status: ready_for_review  |  suggested risk: MEDIUM")
    assert "verikyb review KYB-01 --decision" in out

    assert cli.main(["review", "KYB-01", "--decision", "approve", "--risk-level", "low", "--reviewer", "reviewer-1"]) == 1  # each call a new process
    rejected = capsys.readouterr()
    assert "Previous answer rejected: " in rejected.out
    assert rejected.err == "error: answer rejected: decision: overriding the suggested risk level needs a reason\n"

    assert cli.main(["review", "KYB-01", "--decision", "approve", "--risk-level", "low", "--reviewer", "reviewer-1", "--reason", "Accounts since filed"]) == 0
    out = capsys.readouterr().out
    assert "status: submitted" in out
    assert "approve at low risk by reviewer-1 (override: Accounts since filed)" in out
    assert "Due diligence report (v1)" in out  # no longer a draft


@pytest.mark.usefixtures("offline_cli")
def test_verikyb_reports_a_command_it_cannot_do(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["show", "KYB-09"]) == 1
    assert capsys.readouterr().err == "error: no request KYB-09\n"

    with pytest.raises(SystemExit):
        cli.main(["run", "Calder & Finch Payments Ltd", "--documents", "missing.pdf"])
    assert "no such file: missing.pdf" in capsys.readouterr().err


@pytest.mark.usefixtures("offline_cli")
def test_verikyb_refuses_a_request_without_a_name(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["run", ""]) == 1
    assert capsys.readouterr().err.startswith("error: customer_name: String should have at least 1 character")


@pytest.mark.usefixtures("offline_cli")
def test_verikyb_says_how_to_build_a_missing_demo_set(settings: Settings, tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: settings.model_copy(update={"fixtures_dir": tmp_path / "fixtures"}))

    assert cli.main(["show", "KYB-01"]) == 1
    assert "run `make data`" in capsys.readouterr().err


# Sending back, clearing flags, and a run that stopped


@pytest.mark.anyio
async def test_a_decision_sent_back_returns_to_the_first_review(settings: Settings, services: Services) -> None:
    async with _pipeline(settings, services) as pipeline:
        await pipeline.start("Quillon Trade Finance Ltd", "GB", "99000102", [], "analyst-1")
        await pipeline.resume("KYB-01", "human_review", {"outcome": "approve", "risk_level": "high", "decided_by": "reviewer-1"})

        returned = await pipeline.resume("KYB-01", "second_review", {"reviewer": "reviewer-2", "approve": False, "reason": "Circular ownership not explained"})

        assert isinstance(returned.waiting_for, HumanReviewPause)
        assert (returned.waiting_for.returned_by, returned.waiting_for.returned_reason) == ("reviewer-2", "Circular ownership not explained")
        assert returned.case.decision is None
        done = await pipeline.resume("KYB-01", "human_review", {"outcome": "reject", "risk_level": "high", "decided_by": "reviewer-1"})
        assert done.case.request.status is RequestStatus.SUBMITTED
        assert len(done.case.returned_reviews) == 1
        assert _actions(pipeline, "KYB-01")[-2:] == ["second_review_returned", "decision_submitted"]


@pytest.mark.anyio
async def test_a_reviewer_clears_a_flag_with_a_reason_before_deciding(settings: Settings, services: Services) -> None:
    async with _pipeline(settings, services) as pipeline:
        paused = await pipeline.start("Calder & Finch Payments Ltd", "GB", "99000105", [], "analyst-1")
        [flag] = paused.case.flags
        assert isinstance(paused.waiting_for, HumanReviewPause)
        assert paused.waiting_for.flags == 1

        cleared = await pipeline.clear_flag("KYB-01", flag.flag_id, " Accounts filed on 2026-07-02 ", "reviewer-1")

        assert isinstance(cleared.waiting_for, HumanReviewPause)  # paused again, for the decision
        assert cleared.waiting_for.flags == 0
        [after] = cleared.case.flags
        assert (after.status, after.cleared_reason) == (FlagStatus.CLEARED, "Accounts filed on 2026-07-02")
        assert cleared.case.request.risk_tier is RiskLevel.MEDIUM  # the rules' suggestion stands
        [event] = pipeline.deps.audit.events("KYB-01")[-1:]
        assert (event.action, event.target, event.user_id, event.reason) == ("flag_cleared", flag.flag_id, "reviewer-1", "Accounts filed on 2026-07-02")

        with pytest.raises(LookupError, match=f"no open flag {flag.flag_id}"):
            await pipeline.clear_flag("KYB-01", flag.flag_id, "again", "reviewer-1")
        done = await pipeline.resume("KYB-01", "human_review", {"outcome": "approve", "risk_level": "medium", "decided_by": "reviewer-1"})
        assert done.case.request.status is RequestStatus.SUBMITTED


@pytest.mark.anyio
async def test_a_flag_is_cleared_only_with_a_reason_and_only_before_the_decision(settings: Settings, services: Services) -> None:
    async with _pipeline(settings, services) as pipeline:
        paused = await pipeline.start("Quillon Trade Finance Ltd", "GB", "99000102", [], "analyst-1")
        flag_id = paused.case.flags[0].flag_id

        with pytest.raises(ValidationError, match="a cleared flag needs a reason"):
            await pipeline.clear_flag("KYB-01", flag_id, "   ", "reviewer-1")
        await pipeline.resume("KYB-01", "human_review", {"outcome": "approve", "risk_level": "high", "decided_by": "reviewer-1"})
        with pytest.raises(WrongStepError, match="waiting for second_review"):
            await pipeline.clear_flag("KYB-01", flag_id, "Explained", "reviewer-1")


class FlakyNews:
    """A news search that fails in a way no node expects, until it is mended."""

    def __init__(self, news: Any) -> None:
        self.news, self.broken = news, True

    async def search(self, name: str) -> Any:
        if self.broken:
            raise RuntimeError("news service changed its format")
        return await self.news.search(name)


@pytest.mark.anyio
async def test_a_run_that_stops_on_an_error_says_where_survives_a_restart_and_can_be_retried(settings: Settings, services: Services, news: Any) -> None:
    flaky = FlakyNews(news)
    async with open_pipeline(settings, llm=NoModel(), services=services, news=flaky, today=TODAY) as first:
        stopped = await first.start("Calder & Finch Payments Ltd", "GB", "99000105", [], "analyst-1")

        assert stopped.failed is not None
        assert stopped.failed.step == "adverse_media_agent"
        assert "news service changed its format" in stopped.failed.error
        assert stopped.waiting_for is None
        assert stopped.case.request.status is RequestStatus.AGENTS_RUNNING
        [event] = [e for e in first.deps.audit.events("KYB-01") if e.action == "run_failed"]
        assert (event.target, event.reason) == ("adverse_media_agent", "RuntimeError: news service changed its format")
        assert "verikyb retry KYB-01" in cli.render(stopped, settings)

    flaky.broken = False
    async with open_pipeline(settings, llm=NoModel(), services=services, news=flaky, today=TODAY) as second:  # a restart
        reloaded = await second.load("KYB-01")
        assert reloaded.failed == stopped.failed

        retried = await second.retry("KYB-01")

        assert retried.failed is None
        assert isinstance(retried.waiting_for, HumanReviewPause)
        with pytest.raises(WrongStepError, match="has not stopped: it is waiting for human_review"):
            await second.retry("KYB-01")


@pytest.mark.usefixtures("offline_cli")
def test_verikyb_clears_a_flag_and_a_second_reviewer_sends_back(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["run", "Quillon Trade Finance Ltd", "--number", "99000102"]) == 0
    capsys.readouterr()

    assert cli.main(["clear-flag", "KYB-01", "FLAG-1", "--reviewer", "reviewer-1", "--reason", "Holding company explained"]) == 0
    assert "[cleared: Holding company explained]" in capsys.readouterr().out
    assert cli.main(["review", "KYB-01", "--decision", "approve", "--risk-level", "high", "--reviewer", "reviewer-1"]) == 0
    assert "verikyb second-review KYB-01" in capsys.readouterr().out
    assert cli.main(["second-review", "KYB-01", "--reviewer", "reviewer-2", "--send-back"]) == 1  # no reason
    assert "sending a decision back needs a reason" in capsys.readouterr().err

    assert cli.main(["second-review", "KYB-01", "--reviewer", "reviewer-2", "--send-back", "--reason", "Cycle unexplained"]) == 0

    out = capsys.readouterr().out
    assert "approve at high risk by reviewer-1, sent back by reviewer-2: Cycle unexplained" in out
    assert "Sent back by reviewer-2: Cycle unexplained." in out
