"""ReportWriter: the summary, the due diligence report and the insights.

The reasoning model writes from a fenced fact sheet in which every fact carries its evidence ID,
and must cite those IDs; the critic then removes anything it cannot back. Without a model, the
report is assembled from the facts in code, so a request is never left without one. Either way,
checks that could not run or were withheld are named in the summary: a gap is never silence.
"""

from datetime import UTC, datetime
from typing import Any

from verikyb.agents.deps import Deps
from verikyb.agents.tools import as_json
from verikyb.case import CaseState, registry_source, screening_summary_id
from verikyb.graph.ownership import Holding, OwnershipAnalysis
from verikyb.guardrails.injection import as_data
from verikyb.guardrails.output_checks import FIGURES
from verikyb.llm.gateway import LLMUnavailableError, ModelTask
from verikyb.llm.prompts import prompt_messages
from verikyb.llm.structured import complete_structured
from verikyb.models import CitedFigure, Claim, DomainModel, Evidence, Insight, InsightKind, Report, ReportSection, Source
from verikyb.resolution.matcher import display_name

SECTIONS = ("Identity and registration", "Ownership and control", "Screening and adverse media", "Financials", "Risk assessment")
FINANCIAL_PERIODS = 3


class DraftInsight(DomainModel):
    kind: InsightKind
    text: str
    figures: list[CitedFigure] = []
    evidence_ids: list[str]


class ReportDraft(DomainModel):
    summary: str
    sections: list[ReportSection]
    insights: list[DraftInsight] = []


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    unavailable = []
    try:
        messages = prompt_messages("report", as_data("case facts", as_json(facts(case))))
        draft = await complete_structured(deps.llm, ModelTask.REASONING, messages, ReportDraft)
    except LLMUnavailableError as error:
        draft = _from_facts(case)
        unavailable.append(f"report writer: {error}; report assembled from the facts")
    report = Report(
        request_id=case.request.request_id,
        version=case.report.version + 1 if case.report else 1,
        generated_at=datetime.now(UTC),
        summary=draft.summary,
        sections=draft.sections,
    )
    cited = [d for d in draft.insights if d.evidence_ids]  # one citing nothing is never shown
    insights = [Insight(insight_id=f"INS-{number}", kind=d.kind, text=d.text, figures=d.figures, evidence_ids=d.evidence_ids) for number, d in enumerate(cited, 1)]
    return {"report": report, "insights": insights, "unavailable": unavailable}


def facts(case: CaseState) -> dict[str, Any]:
    """The fact sheet the model writes from: every fact with the evidence IDs behind it."""
    customer = case.customer
    return {
        "request": {"id": case.request.request_id, "customer_name": case.request.customer_name, "jurisdiction": case.request.jurisdiction, "suggested_risk_tier": case.request.risk_tier},
        "customer": customer.model_dump(mode="json", exclude={"field_sources"}) if customer else None,
        "customer_evidence": customer.field_sources if customer else {},
        "officers": [{"name": display_name(r.officer.name), "role": r.officer.role, "other_companies": [a.company_name for a in r.other_appointments]} for r in case.officers],
        "ownership": case.ownership.model_dump(mode="json", exclude={"parties", "edges"}) if case.ownership else None,
        "ownership_evidence": _edge_ids(case.ownership),
        "searches": [{"evidence_id": e.evidence_id, "result": e.excerpt} for e in _searches(case)],
        "screening_hits": [h.model_dump(mode="json") for h in case.screening_hits],
        "adverse_media": [m.model_dump(mode="json") for m in case.media],
        "financials": [y.model_dump(mode="json") for y in case.financials],
        "parent_financials": [y.model_dump(mode="json") for y in case.parent_financials],
        "ratios": [r.model_dump(mode="json") for r in case.ratios],
        "document_issues": [i.model_dump(mode="json") for i in case.document_issues],
        "risk_flags": [f.model_dump(mode="json") for f in case.flags],
        "not_available": case.unavailable,
        "withheld": case.withheld,
    }


def _from_facts(case: CaseState) -> ReportDraft:
    """The report without a model: the same sections, each claim citing its evidence."""
    claims = (_identity(case), _ownership(case), _screening(case), _financials(case), [Claim(text=f"{f.severity.upper()}: {f.title}.", evidence_ids=f.evidence_ids) for f in case.flags])
    sections = [ReportSection(title=title, claims=found) for title, found in zip(SECTIONS, claims, strict=True) if found]
    name = case.registry.name if case.registry else case.request.customer_name
    summary = f"{name}: the rules engine suggests a {case.request.risk_tier or 'pending'} risk tier with {len(case.flags)} risk flag{'' if len(case.flags) == 1 else 's'}."
    if case.unavailable:
        summary += f" Not available: {'; '.join(case.unavailable)}."
    if case.withheld:
        summary += f" Withheld: {'; '.join(case.withheld)}."
    summary += " This report was assembled from the case facts without a language model."
    return ReportDraft(summary=summary, sections=sections)


def _identity(case: CaseState) -> list[Claim]:
    registry, customer = case.registry, case.customer
    if registry is None:
        return []
    profile = f"{registry_source(case.request.jurisdiction)}:{registry.number}:profile"
    sources = customer.field_sources if customer else {}
    incorporated = f", incorporated {registry.incorporated_on}" if registry.incorporated_on else ""
    claims = [Claim(text=f"{registry.name} is registered under number {registry.number}{incorporated}, status {registry.status}.", evidence_ids=sources.get("legal_name") or [profile])]
    if customer and customer.frn:
        claims.append(Claim(text=f"FCA register: FRN {customer.frn}, {customer.fca_status or 'status not recorded'}.", evidence_ids=sources.get("frn", [])))
    return claims


def _ownership(case: CaseState) -> list[Claim]:
    analysis = case.ownership
    if analysis is None:
        return []
    every = _edge_ids(analysis)
    claims = [Claim(text=f"{h.name} holds {h.min_pct:g}-{h.max_pct:g}% ({h.status.replace('_', ' ')}).", evidence_ids=_holding_ids(analysis, h) or every) for h in analysis.holdings]
    claims += [Claim(text=f"Circular ownership: {' -> '.join(cycle)}.", evidence_ids=every) for cycle in analysis.cycles]
    return claims


def _screening(case: CaseState) -> list[Claim]:
    # What was screened against which lists, as recorded: "no match" alone would overstate a
    # search that missed lists.
    summary_id = screening_summary_id(case.request.request_id)
    claims = [Claim(text=f"Sanctions and PEP screening: {e.excerpt}.", evidence_ids=[summary_id]) for e in case.evidence if e.evidence_id == summary_id]
    claims += [Claim(text=f"{h.screened_name} ({h.party_role}) against {h.matched_name} on {h.list_name}: {h.adjudication.replace('_', ' ')}.", evidence_ids=h.evidence_ids) for h in case.screening_hits]
    reported = [m for m in case.media if m.adverse is not False]
    claims += [Claim(text=f"{'Adverse' if m.adverse else 'Unassessed'} news about {m.subject}: {m.title} ({m.outlet}).", evidence_ids=m.evidence_ids) for m in reported]
    news = [e.evidence_id for e in _searches(case) if e.source is Source.NEWS]
    if not reported and news:
        claims.append(Claim(text=f"No adverse news found in {len(news)} news search{'' if len(news) == 1 else 'es'}.", evidence_ids=news))
    return claims


def _financials(case: CaseState) -> list[Claim]:
    claims = []
    for year in case.financials[:FINANCIAL_PERIODS]:
        reported = [(name, figure) for name in FIGURES if (figure := getattr(year, name))]
        if reported:
            text = ", ".join(f"{name.replace('_', ' ')} {figure.value:,} {year.currency}" for name, figure in reported)
            claims.append(Claim(text=f"Period ending {year.period_end}: {text}.", evidence_ids=sorted({figure.evidence_id for _, figure in reported})))
    return claims


def _edge_ids(analysis: OwnershipAnalysis | None) -> list[str]:
    return sorted({i for edge in analysis.edges for i in edge.evidence_ids}) if analysis else []


def _holding_ids(analysis: OwnershipAnalysis, holding: Holding) -> list[str]:
    """The evidence of the ownership records along the holding's own paths."""
    named = {name for path in holding.paths for name in path}
    on_path = {party.party_id for party in analysis.parties if party.name in named}
    return sorted({i for edge in analysis.edges if edge.owner_id in on_path and edge.owned_id in on_path for i in edge.evidence_ids})


def _searches(case: CaseState) -> list[Evidence]:
    """The records of searches that ran, so a search that found nothing can be cited."""
    summary_id = screening_summary_id(case.request.request_id)
    return [e for e in case.evidence if e.evidence_id == summary_id or e.evidence_id.startswith(f"{Source.NEWS}:search:")]
