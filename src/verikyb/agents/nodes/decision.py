"""Decision: records the reviewer's decision, submits the request and writes the audit trail."""

from typing import Any

from verikyb.agents.deps import Deps
from verikyb.case import CaseState
from verikyb.models import Persona, RequestStatus


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    decision, request = case.decision, case.request
    if decision is None or decision.awaiting_second_review:
        return {}  # nothing takes effect without a reviewer, or a second one when it needs one
    rid = request.request_id
    if decision.is_override:
        deps.audit.record(rid, decision.decided_by, Persona.REVIEWER, "risk_level_overridden", target="risk_level", old_value=decision.suggested_risk_level, new_value=decision.risk_level, reason=decision.override_reason)
    if decision.second_reviewer:
        deps.audit.record(rid, decision.second_reviewer, Persona.REVIEWER, "second_review_approved", target="decision", new_value=decision.outcome)
    deps.audit.record(rid, decision.decided_by, Persona.REVIEWER, "decision_submitted", target="status", old_value=request.status, new_value=f"{RequestStatus.SUBMITTED} ({decision.outcome})", reason=decision.override_reason)
    return {
        "request": request.model_copy(update={"status": RequestStatus.SUBMITTED}),
        "report": case.report.model_copy(update={"is_draft": False}) if case.report else None,
    }
