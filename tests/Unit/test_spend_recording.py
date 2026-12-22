"""The gateway records each call in the spend ledger, for whom the run or the chat says it is: a
completed call with its tokens and the provider's cost, a streamed one with the usage the provider
sends at the end, also when the reader leaves half way. A pipeline run is charged to the request's
analyst; a chat answer to whoever asked."""

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from litellm.types.llms.openai import AllMessageValues

from verikyb.agents.runner import open_pipeline
from verikyb.config import load_yaml
from verikyb.llm.gateway import LLMGateway, LLMUnavailableError, ModelsConfig, ModelTask
from verikyb.observability.spend import SPEND, Call, SpendContext
from verikyb.settings import Settings, SourceMode

from .test_chat_assistant import OFFICERS, Model, _ask, _assistant, _question

CONFIG = Path(__file__).resolve().parents[2] / "config"
PROMPT: list[AllMessageValues] = [{"role": "user", "content": "Say something."}]


class Ledger:
    """Keeps each recorded call with the context it was recorded in."""

    def __init__(self) -> None:
        self.calls: list[tuple[Call, SpendContext | None]] = []

    def record(self, call: Call) -> None:
        self.calls.append((call, SPEND.get()))


def _gateway(ledger: Ledger) -> LLMGateway:
    config = load_yaml(CONFIG / "models.yaml", ModelsConfig)
    for route in config.model_list:
        route.litellm_params["mock_response"] = "A reply in several words from " + route.model_name
    return LLMGateway(config.model_copy(update={"num_retries": 0}), ledger=ledger)  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_a_completed_call_is_recorded_with_its_model_tokens_and_time() -> None:
    ledger = Ledger()
    token = SPEND.set(SpendContext("asha", "pipeline", "KYB-03"))
    try:
        await _gateway(ledger).complete(ModelTask.EXTRACTION, PROMPT)
    finally:
        SPEND.reset(token)

    [(call, context)] = ledger.calls
    assert (call.task, call.streamed, call.input_tokens, call.output_tokens) == ("extraction", False, 10, 20)
    assert call.model
    assert call.seconds >= 0
    assert context == SpendContext("asha", "pipeline", "KYB-03")


@pytest.mark.anyio
async def test_a_streamed_call_is_recorded_with_the_usage_sent_at_its_end() -> None:
    ledger = Ledger()

    text = "".join([piece async for piece in _gateway(ledger).stream(ModelTask.CHAT, PROMPT)])

    [(call, _)] = ledger.calls
    assert text.startswith("A reply")
    assert call.streamed
    assert call.input_tokens is not None  # asked for with stream_options
    assert call.output_tokens is not None


@pytest.mark.anyio
async def test_a_stream_the_reader_leaves_half_way_is_still_recorded() -> None:
    ledger = Ledger()
    stream = _gateway(ledger).stream(ModelTask.CHAT, PROMPT)

    await anext(stream)
    await stream.aclose()

    assert len(ledger.calls) == 1


@pytest.mark.anyio
async def test_a_call_no_model_answered_is_recorded_with_why_and_nothing_spent() -> None:
    """The spend page says why nothing is spent, rather than leaving an admin to wonder."""
    ledger = Ledger()
    config = load_yaml(CONFIG / "models.yaml", ModelsConfig)
    for route in config.model_list:
        route.litellm_params["mock_response"] = "litellm.InternalServerError"
    gateway = LLMGateway(config.model_copy(update={"num_retries": 0}), ledger=ledger)  # type: ignore[arg-type]

    with pytest.raises(LLMUnavailableError, match="no extraction model answered"):
        await gateway.complete(ModelTask.EXTRACTION, PROMPT)

    [(call, _)] = ledger.calls
    assert (call.task, call.model, call.input_tokens, call.output_tokens, call.provider_cost_usd) == ("extraction", "", None, None, None)
    assert call.error == "the model provider had an error of its own"


class Listening(Model):
    """The chat's test model, noting whom its call is charged to."""

    def __init__(self, *pieces: str) -> None:
        super().__init__(*pieces)
        self.charged: list[SpendContext | None] = []

    async def stream(self, task: ModelTask, messages: list[AllMessageValues]) -> AsyncIterator[str]:
        self.charged.append(SPEND.get())
        async for piece in super().stream(task, messages):
            yield piece


@pytest.mark.anyio
async def test_a_chat_answer_is_charged_to_whoever_asked(tmp_path: Path) -> None:
    model = Listening(f"Eleanor Marsh is a director [{OFFICERS}].")
    question = _question("Who are the directors?").model_copy(update={"user_id": "asha"})

    await _ask(_assistant(tmp_path, model), question)

    assert model.charged == [SpendContext("asha", "chat", "KYB-01")]
    assert SPEND.get() is None  # nothing left charged once the answer is done


@pytest.mark.anyio
async def test_a_pipeline_run_is_charged_to_the_requests_analyst(open_runner: Any) -> None:
    charged = await open_runner()

    assert charged
    assert {context for context in charged} == {SpendContext("analyst-2", "pipeline", "KYB-01")}


@pytest.fixture
def open_runner(tmp_path: Path) -> Callable[[], Any]:
    """Starts one request as analyst-2 with a model that notes whom each of its calls is charged to."""

    class Noting:
        def __init__(self) -> None:
            self.charged: list[SpendContext | None] = []

        async def complete(self, *args: Any, **kwargs: Any) -> Any:
            self.charged.append(SPEND.get())
            raise LLMUnavailableError("this model only listens")

    async def run() -> list[SpendContext | None]:
        model = Noting()
        settings = Settings(sources=SourceMode.REPLAY, config_dir=CONFIG, fixtures_dir=CONFIG.parent / "data" / "fixtures", sanctions_dir=tmp_path / "lists", sanctions_lists=[], state_dir=tmp_path / "state")
        async with open_pipeline(settings, llm=model) as pipeline:  # type: ignore[arg-type]
            await pipeline.start("Ardent Freight Services Ltd", "GB", "99000103", [], "analyst-2")
        await asyncio.sleep(0)
        return model.charged

    return run


@pytest.mark.anyio
async def test_the_pipelines_own_gateway_records_into_the_ledger(tmp_path: Path) -> None:
    settings = Settings(sources=SourceMode.REPLAY, config_dir=CONFIG, fixtures_dir=CONFIG.parent / "data" / "fixtures", sanctions_dir=tmp_path / "lists", sanctions_lists=[], state_dir=tmp_path / "state")

    async with open_pipeline(settings) as pipeline:
        gateway = pipeline.deps.llm

    assert isinstance(gateway, LLMGateway)
    assert gateway._ledger is not None
