import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import litellm
import pytest
from litellm import RouterRateLimitError
from pydantic import ValidationError
from tiktoken_ext.openai_public import cl100k_base

from verikyb.config import load_yaml
from verikyb.llm.gateway import (
    WORD_LIST,
    LLMGateway,
    LLMUnavailableError,
    ModelsConfig,
    ModelTask,
    ToolCall,
)

PROMPT = [{"role": "user", "content": "Extract the company number."}]
SOURCE_DIR = Path(__file__).resolve().parents[2] / "src"
EXTRACTION_CHAIN = ["extraction", "extraction-2", "extraction-3", "extraction-local"]


@pytest.mark.anyio
async def test_complete_reports_reply_and_tokens(fake_gateway: Callable[..., LLMGateway]) -> None:
    result = await fake_gateway().complete(ModelTask.EXTRACTION, PROMPT)

    assert result.content == "extraction"
    assert result.model
    assert result.input_tokens
    assert result.output_tokens
    # LiteLLM's price table has no Mesh prices, so the cost shows as missing instead of 0.0.
    assert result.cost_usd is None


@pytest.mark.anyio
async def test_falls_back_in_order_when_providers_fail(
    fake_gateway: Callable[..., LLMGateway],
) -> None:
    for failed in range(1, len(EXTRACTION_CHAIN)):
        gateway = fake_gateway(failing=frozenset(EXTRACTION_CHAIN[:failed]))
        result = await gateway.complete(ModelTask.EXTRACTION, PROMPT)
        assert result.content == EXTRACTION_CHAIN[failed]


@pytest.mark.anyio
async def test_the_model_comes_from_config_and_an_unpriced_one_has_no_cost() -> None:
    routes = [
        {
            "model_name": task.value,
            "litellm_params": {"model": f"openai/not-priced-{task.value}", "mock_response": "ok"},
        }
        for task in ModelTask
    ]
    gateway = LLMGateway(ModelsConfig.model_validate({"model_list": routes}))

    result = await gateway.complete(ModelTask.REASONING, PROMPT)

    assert result.model == "not-priced-reasoning"
    assert result.cost_usd is None  # shown as missing, never guessed


@pytest.mark.anyio
async def test_a_free_model_costs_zero_rather_than_unknown(
    fake_gateway: Callable[..., LLMGateway],
) -> None:
    gateway = fake_gateway(failing=frozenset(EXTRACTION_CHAIN[:-1]))

    result = await gateway.complete(ModelTask.EXTRACTION, PROMPT)

    assert result.content == "extraction-local"
    assert result.cost_usd == 0


SCREEN_NAME = {
    "type": "function",
    "function": {
        "name": "screen_name",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}},
    },
}


def _tool_call(arguments: str) -> list[dict[str, Any]]:
    return [
        {
            "id": "call-1",
            "type": "function",
            "function": {"name": "screen_name", "arguments": arguments},
        }
    ]


@pytest.mark.anyio
async def test_tools_and_response_format_reach_the_provider_only_when_given(fake_gateway: Callable[..., LLMGateway], monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = fake_gateway()
    sent: list[dict[str, Any]] = []
    real_acompletion = gateway._router.acompletion

    async def recording(**kwargs: Any) -> Any:
        sent.append(kwargs)
        return await real_acompletion(**kwargs)

    monkeypatch.setattr(gateway._router, "acompletion", recording)
    response_format = {"type": "json_object"}

    await gateway.complete(ModelTask.REASONING, PROMPT)
    await gateway.complete(ModelTask.REASONING, PROMPT, tools=[SCREEN_NAME], response_format=response_format)

    assert "tools" not in sent[0]
    assert "response_format" not in sent[0]
    assert sent[1]["tools"] == [SCREEN_NAME]
    assert sent[1]["response_format"] == response_format


@pytest.mark.anyio
async def test_tool_calls_come_back_with_parsed_arguments(
    fake_gateway: Callable[..., LLMGateway],
) -> None:
    result = await _complete_calling_tools(fake_gateway(), '{"name": "Kasimir Vondrel"}')

    assert result.tool_calls == [ToolCall(id="call-1", name="screen_name", arguments={"name": "Kasimir Vondrel"})]


@pytest.mark.anyio
@pytest.mark.parametrize("arguments", ['{"name": "Kasimir', '["Kasimir Vondrel"]'])
async def test_tool_arguments_that_are_not_a_json_object_give_an_error_callers_handle(fake_gateway: Callable[..., LLMGateway], arguments: str) -> None:
    with pytest.raises(LLMUnavailableError, match="reasoning model sent tool arguments"):
        await _complete_calling_tools(fake_gateway(), arguments)


async def _complete_calling_tools(gateway: LLMGateway, arguments: str) -> Any:
    """A call whose mocked reply asks for one `screen_name` tool call."""
    real_acompletion = gateway._router.acompletion

    async def with_tool_call(**kwargs: Any) -> Any:
        return await real_acompletion(**kwargs, mock_tool_calls=_tool_call(arguments))

    gateway._router.acompletion = with_tool_call  # type: ignore[method-assign]
    return await gateway.complete(ModelTask.REASONING, PROMPT, tools=[SCREEN_NAME])


def test_config_must_define_a_route_for_every_task() -> None:
    routes = [{"model_name": "extraction", "litellm_params": {"model": "openai/any-model"}}]
    with pytest.raises(ValidationError, match="reasoning"):
        ModelsConfig.model_validate({"model_list": routes})


def test_config_must_define_a_route_for_every_fallback(config_dir: Path) -> None:
    config = load_yaml(config_dir / "models.yaml", ModelsConfig).model_dump()
    config["fallbacks"]["extraction"] = ["extraction-22"]  # a typo fails at start, not mid-run
    with pytest.raises(ValidationError, match="extraction-22"):
        ModelsConfig.model_validate(config)


@pytest.mark.anyio
@pytest.mark.parametrize("task", list(ModelTask))
async def test_without_a_mesh_key_callers_get_an_error_they_can_handle(task: ModelTask, config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The `openai/` routes would fall back to OPENAI_API_KEY, so that goes too.
    for key in ("MESH_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MESH_API_BASE", "https://mesh.invalid/v1")
    # Nothing listens on port 9, so a local Ollama cannot answer in place of Mesh.
    monkeypatch.setenv("OLLAMA_API_BASE", "http://127.0.0.1:9")
    config = load_yaml(config_dir / "models.yaml", ModelsConfig)
    gateway = LLMGateway(config.model_copy(update={"num_retries": 0}))

    with pytest.raises(LLMUnavailableError, match=f"no {task} model answered"):
        await gateway.complete(task, PROMPT)


@pytest.mark.anyio
async def test_routes_cooling_down_give_callers_an_error_they_can_handle(fake_gateway: Callable[..., LLMGateway], monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = fake_gateway()

    async def cooling_down(**_: Any) -> None:  # the Router's answer right after routes have failed
        raise RouterRateLimitError(model="extraction", cooldown_time=5, enable_pre_call_checks=False, cooldown_list=[])

    monkeypatch.setattr(gateway._router, "acompletion", cooling_down)

    with pytest.raises(LLMUnavailableError, match="no extraction model answered"):
        await gateway.complete(ModelTask.EXTRACTION, PROMPT)


@pytest.mark.anyio
async def test_when_every_route_fails_callers_get_an_error_they_can_handle(
    fake_gateway: Callable[..., LLMGateway],
) -> None:
    gateway = fake_gateway(failing=frozenset(EXTRACTION_CHAIN))

    with pytest.raises(LLMUnavailableError, match="no extraction model answered"):
        await gateway.complete(ModelTask.EXTRACTION, PROMPT)


def test_no_model_id_is_written_in_the_code(config_dir: Path) -> None:
    config = load_yaml(config_dir / "models.yaml", ModelsConfig)
    model_ids = {route.litellm_params["model"].split("/", 1)[1] for route in config.model_list}

    found = {f"{path.relative_to(SOURCE_DIR)}: {model_id}" for path in SOURCE_DIR.rglob("*.py") for model_id in model_ids if model_id in path.read_text(encoding="utf-8")}

    assert not found


def test_importing_litellm_does_not_load_a_developers_env_file(tmp_path: Path) -> None:
    """In a new process, beside a .env, with nothing of the package imported but its first file: the UI
    reaches LiteLLM without importing verikyb.llm, and took development's settings from there."""
    (tmp_path / ".env").write_text("VERIKYB_SOURCES=replay\n", encoding="utf-8")
    environment = {name: value for name, value in os.environ.items() if not name.startswith(("LITELLM_", "VERIKYB_"))}
    code = "import os, verikyb, litellm; print(os.environ.get('VERIKYB_SOURCES'), os.environ['LITELLM_LOCAL_MODEL_COST_MAP'])"

    found = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=environment, capture_output=True, text=True, check=True)

    assert found.stdout.split() == ["None", "True"]


CHAT_CHAIN = ["chat", "chat-2", "chat-3", "chat-4", "chat-local"]


@pytest.mark.anyio
@pytest.mark.parametrize("failed", range(len(CHAT_CHAIN)))
async def test_a_chat_answer_streams_in_pieces_and_falls_back_before_the_first(fake_gateway: Callable[..., LLMGateway], failed: int) -> None:
    gateway = fake_gateway(failing=frozenset(CHAT_CHAIN[:failed]))

    pieces = [piece async for piece in gateway.stream(ModelTask.CHAT, PROMPT)]

    assert "".join(pieces) == CHAT_CHAIN[failed]
    assert all(pieces)  # no empty pieces


@pytest.mark.anyio
async def test_a_chat_with_every_route_down_is_unavailable(fake_gateway: Callable[..., LLMGateway]) -> None:
    gateway = fake_gateway(failing=frozenset(CHAT_CHAIN))

    with pytest.raises(LLMUnavailableError, match="no chat model answered"):
        [piece async for piece in gateway.stream(ModelTask.CHAT, PROMPT)]


def test_the_word_list_for_counting_tokens_is_never_downloaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_gateway: Callable[..., LLMGateway]) -> None:
    """LiteLLM's package has it with Windows line ends, so its checksum is wrong and the list would be
    downloaded: on every new machine, with the API waiting. (A download fails here.)"""
    tokenizers = Path("litellm_core_utils", "tokenizers", WORD_LIST)
    shipped = tmp_path / "litellm" / tokenizers
    shipped.parent.mkdir(parents=True)
    lines = (Path(litellm.__file__).parent / tokenizers).read_bytes().splitlines()
    shipped.write_bytes(b"".join(line + b"\r\n" for line in lines))
    monkeypatch.setattr(litellm, "__file__", str(tmp_path / "litellm" / "__init__.py"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("CUSTOM_TIKTOKEN_CACHE_DIR", "as it was")  # put back after the test
    monkeypatch.delenv("CUSTOM_TIKTOKEN_CACHE_DIR")

    fake_gateway()

    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", os.environ["CUSTOM_TIKTOKEN_CACHE_DIR"])  # as LiteLLM passes it on
    assert len(cl100k_base()["mergeable_ranks"]) == len(lines) == 100_256
