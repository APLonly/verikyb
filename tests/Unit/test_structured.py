from typing import Any

import pytest
from litellm.types.llms.openai import AllMessageValues
from pydantic import Field

from verikyb.llm.gateway import LLMResult, LLMUnavailableError, ModelTask
from verikyb.llm.structured import StructuredOutputError, complete_structured, json_schema_format
from verikyb.models import DomainModel

PROMPT: list[AllMessageValues] = [{"role": "user", "content": "Are these the same company?"}]


class Verdict(DomainModel):
    same_entity: bool
    rationale: str = Field(min_length=1)


class ScriptedLLM:
    """Answers with the given replies in order and keeps every request it was sent."""

    def __init__(self, *replies: str) -> None:
        self._replies = list(replies)
        self.requests: list[dict[str, Any]] = []

    async def complete(
        self,
        task: ModelTask,
        messages: list[AllMessageValues],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResult:
        self.requests.append({"task": task, "messages": list(messages), "response_format": response_format})
        return LLMResult(
            content=self._replies.pop(0),
            model="scripted",
            input_tokens=None,
            output_tokens=None,
            cost_usd=None,
        )


GOOD = '{"same_entity": true, "rationale": "Same name and company number."}'


@pytest.mark.anyio
async def test_a_valid_answer_becomes_the_model_object() -> None:
    llm = ScriptedLLM(GOOD)

    verdict = await complete_structured(llm, ModelTask.REASONING, PROMPT, Verdict)

    assert verdict == Verdict(same_entity=True, rationale="Same name and company number.")
    assert llm.requests[0]["task"] == ModelTask.REASONING
    assert llm.requests[0]["response_format"] == json_schema_format(Verdict)


def test_the_response_format_is_the_models_json_schema_with_no_extra_fields() -> None:
    response_format = json_schema_format(Verdict)

    assert response_format["type"] == "json_schema"
    assert response_format["json_schema"]["name"] == "Verdict"
    schema = response_format["json_schema"]["schema"]
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"same_entity", "rationale"}


@pytest.mark.anyio
@pytest.mark.parametrize("fence", ["```json\n{}\n```", "```\n{}\n```", "  ```json\n{}\n```  "])
async def test_a_markdown_code_fence_around_the_json_is_removed(fence: str) -> None:
    llm = ScriptedLLM(fence.replace("{}", GOOD))

    verdict = await complete_structured(llm, ModelTask.REASONING, PROMPT, Verdict)

    assert verdict.same_entity


@pytest.mark.anyio
async def test_a_bad_answer_gets_one_retry_that_shows_the_model_its_error() -> None:
    llm = ScriptedLLM('{"same_entity": "perhaps"}', GOOD)

    verdict = await complete_structured(llm, ModelTask.REASONING, PROMPT, Verdict)

    assert verdict.same_entity
    retry = llm.requests[1]["messages"]
    assert retry[:1] == PROMPT
    assert retry[1] == {"role": "assistant", "content": '{"same_entity": "perhaps"}'}
    assert "did not match the schema" in retry[2]["content"]
    assert "rationale" in retry[2]["content"]  # the validation error names the missing field
    assert PROMPT == [{"role": "user", "content": "Are these the same company?"}]  # unchanged


@pytest.mark.anyio
async def test_answers_that_never_fit_raise_an_error_callers_already_handle() -> None:
    llm = ScriptedLLM("not json", '{"same_entity": true, "extra": 1, "rationale": "x"}')

    with pytest.raises(StructuredOutputError, match="no valid Verdict after 2 attempts"):
        await complete_structured(llm, ModelTask.REASONING, PROMPT, Verdict)

    assert len(llm.requests) == 2
    assert issubclass(StructuredOutputError, LLMUnavailableError)
