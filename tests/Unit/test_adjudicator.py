from pathlib import Path
from typing import Any

import pytest
from litellm.types.llms.openai import AllMessageValues
from pydantic import ValidationError

from verikyb.config import EntityMatching, load_thresholds
from verikyb.guardrails.injection import DATA_RULE
from verikyb.llm.gateway import LLMResult, LLMUnavailableError, ModelTask
from verikyb.resolution.adjudicator import MatchDecision, adjudicate, confirmed_by_adjudicator, match_decision

LIMITS = EntityMatching(auto_accept=0.92, margin=0.05, review=0.75, adjudicator_confidence=0.8)
REQUEST = '{"customer_name": "Ardent Freight Services Ltd", "jurisdiction": "GB"}'
CANDIDATE = '{"number": "99000103", "name": "ARDENT FREIGHT SERVICES LIMITED", "status": "active"}'


class ScriptedLLM:
    """Answers with the given replies in order, or fails like a model that is down."""

    def __init__(self, *replies: str, down: bool = False) -> None:
        self._replies = list(replies)
        self._down = down
        self.requests: list[dict[str, Any]] = []

    async def complete(
        self,
        task: ModelTask,
        messages: list[AllMessageValues],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResult:
        self.requests.append({"task": task, "messages": list(messages)})
        if self._down:
            raise LLMUnavailableError("no reasoning model answered (APIConnectionError)")
        return LLMResult(content=self._replies.pop(0), model="scripted", input_tokens=None, output_tokens=None, cost_usd=None)


def verdict(same: bool, confidence: float) -> str:
    return f'{{"same_entity": {str(same).lower()}, "confidence": {confidence}, "explanation": "Name and number agree."}}'


@pytest.mark.parametrize(
    ("best", "runner_up", "decision"),
    [
        (1.0, 0.0, MatchDecision.ACCEPT),  # the company number matched
        (0.92, 0.0, MatchDecision.ACCEPT),  # exactly at auto_accept
        (0.97, 0.92, MatchDecision.ACCEPT),  # exactly the margin ahead
        (0.91, 0.0, MatchDecision.ADJUDICATE),
        (0.75, 0.0, MatchDecision.ADJUDICATE),  # exactly at review
        (0.74, 0.0, MatchDecision.ASK_ANALYST),  # too weak
        (0.98, 0.95, MatchDecision.ASK_ANALYST),  # strong, but too close to another candidate
        (0.85, 0.84, MatchDecision.ASK_ANALYST),
        (1.0, 1.0, MatchDecision.ASK_ANALYST),  # two candidates with the same name
    ],
)
def test_only_a_clear_match_is_taken_and_unclear_ones_are_never_guessed(best: float, runner_up: float, decision: MatchDecision) -> None:
    assert match_decision(best, runner_up, LIMITS) is decision


def test_the_bands_come_from_config(config_dir: Path) -> None:
    limits = load_thresholds(config_dir).entity_matching

    assert limits.review < limits.auto_accept
    assert match_decision(limits.auto_accept, 0.0, limits) is MatchDecision.ACCEPT
    assert match_decision(limits.review, 0.0, limits) is MatchDecision.ADJUDICATE


def test_review_cannot_be_above_auto_accept() -> None:
    with pytest.raises(ValidationError, match="review must not be above auto_accept"):
        EntityMatching(auto_accept=0.8, margin=0.05, review=0.9, adjudicator_confidence=0.8)


@pytest.mark.anyio
async def test_the_adjudicator_sees_both_records_fenced_as_data() -> None:
    llm = ScriptedLLM(verdict(True, 0.95))

    result = await adjudicate(llm, REQUEST, CANDIDATE)

    assert result.same_entity
    system, user = llm.requests[0]["messages"]
    assert llm.requests[0]["task"] == ModelTask.REASONING
    assert DATA_RULE in system["content"]
    assert '<data source="kyb request">' in user["content"]
    assert '<data source="registry candidate">' in user["content"]
    assert "ARDENT" not in system["content"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("same", "confidence", "confirmed"),
    [(True, 0.95, True), (True, 0.8, True), (True, 0.79, False), (False, 0.99, False)],
)
async def test_only_a_confident_same_entity_verdict_confirms_the_match(same: bool, confidence: float, confirmed: bool) -> None:
    llm = ScriptedLLM(verdict(same, confidence))

    assert await confirmed_by_adjudicator(llm, REQUEST, CANDIDATE, LIMITS) is confirmed


@pytest.mark.anyio
async def test_with_no_model_the_analyst_decides() -> None:
    assert await confirmed_by_adjudicator(ScriptedLLM(down=True), REQUEST, CANDIDATE, LIMITS) is False


@pytest.mark.anyio
async def test_answers_that_never_fit_the_verdict_leave_it_to_the_analyst() -> None:
    llm = ScriptedLLM('{"same_entity": "yes"}', '{"same_entity": true, "confidence": 2, "explanation": "x"}')

    assert await confirmed_by_adjudicator(llm, REQUEST, CANDIDATE, LIMITS) is False
