"""HumanReview: the graph stops here until a reviewer decides.

`interrupt` saves the case and pauses; the reviewer's answer resumes it. An answer that breaks a
review rule (an override without a reason, a missing field) is sent back with the error. A
high-risk approval waits for a second, different reviewer before it takes effect; the second
reviewer is only ever taken from that later answer, never from the first.

On resume the node runs again from the top, with each answered `interrupt` returning its answer:
so it does nothing but ask and validate, and nothing is repeated.
"""

from datetime import UTC, datetime
from typing import Any

from langgraph.types import interrupt
from pydantic import ValidationError

from verikyb.agents.deps import Deps
from verikyb.case import CaseState
from verikyb.models import Decision, RiskLevel

HUMAN_REVIEW = "human_review"
SECOND_REVIEW = "second_review"
SET_BY_CODE = ("request_id", "suggested_risk_level", "decided_at", "second_reviewer")


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    request = case.request
    suggested = request.risk_tier or RiskLevel.HIGH  # without a tier from the rules, never low
    question: dict[str, Any] = {"kind": HUMAN_REVIEW, "request_id": request.request_id, "suggested_risk_level": suggested.value, "flags": len(case.flags)}
    decision: Decision | None = None
    error: str | None
    while decision is None:
        answer = interrupt(question)
        if not isinstance(answer, dict):
            error = "the answer must give outcome, risk_level and decided_by"
        elif taken := sorted(set(answer) & set(SET_BY_CODE)):
            error = f"set by the system, not the reviewer: {', '.join(taken)}"
        else:
            decision, error = _validated({**answer, "request_id": request.request_id, "suggested_risk_level": suggested, "decided_at": datetime.now(UTC)})
        question = {**question, "error": error}

    second: dict[str, Any] = {"kind": SECOND_REVIEW, "request_id": request.request_id, "first_reviewer": decision.decided_by}
    while decision.awaiting_second_review:
        answer = interrupt(second)
        reviewer = answer.get("reviewer") if isinstance(answer, dict) else None
        if reviewer is None:
            signed, error = None, "the answer must name the reviewer"
        else:
            signed, error = _validated({**decision.model_dump(), "second_reviewer": reviewer})
        decision = signed or decision
        second = {**second, "error": error}
    return {"decision": decision}


def _validated(fields: dict[str, Any]) -> tuple[Decision | None, str | None]:
    """The decision, or why the answer breaks a review rule."""
    try:
        return Decision.model_validate(fields), None
    except ValidationError as error:
        return None, "; ".join(f"{'.'.join(map(str, e['loc'])) or 'decision'}: {e['msg'].removeprefix('Value error, ')}" for e in error.errors())
