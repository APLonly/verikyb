"""The due diligence report as one view model, rendered twice: as the page (templates/report.html,
through the web app) and as the PDF (pdf.py). Both read the same `ReportView`, and every text that
needs any working out (the state line, the decision, statuses, figures, times) is worked out here,
once, so the page and the PDF cannot disagree.
"""

from datetime import datetime

from verikyb.case import CaseView, ConfirmEntityPause
from verikyb.config import Questionnaire
from verikyb.models import CitedFigure, Claim, DomainModel, Evidence, FlagStatus, RequestStatus, RiskLevel, Source, most_severe_first
from verikyb.wording import EVIDENCE, plain_note, policy_section

MISSING_RECORD = "Cited, but the case holds no record of it"


class FlagLine(DomainModel):
    severity: RiskLevel
    title: str
    rule_id: str
    policy: list[str]
    status: str  # "Open", or "Cleared: <the reviewer's reason>"
    evidence_ids: list[str]


class InsightLine(DomainModel):
    kind: str
    text: str
    figures: str | None  # the numbers the text relies on
    evidence_ids: list[str]


class AnswerLine(DomainModel):
    question: str
    value: str  # "-" when there is none
    status: str  # how it was answered: by the agents (with source and confidence), by the analyst, or not yet
    evidence_ids: list[str]


class SectionView(DomainModel):
    title: str
    claims: list[Claim]  # a claim without evidence is shown as unsupported


class EvidenceLine(DomainModel):
    evidence_id: str
    source: str
    locator: str
    excerpt: str
    retrieved: str  # UTC, or empty for a citation with no record behind it


class NoteGroup(DomainModel):
    title: str
    lines: list[str]


class ReportView(DomainModel):
    request_id: str
    customer_name: str
    company_number: str | None
    jurisdiction: str
    written: bool  # False: no report yet, and `not_written` says why
    not_written: str | None
    version: int  # 0 before a report is written
    generated: str | None  # UTC
    is_draft: bool  # until the decision is submitted; the file's name and the state line say so
    state: str  # the line under the title: awaiting a decision, or the decision submitted
    decided_by: str | None
    real_firm: bool  # shown as automated signals, not findings
    suggested_risk: RiskLevel | None
    summary: str
    sections: list[SectionView]
    flags: list[FlagLine]
    insights: list[InsightLine]
    answers: list[AnswerLine]
    notes: list[NoteGroup]  # removed by the critic, not available, withheld: listed, never dropped
    evidence: list[EvidenceLine]  # everything cited above, in order of first citation

    @property
    def filename(self) -> str:
        return f"{self.request_id}-due-diligence-v{self.version}{'-draft' if self.is_draft else ''}.pdf"


def report_view(view: CaseView, questionnaire: Questionnaire) -> ReportView:
    case, report, decision = view.case, view.case.report, view.case.decision
    request = case.request
    # Draft until the decision is submitted, whatever the report's own flag says.
    is_draft = report is None or report.is_draft or request.status is not RequestStatus.SUBMITTED
    texts = {question.id: question.text for question in questionnaire.questions}
    sections = [SectionView(title=s.title, claims=s.claims) for s in report.sections] if report else []
    flags = [FlagLine(severity=f.severity, title=f.title, rule_id=f.rule_id, policy=[policy_section(c) for c in f.policy_citations], status=f"Cleared: {f.cleared_reason}" if f.status is FlagStatus.CLEARED else "Open", evidence_ids=f.evidence_ids) for f in most_severe_first(case.flags)]
    insights = [InsightLine(kind=_label(i.kind), text=i.text, figures=_figures(i.figures), evidence_ids=i.evidence_ids) for i in case.insights]
    answers = [AnswerLine(question=texts.get(a.question_id, a.question_id), value=a.value or "-", status=_answered(a.status, a.source, a.confidence), evidence_ids=a.evidence_ids) for a in case.answers]
    cited = [i for s in sections for c in s.claims for i in c.evidence_ids]
    cited += [i for flag in flags for i in flag.evidence_ids]
    cited += [i for insight in insights for i in insight.evidence_ids]
    cited += [i for answer in answers for i in answer.evidence_ids]
    known = {e.evidence_id: e for e in case.evidence}
    evidence = [_evidence(i, known.get(i)) for i in dict.fromkeys(cited)]
    notes = [NoteGroup(title=title, lines=lines) for title, lines in (("Removed by the critic", case.critic_notes), ("Checks not completed", [plain_note(note) for note in case.unavailable]), ("Withheld", case.withheld)) if lines]
    if is_draft:
        state = "Awaiting a decision: this report is not final yet."
    else:
        assert decision is not None
        state = f"Submitted: {_label(decision.outcome).lower()} at {decision.risk_level} risk."
    by = None
    if decision is not None:
        by = f"Decided by {decision.decided_by}" + (f", signed off by {decision.second_reviewer}" if decision.second_reviewer else "") + (f"; risk level changed because: {decision.override_reason}" if decision.override_reason else "")
    return ReportView(
        request_id=request.request_id,
        customer_name=case.registry.name if case.registry else request.customer_name,
        company_number=case.registry.number if case.registry else request.company_number,
        jurisdiction=request.jurisdiction,
        written=report is not None,
        not_written=None if report else _why_not_written(view),
        version=report.version if report else 0,
        generated=_when(report.generated_at) if report else None,
        is_draft=is_draft,
        state=state,
        decided_by=by,
        real_firm=bool(case.customer and not case.customer.is_synthetic),
        suggested_risk=request.risk_tier,
        summary=report.summary if report else "",
        sections=sections,
        flags=flags,
        insights=insights,
        answers=answers,
        notes=notes,
        evidence=evidence,
    )


def _why_not_written(view: CaseView) -> str:
    if view.failed:
        return f"No report: the run stopped at {view.failed.step.replace('_', ' ')} before it was written."
    if isinstance(view.waiting_for, ConfirmEntityPause):
        return "No report yet: the analyst first picks the company in the registry."
    return "The agents have not written the report yet."


def _evidence(evidence_id: str, record: Evidence | None) -> EvidenceLine:
    if record is None:
        return EvidenceLine(evidence_id=evidence_id, source="none", locator="", excerpt=MISSING_RECORD, retrieved="")
    return EvidenceLine(evidence_id=evidence_id, source=EVIDENCE[record.source], locator=record.locator, excerpt=record.excerpt, retrieved=_when(record.retrieved_at))


def _figures(figures: list[CitedFigure]) -> str | None:
    return "; ".join(f"{f.name.replace('_', ' ')}{f' {f.period_end}' if f.period_end else ''} = {f.value}" for f in figures) or None


def _answered(status: str, source: Source | None, confidence: float | None) -> str:
    text = _label(status)
    if source:
        text += f", from {EVIDENCE[source]}"
    if confidence is not None:
        text += f", confidence {confidence:.2f}"
    return text


def _label(value: str) -> str:
    return value.replace("_", " ").capitalize()


def _when(value: datetime) -> str:
    return value.strftime("%d %b %Y %H:%M UTC")
