"""The single door to every LLM call.

Callers name a task, never a model: `config/models.yaml` maps each task to a primary model and
its fallbacks. Every call reports which model actually answered, the tokens and the cost.
"""

import json
import logging
import os
from collections.abc import AsyncIterator
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, Self, runtime_checkable

import openai
from litellm import RouterRateLimitError, model_cost
from litellm.router import Router
from litellm.types.llms.openai import AllMessageValues
from litellm.types.utils import ChatCompletionMessageToolCall
from pydantic import Field, NonNegativeInt, PositiveFloat, model_validator

from verikyb.config import load_yaml
from verikyb.models import DomainModel

_PRICED_MODELS = frozenset(model_cost)

# LiteLLM's loggers have no level of their own, so a host that configures the root logger would
# print every retry and fallback. They follow LITELLM_LOG instead.
for _name in ("LiteLLM", "LiteLLM Router", "LiteLLM Proxy"):
    logging.getLogger(_name).setLevel(os.environ.get("LITELLM_LOG", "CRITICAL"))


class ModelTask(StrEnum):
    EXTRACTION = "extraction"  # cheap model
    REASONING = "reasoning"  # stronger model
    VISION = "vision"  # reads scanned document images
    CHAT = "chat"  # streamed chat answers: fast and cheap


class LLMUnavailableError(Exception):
    """Every route for a task failed; callers degrade instead of crashing the request."""


class ModelRoute(DomainModel):
    model_name: str
    litellm_params: dict[str, Any]


class ModelsConfig(DomainModel):
    model_list: list[ModelRoute]
    fallbacks: dict[str, list[str]] = {}
    num_retries: NonNegativeInt = 2
    timeout_seconds: PositiveFloat = 60

    @model_validator(mode="after")
    def _every_route_is_defined(self) -> Self:
        defined = {route.model_name for route in self.model_list}
        targets = {target for chain in self.fallbacks.values() for target in chain}
        if missing := (set(ModelTask) | set(self.fallbacks) | targets) - defined:
            raise ValueError(f"no route defined for: {sorted(missing)}")
        return self


class ToolCall(DomainModel):
    """A tool the model asked for, with its arguments parsed from JSON."""

    id: str
    name: str
    arguments: dict[str, Any]


class LLMResult(DomainModel):
    """One answer. Usage and cost stay None when the provider or price table lacks them."""

    content: str
    tool_calls: list[ToolCall] = []
    model: str | None = Field(description="The model that answered, after any fallback")
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None


class LLM(Protocol):
    """What agents depend on, so tests can script the model's answers."""

    async def complete(
        self,
        task: ModelTask,
        messages: list[AllMessageValues],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResult: ...


@runtime_checkable
class StreamingLLM(Protocol):
    """A model whose answer arrives in pieces as it is written: what the chat depends on."""

    def stream(self, task: ModelTask, messages: list[AllMessageValues]) -> AsyncIterator[str]: ...


class LLMGateway:
    def __init__(self, config: ModelsConfig) -> None:
        self._router = Router(
            model_list=[route.model_dump() for route in config.model_list],
            fallbacks=[{task: chain} for task, chain in config.fallbacks.items()],
            num_retries=config.num_retries,
            timeout=config.timeout_seconds,
        )

    @classmethod
    def from_file(cls, path: Path) -> Self:
        return cls(load_yaml(path, ModelsConfig))

    async def complete(
        self,
        task: ModelTask,
        messages: list[AllMessageValues],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResult:
        """The model's answer. `tools` and `response_format` reach the provider only when given."""
        options: dict[str, Any] = {}
        if tools:
            options["tools"] = tools
        if response_format:
            options["response_format"] = response_format
        try:
            response = await self._router.acompletion(model=task.value, messages=messages, **options)
        except (openai.OpenAIError, RouterRateLimitError) as exc:
            raise LLMUnavailableError(f"no {task} model answered ({type(exc).__name__})") from exc
        message = response.choices[0].message
        usage = getattr(response, "usage", None)  # LiteLLM attaches usage dynamically
        return LLMResult(
            content=message.content or "",
            tool_calls=[_tool_call(task, call) for call in message.tool_calls or [] if isinstance(call, ChatCompletionMessageToolCall)],
            model=response.model,
            input_tokens=usage.prompt_tokens if usage else None,
            output_tokens=usage.completion_tokens if usage else None,
            cost_usd=_cost_usd(response),
        )

    async def stream(self, task: ModelTask, messages: list[AllMessageValues]) -> AsyncIterator[str]:
        """The answer in pieces, as the model writes them. Fallbacks apply until the first piece;
        a failure after it is LLMUnavailableError too, and the caller decides what to keep."""
        try:
            response = await self._router.acompletion(model=task.value, messages=messages, stream=True)
            async for chunk in response:
                piece = chunk.choices[0].delta.content if chunk.choices else None
                if piece:
                    yield piece
        except (openai.OpenAIError, RouterRateLimitError) as exc:
            raise LLMUnavailableError(f"no {task} model answered ({type(exc).__name__})") from exc


def _tool_call(task: ModelTask, call: ChatCompletionMessageToolCall) -> ToolCall:
    """A tool call with its JSON arguments parsed. Arguments that are not a JSON object are a bad
    answer, which callers handle like no answer."""
    try:
        arguments = json.loads(call.function.arguments or "{}")
    except json.JSONDecodeError as exc:
        raise LLMUnavailableError(f"the {task} model sent tool arguments that are not JSON") from exc
    if not isinstance(arguments, dict):
        raise LLMUnavailableError(f"the {task} model sent tool arguments that are not an object")
    return ToolCall(id=call.id, name=call.function.name or "", arguments=arguments)


def _cost_usd(response: Any) -> float | None:
    """The call's cost. LiteLLM reports 0.0 for a model missing from the price table, which would look free, so that becomes None."""
    cost: float | None = response._hidden_params.get("response_cost")
    provider = response._hidden_params.get("custom_llm_provider")
    if cost == 0 and not {response.model, f"{provider}/{response.model}"} & _PRICED_MODELS:
        return None
    return cost
