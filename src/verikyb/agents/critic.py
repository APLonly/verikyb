"""Critic: removes report claims and insights that the evidence does not support.

The checks are in `guardrails.output_checks`: a claim must cite evidence in the case file, and
every number it states must be backed by what it cites; an insight must cite case evidence too,
quoting only numbers that match a computed figure or ratio, in its figures and its words. Everything removed
is listed in the critic's notes, which the reviewer sees, as is any fact elsewhere in the case
that cites evidence the case does not hold. Then the request goes up for review.
"""

import asyncio
from typing import Any

from verikyb.agents.deps import Deps
from verikyb.case import CaseState
from verikyb.guardrails.output_checks import backing, claim_problem, computed_values, insight_problem, insight_text_problem
from verikyb.models import RequestStatus


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    known = {evidence.evidence_id for evidence in case.evidence}
    backed = backing(case)
    notes, sections = [], []
    report = case.report
    if report is None:
        notes.append("No report was written")
    else:
        for section in report.sections:
            kept = []
            for claim in section.claims:
                if problem := claim_problem(claim, backed):
                    notes.append(f"Removed from '{section.title}', as {problem}: {claim.text}")
                else:
                    kept.append(claim)
            if kept:
                sections.append(section.model_copy(update={"claims": kept}))
        if not sections:
            notes.append("No claim in the report is backed by evidence; only the summary remains")
    computed = computed_values(case)
    insights = []
    for insight in case.insights:
        if problem := insight_problem(insight, known, computed) or insight_text_problem(insight, backed):
            notes.append(f"Removed insight '{insight.text}': {problem}")
        else:
            insights.append(insight)
    outside_report = case.model_copy(update={"report": None, "insights": []})  # those are checked above
    if unresolved := outside_report.unresolved_citations():
        notes.append(f"Cited but not in the case file: {', '.join(unresolved)}")

    request = case.request
    await asyncio.to_thread(deps.audit.record, request.request_id, request.created_by, request.created_as, "status_changed", target="status", old_value=request.status, new_value=RequestStatus.READY_FOR_REVIEW)
    return {
        "report": report.model_copy(update={"sections": sections}) if report else None,
        "insights": insights,
        "critic_notes": notes,
        "request": request.model_copy(update={"status": RequestStatus.READY_FOR_REVIEW}),
    }
