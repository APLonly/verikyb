"""HumanReview: the graph stops here until a reviewer decides.

`interrupt` saves the case and pauses; the reviewer's answer resumes it. An answer that breaks a
review rule (an override without a reason, a missing field) is sent back with the error. A
high-risk approval waits for a second, different reviewer before it takes effect; the second
reviewer is only ever taken from that later answer, never from the first. The second reviewer
may instead send the decision back, with a reason: the node then ends with the return recorded,
and the graph comes back here for a new first review.

On resume the node runs again from the top, with each answered `interrupt` returning its answer:
so before its last `interrupt` it does nothing but ask and validate, and nothing is repeated.
"""

from datetime import UTC, datetime
from typing import Any, Self

from langgraph.types import interrupt
from pydantic import ValidationError, model_validator

from verikyb.agents.deps import Deps
from verikyb.case import CaseState, HumanReviewPause, ReturnedReview, SecondReviewPause, interrupt_payload
from verikyb.models import Decision, DomainModel, FlagStatus, Persona, RiskLevel
from verikyb.models.request import Reviewer

SET_BY_CODE = ("request_id", "suggested_risk_level", "decided_at", "second_reviewer")


class SecondReview(DomainModel):
    """The second reviewer's answer: sign the decision off, or send it back with a reason."""

    reviewer: Reviewer
    approve: bool = True
    reason: str | None = None

    @model_validator(mode="after")
    def _reason_to_send_back(self) -> Self:
        if not self.approve and not (self.reason or "").strip():
            raise ValueError("sending a decision back needs a reason")
        return self


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    request = case.request
    suggested = request.risk_tier or RiskLevel.HIGH  # without a tier from the rules, never low
    returned = case.returned_reviews[-1] if case.returned_reviews else None
    first_question = HumanReviewPause(
        request_id=request.request_id,
        suggested_risk_level=suggested,
        flags=sum(flag.status is FlagStatus.OPEN for flag in case.flags),
        returned_by=returned.returned_by if returned else None,
        returned_reason=returned.reason if returned else None,
    )
    decision = None
    while decision is None:
        answer = interrupt(interrupt_payload(first_question))
        error: str | None
        if not isinstance(answer, dict):
            error = "the answer must give outcome, risk_level and decided_by"
        elif taken := sorted(set(answer) & set(SET_BY_CODE)):
            error = f"set by the system, not the reviewer: {', '.join(taken)}"
        else:
            decision, error = _validated(Decision, {**answer, "request_id": request.request_id, "suggested_risk_level": suggested, "decided_at": datetime.now(UTC)})
        first_question = first_question.model_copy(update={"error": error})

    second_question = SecondReviewPause(request_id=request.request_id, first_reviewer=decision.decided_by, outcome=decision.outcome, risk_level=decision.risk_level)
    while decision.awaiting_second_review:
        answer = interrupt(interrupt_payload(second_question))
        review, error = _validated(SecondReview, answer) if isinstance(answer, dict) else (None, "the answer must name the reviewer")
        if review and review.reviewer == decision.decided_by:
            review, error = None, "the second reviewer must be a different person"
        if review and not review.approve:
            return _send_back(case, decision, review, deps)
        if review:
            signed, error = _validated(Decision, {**decision.model_dump(), "second_reviewer": review.reviewer})
            decision = signed or decision
        second_question = second_question.model_copy(update={"error": error})
    return {"decision": decision}


def _send_back(case: CaseState, decision: Decision, review: SecondReview, deps: Deps) -> dict[str, Any]:
    """Records the return; after the last `interrupt`, so this runs once."""
    assert review.reason is not None
    returned = ReturnedReview(first_reviewer=decision.decided_by, outcome=decision.outcome, risk_level=decision.risk_level, returned_by=review.reviewer, reason=review.reason.strip())
    deps.audit.record(case.request.request_id, review.reviewer, Persona.REVIEWER, "second_review_returned", target="decision", old_value=f"{decision.outcome} at {decision.risk_level} risk by {decision.decided_by}", reason=returned.reason)
    return {"returned_reviews": [*case.returned_reviews, returned]}


def _validated[M: DomainModel](model: type[M], fields: dict[str, Any]) -> tuple[M | None, str | None]:
    """The answer as `model`, or why it breaks a review rule."""
    try:
        return model.model_validate(fields), None
    except ValidationError as error:
        return None, "; ".join(f"{'.'.join(map(str, e['loc'])) or 'decision'}: {e['msg'].removeprefix('Value error, ')}" for e in error.errors())
