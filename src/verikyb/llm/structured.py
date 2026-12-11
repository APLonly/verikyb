"""Structured output: every extraction, answer, insight and decision comes back as a validated
Pydantic model, never as free text parsed by hand."""

from typing import Any

from litellm.types.llms.openai import AllMessageValues
from pydantic import BaseModel, ValidationError

from verikyb.llm.gateway import LLM, LLMUnavailableError, ModelTask


class StructuredOutputError(LLMUnavailableError):
    """The model kept answering with JSON that does not fit the schema."""


def json_schema_format(schema: type[BaseModel]) -> dict[str, Any]:
    """The OpenAI-style `response_format` asking for JSON that fits `schema`."""
    return {
        "type": "json_schema",
        "json_schema": {"name": schema.__name__, "schema": schema.model_json_schema()},
    }


async def complete_structured[M: BaseModel](
    llm: LLM,
    task: ModelTask,
    messages: list[AllMessageValues],
    schema: type[M],
    attempts: int = 2,
) -> M:
    """Asks for JSON matching `schema`; an answer that does not fit gets one corrective retry,
    which shows the model its answer and the validation error."""
    conversation = list(messages)  # the caller's list stays as it was
    for _ in range(attempts):
        result = await llm.complete(task, conversation, response_format=json_schema_format(schema))
        try:
            return schema.model_validate_json(_without_code_fence(result.content))
        except ValidationError as error:
            conversation += [
                {"role": "assistant", "content": result.content},
                {
                    "role": "user",
                    "content": f"That did not match the schema:\n{error}\nReply with corrected JSON only.",
                },
            ]
    raise StructuredOutputError(f"no valid {schema.__name__} after {attempts} attempts")


def _without_code_fence(text: str) -> str:
    """Some models wrap JSON in a Markdown code fence despite the response format."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    return text
