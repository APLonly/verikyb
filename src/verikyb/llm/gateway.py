"""The single door to every LLM call.

Callers name a task, never a model: `config/models.yaml` maps each task to a primary model and
its fallbacks. Every call reports which model actually answered, the tokens and the cost.

With a masker, each call is masked on the way: identifiers and contact details become placeholders
before the messages leave, and the reply, its tool arguments included, is unmasked when it comes
back, so no provider is ever sent them (see ingestion/pii.py).

Inside a run of the agents, each call is charged to the run's budget, and refused once it is spent
(as LLMUnavailableError, so the step falls back as it would without a model); and each call is a
traced span with the task, the prompt's name and version, the model, the tokens and the cost.
"""

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, Self, cast, runtime_checkable

import openai
from litellm import RouterRateLimitError, model_cost, token_counter
from litellm.router import Router
from litellm.types.llms.openai import AllMessageValues
from litellm.types.utils import ChatCompletionMessageToolCall
from pydantic import Field, NonNegativeInt, PositiveFloat, model_validator

from verikyb.config import load_yaml
from verikyb.ingestion.pii import PiiMasker, split_whole, unmask, unmask_values
from verikyb.llm.prompts import CURRENT_PROMPT
from verikyb.models import DomainModel
from verikyb.observability.costs import RUN_USAGE
from verikyb.observability.spend import Call, SpendLedger
from verikyb.observability.tracing import record, span

_PRICED_MODELS = frozenset(model_cost)
IMAGE_TOKENS = 1_500  # an allowance per image in a prompt: providers charge from about 85 to 1,600
ANSWER_CAP_BELOW = 4_096  # tokens left in a run under which an answer's length is capped to them
MASKED_KEYS = frozenset({"content", "text", "arguments"})  # where messages carry text; images and roles pass as they are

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

    def stream(self, task: ModelTask, messages: list[AllMessageValues]) -> AsyncGenerator[str]: ...


class LLMGateway:
    def __init__(self, config: ModelsConfig, masker: PiiMasker | None = None, ledger: SpendLedger | None = None) -> None:
        self._masker = masker
        self._ledger = ledger  # records every call's use and cost (observability/spend.py)
        self._router = Router(
            model_list=[route.model_dump() for route in config.model_list],
            fallbacks=[{task: chain} for task, chain in config.fallbacks.items()],
            num_retries=config.num_retries,
            timeout=config.timeout_seconds,
        )

    @classmethod
    def from_file(cls, path: Path, masker: PiiMasker | None = None, ledger: SpendLedger | None = None) -> Self:
        return cls(load_yaml(path, ModelsConfig), masker, ledger)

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
        placeholders: dict[str, str] = {}
        messages = await self._masked(messages, placeholders)
        if (cap := _answer_cap(task, messages, options)) is not None:
            options["max_tokens"] = cap
        started = time.monotonic()
        with span(f"llm {task}", "generation", _request(task)) as traced:
            try:
                response = await self._router.acompletion(model=task.value, messages=messages, **options)
            except (openai.OpenAIError, RouterRateLimitError) as exc:
                raise LLMUnavailableError(f"no {task} model answered ({type(exc).__name__})") from exc
            message = response.choices[0].message
            usage = getattr(response, "usage", None)  # LiteLLM attaches usage dynamically
            calls = [_tool_call(task, call) for call in message.tool_calls or [] if isinstance(call, ChatCompletionMessageToolCall)]
            result = LLMResult(
                content=unmask(message.content or "", placeholders),
                tool_calls=[call.model_copy(update={"arguments": unmask_values(call.arguments, placeholders)}) for call in calls],
                model=response.model,
                input_tokens=usage.prompt_tokens if usage else None,
                output_tokens=usage.completion_tokens if usage else None,
                cost_usd=_cost_usd(response),
            )
            record(traced, {"gen_ai.response.model": result.model, "gen_ai.usage.input_tokens": result.input_tokens, "gen_ai.usage.output_tokens": result.output_tokens, "gen_ai.usage.cost": result.cost_usd})
        if run := RUN_USAGE.get():
            run.add_llm(result.input_tokens, result.output_tokens, result.cost_usd)
        if self._ledger is not None:
            call = Call(task.value, result.model or task.value, result.input_tokens, result.output_tokens, result.cost_usd, streamed=False, seconds=time.monotonic() - started)
            await asyncio.to_thread(self._ledger.record, call)
        return result

    async def stream(self, task: ModelTask, messages: list[AllMessageValues]) -> AsyncGenerator[str]:
        """The answer in pieces, as the model writes them. Fallbacks apply until the first piece;
        a failure after it is LLMUnavailableError too, and the caller decides what to keep. A
        placeholder cut between two pieces is held back until it is whole, so it can be unmasked;
        nothing else waits."""
        _within_budget(task)
        placeholders: dict[str, str] = {}
        messages = await self._masked(messages, placeholders)
        if run := RUN_USAGE.get():
            run.add_llm(None, None, None)  # a stream reports no usage: counted as a call
        with span(f"llm {task}", "generation", _request(task), current=False):  # around a generator: not made current
            async with aclosing(self._pieces(task, messages, placeholders)) as pieces:  # a reader who leaves closes the call now, not at garbage collection
                async for piece in pieces:
                    yield piece

    async def _pieces(self, task: ModelTask, messages: list[AllMessageValues], placeholders: dict[str, str]) -> AsyncGenerator[str]:
        """The stream asks for the provider's usage, which OpenAI-compatible providers send in the
        last chunk. The call is recorded when the stream ends, however it ends (finished, failed
        after it began, or closed by a reader who left): what was used is spent either way."""
        pending, model, usage = "", "", None
        started = time.monotonic()
        try:
            response = await self._router.acompletion(model=task.value, messages=messages, stream=True, stream_options={"include_usage": True})
            async for chunk in response:
                model = model or getattr(chunk, "model", "") or ""
                usage = getattr(chunk, "usage", None) or usage
                pending += (chunk.choices[0].delta.content if chunk.choices else None) or ""
                ready, pending = split_whole(pending)
                if ready:
                    yield unmask(ready, placeholders)
        except (openai.OpenAIError, RouterRateLimitError) as exc:
            raise LLMUnavailableError(f"no {task} model answered ({type(exc).__name__})") from exc
        finally:
            if self._ledger is not None and model:  # a model answered: something was spent
                tokens = (getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None)) if usage else (None, None)
                self._ledger.record(Call(task.value, model, *tokens, provider_cost_usd=None, streamed=True, seconds=time.monotonic() - started))
        if pending:
            yield unmask(pending, placeholders)

    async def _masked(self, messages: list[AllMessageValues], placeholders: dict[str, str]) -> list[AllMessageValues]:
        """The messages with their text masked, one placeholder per value across all of them.
        Presidio is CPU-bound, so it runs off the event loop."""
        if self._masker is None:
            return messages
        masker = self._masker

        def masked(value: Any, key: str = "") -> Any:
            if isinstance(value, str):
                return masker.mask(value, placeholders) if key in MASKED_KEYS else value
            if isinstance(value, dict):
                return {k: masked(v, k) for k, v in value.items()}
            if isinstance(value, list):
                return [masked(v, key) for v in value]
            return value

        return cast(list[AllMessageValues], await asyncio.to_thread(masked, messages))


def _within_budget(task: ModelTask) -> None:
    """Refuses the call once the run's budget is spent, as if no model answered."""
    if (run := RUN_USAGE.get()) and (refusal := run.llm_refusal()):
        raise LLMUnavailableError(f"no {task} model call: {refusal}")


def _answer_cap(task: ModelTask, messages: list[AllMessageValues], options: dict[str, Any]) -> int | None:
    """Inside a run: refuses a call whose prompt would pass the run's token budget, as if no model
    answered, and returns the most tokens the answer may have when little is left (None: no cap,
    so a model's own output limit is never exceeded by asking for more than it allows)."""
    run = RUN_USAGE.get()
    if run is None:
        return None
    estimate = estimate_tokens(messages, options)
    if refusal := run.llm_refusal(estimate):
        raise LLMUnavailableError(f"no {task} model call: {refusal}")
    room = run.tokens_left() - estimate
    return room if room < ANSWER_CAP_BELOW else None


def estimate_tokens(messages: list[AllMessageValues], options: dict[str, Any] | None = None) -> int:
    """About how many tokens a prompt is: its text by LiteLLM's tokenizer (bundled: no download),
    a fixed allowance per image, and the tools and response schema sent with it. An estimate: models
    tokenise differently, by a tenth or so either way."""
    texts, images = [], 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    images += 1
                elif isinstance(part, dict):
                    texts.append(str(part.get("text", "")))
        if calls := message.get("tool_calls"):
            texts.append(json.dumps(calls, default=str))
    sent = options or {}
    texts += [json.dumps(sent[name], default=str) for name in ("tools", "response_format") if sent.get(name)]
    text = "\n".join(texts)
    try:
        counted = int(token_counter(text=text))
    except Exception:  # a tokenizer that cannot load: a cruder count, never none
        counted = len(text) // 3
    return counted + images * IMAGE_TOKENS + 4 * len(messages)


def _request(task: ModelTask) -> dict[str, str | None]:
    return {"gen_ai.request.model": task.value, "langfuse.observation.metadata.prompt": CURRENT_PROMPT.get()}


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
