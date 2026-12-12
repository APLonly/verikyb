"""Which registry candidate is the requested company: taken, adjudicated by the LLM, or left to a person. Never a guess: a match is taken only when the score is clear, or when the adjudicator is confident; everything else goes to the analyst."""

from enum import StrEnum

from verikyb.config import EntityMatching
from verikyb.guardrails.injection import as_data
from verikyb.llm.gateway import LLM, LLMUnavailableError, ModelTask
from verikyb.llm.prompts import prompt_messages
from verikyb.llm.structured import complete_structured
from verikyb.models import Confidence, DomainModel


class MatchDecision(StrEnum):
    ACCEPT = "accept"  # a clear match: taken without asking
    ADJUDICATE = "adjudicate"  # borderline: the LLM adjudicator decides, or else the analyst
    ASK_ANALYST = "ask_analyst"  # too weak, or too close to another candidate: a person picks


class MatchVerdict(DomainModel):
    same_entity: bool
    confidence: Confidence
    explanation: str


def match_decision(best: float, runner_up: float, limits: EntityMatching) -> MatchDecision:
    """What to do with the best candidate, from its score and the next best's (0 if none). Two candidates within the margin go to the analyst: the adjudicator sees one candidate at a time, so it cannot tell them apart."""
    gap = round(best - runner_up, 9)
    if gap < limits.margin or best < limits.review:
        return MatchDecision.ASK_ANALYST
    if best >= limits.auto_accept:
        return MatchDecision.ACCEPT
    return MatchDecision.ADJUDICATE


async def adjudicate(llm: LLM, request: str, candidate: str) -> MatchVerdict:
    """The reasoning model's verdict on one request and one registry candidate, both fenced."""
    data = f"{as_data('kyb request', request)}\n{as_data('registry candidate', candidate)}"
    messages = prompt_messages("entity_adjudication", data)
    return await complete_structured(llm, ModelTask.REASONING, messages, MatchVerdict)


async def confirmed_by_adjudicator(llm: LLM, request: str, candidate: str, limits: EntityMatching) -> bool:
    """True only when the adjudicator says "same entity" with enough confidence. A "no", a low confidence or no model answering all leave the choice to the analyst."""
    try:
        verdict = await adjudicate(llm, request, candidate)
    except LLMUnavailableError:
        return False
    return verdict.same_entity and verdict.confidence >= limits.adjudicator_confidence
