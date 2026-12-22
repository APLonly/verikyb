"""The admin's overall reports and exports, from summaries, audit events, chat messages and model
calls written straight into the test database, so every figure has a known answer: counts by
status, decision and risk tier, turnaround, overrides, weeks, analysts and reviewers, spend per
request; the requests CSV (formula-safe) and the chat export, each export recorded."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, insert, select, text
from sqlalchemy.exc import DBAPIError

from verikyb.agents.runner import open_pipeline
from verikyb.audit.log import AuditLog
from verikyb.case import CaseState, CaseView, RunFailure
from verikyb.chat.assistant import REFUSAL, UNANSWERED
from verikyb.chat.history import ChatHistory
from verikyb.db.schema import admin_events, request_summaries
from verikyb.llm.gateway import LLMUnavailableError
from verikyb.models import ChatMessage, ChatRole, Decision, DecisionOutcome, KYBRequest, Persona, RequestStatus, RiskCategory, RiskFlag, RiskLevel, Tab, Workspace
from verikyb.observability.spend import SPEND, Call, NewPrice, SpendContext, SpendLedger
from verikyb.overview import OverviewReports, RequestSummaries
from verikyb.settings import Settings, SourceMode

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)  # a Monday
CONFIG = Path(__file__).resolve().parents[2] / "config"


@pytest.fixture
def reports(db_engine: Engine) -> OverviewReports:
    return OverviewReports(db_engine, now=lambda: NOW)


def _summary(db_engine: Engine, request_id: str, *, created: datetime, by: str = "analyst-1", status: str = "ready_for_review", submitted: datetime | None = None, **values: Any) -> None:
    row = {
        "request_id": request_id,
        "customer_name": f"Company {request_id}",
        "company_number": None,
        "jurisdiction": "GB",
        "created_by": by,
        "created_at": created,
        "status": "submitted" if submitted else status,
        "suggested_risk": "medium",
        "decided_risk": None,
        "outcome": None,
        "overridden": False,
        "override_reason": None,
        "decided_by": None,
        "second_reviewer": None,
        "submitted_at": submitted,
        "sent_back": 0,
        "flags": 0,
        "open_flags": 0,
        "failed_step": None,
        "updated_at": NOW,
    }
    with db_engine.begin() as connection:
        connection.execute(insert(request_summaries).values(**(row | values)))


def _decided(db_engine: Engine, request_id: str, created: datetime, hours: float, *, by: str = "reviewer-1", tier: str = "medium", suggested: str = "medium", outcome: str = "approve", analyst: str = "analyst-1") -> None:
    _summary(db_engine, request_id, created=created, by=analyst, submitted=created + timedelta(hours=hours), decided_risk=tier, suggested_risk=suggested, outcome=outcome, overridden=tier != suggested, decided_by=by)


# The report


def test_counts_turnaround_and_overrides_cover_the_periods_requests(reports: OverviewReports, db_engine: Engine) -> None:
    _decided(db_engine, "KYB-01", NOW - timedelta(days=3), hours=2)
    _decided(db_engine, "KYB-02", NOW - timedelta(days=2), hours=10, tier="high")  # suggested medium: an override
    _decided(db_engine, "KYB-03", NOW - timedelta(days=1), hours=30)
    _summary(db_engine, "KYB-04", created=NOW - timedelta(hours=5))  # waiting for review
    _summary(db_engine, "KYB-05", created=NOW - timedelta(hours=4), status="agents_running", failed_step="screening_agent")
    _decided(db_engine, "KYB-06", NOW - timedelta(days=60), hours=1)  # before the period

    report = reports.report(30)

    assert (report.created, report.submitted, report.open, report.failed) == (5, 3, 2, 1)
    assert (report.median_hours, report.mean_hours) == (10.0, 14.0)
    assert (report.overrides, report.override_rate) == (1, 0.333)
    assert {row.key: row.count for row in report.by_status} == {"submitted": 3, "ready_for_review": 1, "agents_running": 1}
    assert [row.model_dump() for row in report.by_outcome] == [{"key": "approve", "count": 3}]
    assert [(row.tier, row.suggested, row.decided) for row in report.by_risk] == [("low", 0, 0), ("medium", 5, 2), ("high", 0, 1)]


def test_an_empty_period_reports_nothing_rather_than_failing(reports: OverviewReports) -> None:
    report = reports.report(7)

    assert (report.created, report.median_hours, report.override_rate, report.spend_per_request_usd) == (0, None, None, None)
    assert len(report.by_week) == 2  # the weeks of the period still listed, empty


def test_every_week_of_the_period_is_listed_by_its_monday(reports: OverviewReports, db_engine: Engine) -> None:
    _decided(db_engine, "KYB-01", datetime(2026, 12, 10, 9, tzinfo=UTC), hours=24 * 5)  # created Thu 10th, decided Tue 15th
    _summary(db_engine, "KYB-02", created=datetime(2026, 12, 21, 8, tzinfo=UTC))

    weeks = reports.report(14).by_week

    assert [(w.week, w.created, w.submitted) for w in weeks] == [("2026-12-07", 1, 0), ("2026-12-14", 0, 1), ("2026-12-21", 1, 0)]


def test_analysts_and_reviewers_each_get_their_own_row(db_engine: Engine) -> None:
    now = datetime.now(UTC)  # the audit log records at the real time, so the report has to run up to it
    _decided(db_engine, "KYB-01", now - timedelta(days=2), hours=4, analyst="asha", by="ravi")
    _decided(db_engine, "KYB-02", now - timedelta(days=2), hours=8, analyst="asha", by="ravi", tier="low")
    _summary(db_engine, "KYB-03", created=now - timedelta(days=1), by="ben")
    audit = AuditLog(db_engine)
    audit.record("KYB-01", "asha", Persona.ANALYST, "answer_edited", target="nature_of_business", reason="per the register")
    audit.record("KYB-02", "ravi", Persona.REVIEWER, "flag_cleared", target="FLAG-1", reason="explained")
    audit.record("KYB-02", "mia", Persona.REVIEWER, "second_review_returned", target="decision", reason="look again")
    audit.record("KYB-02", "mia", Persona.REVIEWER, "second_review_approved", target="decision")

    report = OverviewReports(db_engine).report(30)

    analysts = {p.user: (p.created, p.submitted, p.median_hours, p.answers_corrected) for p in report.analysts}
    reviewers = {p.user: (p.decisions, p.overrides, p.second_reviews, p.sent_back, p.flags_cleared) for p in report.reviewers}
    assert analysts == {"asha": (2, 2, 6.0, 1), "ben": (1, 0, None, 0)}
    assert reviewers == {"ravi": (2, 1, 0, 0, 1), "mia": (0, 0, 2, 1, 0)}


def test_spend_counts_every_call_ever_made_for_the_periods_requests(reports: OverviewReports, db_engine: Engine) -> None:
    _summary(db_engine, "KYB-01", created=NOW - timedelta(days=1))
    _summary(db_engine, "KYB-02", created=NOW - timedelta(days=1))
    _summary(db_engine, "KYB-03", created=NOW - timedelta(days=200))  # not the period's
    ledger = SpendLedger(db_engine, now=lambda: NOW)
    for request, cost in (("KYB-01", 0.30), ("KYB-02", 0.10), ("KYB-03", 5.0), ("KYB-01", None)):
        token = SPEND.set(SpendContext("analyst-1", "pipeline", request))
        try:
            ledger.record(Call("extraction", "m", 10, 10, cost, streamed=False, seconds=1))
        finally:
            SPEND.reset(token)

    report = reports.report(30)

    assert report.spend_usd == pytest.approx(0.40)
    assert report.spend_per_request_usd == pytest.approx(0.20)
    assert report.unpriced_calls == 1


# The summaries


def _view(decision: Decision | None = None, status: RequestStatus = RequestStatus.READY_FOR_REVIEW, failed: str | None = None) -> CaseView:
    request = KYBRequest(request_id="KYB-01", customer_name="Ardent Freight Services Ltd", jurisdiction="GB", status=status, risk_tier=RiskLevel.MEDIUM, created_by="asha", created_at=NOW - timedelta(days=1))
    flag = RiskFlag(flag_id="FLAG-1", rule_id="R-3.2", category=RiskCategory.SCREENING, severity=RiskLevel.HIGH, title="Director shared with a sanctioned company", evidence_ids=["companies_house:1:officers"], policy_citations=["internal#POL-3.2"])
    case = CaseState(request=request, decision=decision, flags=[flag])
    return CaseView(case=case, waiting_for=None, failed=RunFailure(step=failed, error="boom") if failed else None)


def test_a_summary_holds_the_request_as_it_stands_and_follows_its_changes(db_engine: Engine) -> None:
    summaries = RequestSummaries(db_engine, now=lambda: NOW)
    summaries.write(_view(failed="screening_agent"))
    AuditLog(db_engine).record("KYB-01", "ravi", Persona.REVIEWER, "decision_submitted", target="status")
    decision = Decision(request_id="KYB-01", outcome=DecisionOutcome.APPROVE, suggested_risk_level=RiskLevel.MEDIUM, risk_level=RiskLevel.HIGH, override_reason="sanctioned director", decided_by="ravi", decided_at=NOW)
    summaries.write(_view(decision, status=RequestStatus.SUBMITTED))

    with db_engine.connect() as connection:
        [row] = connection.execute(select(request_summaries)).mappings().all()

    assert (row["status"], row["suggested_risk"], row["decided_risk"], row["outcome"], row["overridden"], row["override_reason"]) == ("submitted", "medium", "high", "approve", True, "sanctioned director")
    assert (row["decided_by"], row["flags"], row["open_flags"], row["failed_step"]) == ("ravi", 1, 1, None)
    assert row["submitted_at"] is not None  # from the audit log's decision_submitted


def test_a_summary_that_cannot_be_written_never_fails_the_run(caplog: pytest.LogCaptureFixture) -> None:
    broken = RequestSummaries(create_engine("postgresql+psycopg://nobody:nothing@127.0.0.1:1/none", connect_args={"connect_timeout": 1}))

    broken.write(_view())  # does not raise

    assert "could not be written" in caplog.text


# The exports


def test_the_requests_csv_has_the_periods_requests_their_spend_and_no_formulas(reports: OverviewReports, db_engine: Engine) -> None:
    _decided(db_engine, "KYB-01", NOW - timedelta(days=1), hours=3)
    _summary(db_engine, "KYB-02", created=NOW - timedelta(hours=2), customer_name='=HYPERLINK("http://evil.example")')
    _summary(db_engine, "KYB-03", created=NOW - timedelta(days=90))
    SpendLedger(db_engine, now=lambda: NOW).set_price(NewPrice(model="m", input_usd_per_million=1, output_usd_per_million=0, effective_from=date(2026, 1, 1)), by="admin-1")

    lines = reports.requests_csv(30, by="admin-1").splitlines()

    assert lines[0].startswith("request_id,customer_name,company_number,jurisdiction,created_by,created_at,status")
    assert [line.split(",")[0] for line in lines[1:]] == ["KYB-01", "KYB-02"]
    assert ",3.0," in lines[1]  # hours to the decision
    assert "'=HYPERLINK" in lines[2]  # text, never run as a formula


def test_the_chat_export_pairs_each_question_with_its_answer_and_says_what_kind_it_was(reports: OverviewReports, db_engine: Engine) -> None:
    history = ChatHistory(db_engine)

    def message(message_id: str, role: ChatRole, content: str, reply_to: str | None = None, evidence: list[str] | None = None) -> ChatMessage:
        return ChatMessage(message_id=message_id, request_id="KYB-01", workspace=Workspace.CUSTOMER, tab=Tab.PROFILE, role=role, content=content, evidence_ids=evidence or [], user_id="asha" if role is ChatRole.USER else "assistant", created_at=NOW - timedelta(hours=1), reply_to=reply_to)

    history.add(message("q1", ChatRole.USER, "Who are the directors?"))
    history.add(message("a1", ChatRole.ASSISTANT, "Eleanor Marsh [companies_house:1:officers].", "q1", ["companies_house:1:officers"]))
    history.add(message("q2", ChatRole.USER, "What is the weather?"))
    history.add(message("a2", ChatRole.ASSISTANT, REFUSAL, "q2"))
    history.add(message("q3", ChatRole.USER, "And the owners?"))  # not answered yet
    history.add(message("q4", ChatRole.USER, "What colour is the logo?"))
    history.add(message("a4", ChatRole.ASSISTANT, UNANSWERED, "q4"))

    lines = [json.loads(line) for line in reports.chat_jsonl(30, by="admin-1")]

    assert [(line["question"], line["answer_kind"]) for line in lines] == [("Who are the directors?", "answered"), ("What is the weather?", "refused: no evidence"), ("And the owners?", "unanswered"), ("What colour is the logo?", "not answered, no model")]
    assert lines[0]["evidence_ids"] == ["companies_house:1:officers"]
    assert (lines[2]["answer"], lines[2]["answered_at"]) == (None, None)
    assert lines[0]["asked_by"] == "asha"


def test_each_export_is_recorded_and_the_record_cannot_be_rewritten(reports: OverviewReports, db_engine: Engine) -> None:
    reports.requests_csv(30, by="admin-1")
    list(reports.chat_jsonl(7, by="boss"))

    with db_engine.connect() as connection:
        recorded = [(row["actor"], row["action"], row["details"]) for row in connection.execute(select(admin_events).order_by(admin_events.c.seq)).mappings()]
    assert recorded == [("admin-1", "requests_exported", {"days": 30, "rows": 0}), ("boss", "chat_exported", {"days": 7, "questions": 0})]
    with pytest.raises(DBAPIError, match="append-only"), db_engine.begin() as connection:
        connection.execute(text("DELETE FROM admin_events"))


# Kept up to date by the pipeline


@pytest.mark.anyio
async def test_the_pipeline_summarises_a_request_behind_each_change_with_nobody_waiting(tmp_path: Path, db_engine: Engine) -> None:
    async with open_pipeline(_settings(tmp_path), llm=NoModel()) as pipeline:
        view = await pipeline.start("Calder & Finch Payments Ltd", "GB", "99000105", [], "asha")
        await pipeline.settled()
        row = _row(db_engine, "KYB-01")
        assert (row["status"], row["created_by"], row["suggested_risk"], row["open_flags"]) == ("ready_for_review", "asha", "medium", len(view.case.flags))

        await pipeline.clear_flag("KYB-01", view.case.flags[0].flag_id, "Explained by the customer", "ravi")
        await pipeline.settled()

    row = _row(db_engine, "KYB-01")
    assert (row["flags"], row["open_flags"]) == (len(view.case.flags), len(view.case.flags) - 1)


@pytest.mark.anyio
async def test_a_request_without_a_summary_gets_one_when_a_report_asks(tmp_path: Path, db_engine: Engine) -> None:
    async with open_pipeline(_settings(tmp_path), llm=NoModel()) as pipeline:
        await pipeline.start("Calder & Finch Payments Ltd", "GB", "99000105", [], "asha")
        await pipeline.settled()
        with db_engine.begin() as connection:
            connection.execute(text("DELETE FROM request_summaries"))  # as for a request made before the reports

        assert await pipeline.summarise_missing() == 1
        assert await pipeline.summarise_missing() == 0

    assert _row(db_engine, "KYB-01")["status"] == "ready_for_review"


def _row(db_engine: Engine, request_id: str) -> Any:
    with db_engine.connect() as connection:
        return connection.execute(select(request_summaries).where(request_summaries.c.request_id == request_id)).mappings().one()


def _settings(tmp_path: Path) -> Settings:
    return Settings(sources=SourceMode.REPLAY, config_dir=CONFIG, fixtures_dir=CONFIG.parent / "data" / "fixtures", sanctions_dir=tmp_path / "lists", sanctions_lists=[], state_dir=tmp_path / "state")


class NoModel:
    async def complete(self, *args: Any, **kwargs: Any) -> Any:
        raise LLMUnavailableError("no model in this test")
