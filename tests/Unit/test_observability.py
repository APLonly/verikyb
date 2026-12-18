"""Tracing and run budgets: spans reach Langfuse only with both keys, and nothing is sent without
them; a run's model and tool calls are refused once its budget is spent, as if unavailable."""

import base64
import json
import logging
import threading
from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from verikyb.agents.tools import Toolbox, ToolUnavailableError
from verikyb.config import Budgets, load_thresholds, load_yaml
from verikyb.llm.gateway import LLMGateway, LLMUnavailableError, ModelsConfig, ModelTask
from verikyb.mcp_server.schemas import Tool
from verikyb.observability.costs import RUN_USAGE, RunUsage
from verikyb.observability.tracing import configure_tracing, reset_tracing, span
from verikyb.settings import Settings

CONFIG = Path(__file__).resolve().parents[2] / "config"
BUDGETS = load_thresholds(CONFIG).budgets


def _budget(**changes: Any) -> Budgets:
    return BUDGETS.model_copy(update=changes)


# The budget


def test_each_budget_refuses_once_it_is_spent_and_says_which() -> None:
    usage = RunUsage(_budget(run_tokens=1000, run_llm_calls=3, run_tool_calls=2))

    assert (usage.llm_refusal(), usage.tool_refusal()) == (None, None)
    usage.add_llm(600, 500, 0.01)
    assert usage.llm_refusal() == "the run's budget of 1,000 tokens is spent"

    calls = RunUsage(_budget(run_llm_calls=2))
    calls.add_llm(None, None, None)  # a provider that reports nothing still counts as a call
    calls.add_llm(None, None, None)
    assert calls.llm_refusal() == "the run's budget of 2 model calls is spent"

    usage.tools += ["get_company", "get_officers"]
    assert usage.tool_refusal() == "the run's budget of 2 tool calls is spent"


def test_the_summary_counts_what_is_unknown_rather_than_showing_it_as_zero() -> None:
    usage = RunUsage(BUDGETS)
    usage.add_llm(100, 20, 0.002)
    usage.add_llm(None, None, None)
    usage.tools.append("get_company")

    summary = usage.summary()

    assert {k: summary[k] for k in ("llm_calls", "input_tokens", "output_tokens", "calls_without_token_counts", "cost_usd", "calls_without_cost", "tool_calls", "tools")} == {
        "llm_calls": 2,
        "input_tokens": 100,
        "output_tokens": 20,
        "calls_without_token_counts": 1,
        "cost_usd": 0.002,
        "calls_without_cost": 1,
        "tool_calls": 1,
        "tools": ["get_company"],
    }


@pytest.fixture
def in_a_run() -> Iterator[RunUsage]:
    usage = RunUsage(_budget(run_tokens=1000, run_llm_calls=5, run_tool_calls=1))
    token = RUN_USAGE.set(usage)
    yield usage
    RUN_USAGE.reset(token)


class Router:
    def __init__(self) -> None:
        self.calls = 0

    async def acompletion(self, model: str, messages: list[Any], stream: bool = False, **options: Any) -> Any:
        self.calls += 1
        if stream:
            return self._pieces()
        message = SimpleNamespace(content="ok", tool_calls=[])
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], model="fake", usage=SimpleNamespace(prompt_tokens=700, completion_tokens=400), _hidden_params={"response_cost": 0.01})

    async def _pieces(self) -> AsyncIterator[Any]:
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"))])


def _gateway(router: Router) -> LLMGateway:
    gateway = LLMGateway(load_yaml(CONFIG / "models.yaml", ModelsConfig))
    gateway._router = router  # type: ignore[assignment]
    return gateway


@pytest.mark.anyio
async def test_a_runs_model_calls_are_charged_and_refused_past_its_budget_without_a_call(in_a_run: RunUsage) -> None:
    router = Router()
    gateway = _gateway(router)

    await gateway.complete(ModelTask.EXTRACTION, [{"role": "user", "content": "x"}])  # 1,100 tokens: over the budget of 1,000
    with pytest.raises(LLMUnavailableError, match="no reasoning model call: the run's budget of 1,000 tokens is spent"):
        await gateway.complete(ModelTask.REASONING, [{"role": "user", "content": "x"}])
    with pytest.raises(LLMUnavailableError, match="budget of 1,000 tokens is spent"):
        [piece async for piece in gateway.stream(ModelTask.CHAT, [{"role": "user", "content": "x"}])]

    assert router.calls == 1  # refused before any provider was asked
    assert (in_a_run.llm_calls, in_a_run.input_tokens, in_a_run.output_tokens, in_a_run.cost_usd) == (1, 700, 400, 0.01)


@pytest.mark.anyio
async def test_a_call_outside_a_run_is_not_charged() -> None:
    router = Router()

    await _gateway(router).complete(ModelTask.CHAT, [{"role": "user", "content": "x"}])

    assert RUN_USAGE.get() is None
    assert router.calls == 1


@pytest.mark.anyio
async def test_a_runs_tool_calls_are_recorded_and_refused_past_its_budget_as_unavailable(in_a_run: RunUsage) -> None:
    class Client:
        calls: list[str] = []

        async def call_tool(self, tool: Tool, arguments: dict[str, Any]) -> Any:
            self.calls.append(str(tool))
            return SimpleNamespace(is_error=False, structured_content={"result": {"ok": True}}, content=[])

    client = Client()
    toolbox = Toolbox(client)  # type: ignore[arg-type]

    assert await toolbox.call_raw(Tool.LOOKUP_COMPANY, {}) == {"ok": True}
    with pytest.raises(ToolUnavailableError, match="get_officers not called: the run's budget of 1 tool calls is spent"):
        await toolbox.call_raw(Tool.GET_OFFICERS, {})

    assert client.calls == ["lookup_company"]
    assert in_a_run.tools == ["lookup_company"]


# Tracing


class Collector(BaseHTTPRequestHandler):
    """A stand-in for Langfuse on this machine: keeps each request's path, headers and size."""

    received: list[tuple[str, dict[str, str], int]] = []

    def do_POST(self) -> None:
        size = int(self.headers.get("Content-Length", 0))
        self.rfile.read(size)
        self.received.append((self.path, {k.lower(): v for k, v in self.headers.items()}, size))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        return None


@pytest.fixture
def langfuse() -> Iterator[str]:
    Collector.received = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    reset_tracing()


def test_spans_reach_langfuse_when_both_keys_are_set(langfuse: str) -> None:
    settings = Settings(langfuse_host=langfuse, langfuse_public_key="pk-lf-test", langfuse_secret_key=SecretStr("sk-lf-test"))

    assert configure_tracing(settings) is True
    with span("kyb-run", "agent", {"langfuse.session.id": "KYB-01"}), span("intake", "chain"):
        pass
    reset_tracing()  # sends what is pending

    [(path, headers, size)] = Collector.received
    assert path == "/api/public/otel/v1/traces"
    assert headers["authorization"] == "Basic " + base64.b64encode(b"pk-lf-test:sk-lf-test").decode()
    assert size > 0


@pytest.mark.parametrize(("public", "secret"), [(None, None), ("pk-lf-test", None), (None, "sk-lf-test")])
def test_nothing_is_sent_without_both_keys(langfuse: str, caplog: pytest.LogCaptureFixture, public: str | None, secret: str | None) -> None:
    settings = Settings(langfuse_host=langfuse, langfuse_public_key=public, langfuse_secret_key=SecretStr(secret) if secret else None)

    with caplog.at_level(logging.WARNING, logger="verikyb.observability.tracing"):
        assert configure_tracing(settings) is False
    with span("kyb-run", "agent", {"langfuse.session.id": "KYB-01"}) as opened:
        assert not opened.is_recording()  # a no-op span
    reset_tracing()

    assert Collector.received == []
    assert ("tracing is off" in caplog.text) == bool(public or secret)  # one key alone is a mistake worth saying


def test_a_span_leaves_out_attributes_that_are_none() -> None:
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    configure_tracing(Settings(), exporter=exporter)
    try:
        with span("llm extraction", "generation", {"gen_ai.request.model": "extraction", "gen_ai.usage.cost": None}):
            pass
    finally:
        reset_tracing()

    [finished] = exporter.get_finished_spans()
    assert dict(finished.attributes or {}) == {"langfuse.observation.type": "generation", "gen_ai.request.model": "extraction"}


def test_usage_summaries_are_json() -> None:
    assert json.loads(json.dumps(RunUsage(BUDGETS).summary()))["tools"] == []


@pytest.mark.parametrize(
    ("summary", "words"),
    [
        ({"llm_calls": 0, "tool_calls": 13, "seconds": 0.21}, "0 model calls, 13 tool calls, 0.21 s"),
        ({"llm_calls": 3, "input_tokens": 9000, "output_tokens": 1200, "cost_usd": 0.0123, "calls_without_token_counts": 0, "calls_without_cost": 1, "tool_calls": 1, "seconds": 41.5}, "3 model calls (10,200 tokens, $0.0123; 1 without a cost), 1 tool call, 41.5 s"),
    ],
)
def test_a_runs_usage_reads_in_words_with_what_is_unknown_said(summary: dict[str, Any], words: str) -> None:
    from verikyb.web.app import run_usage

    assert run_usage(json.dumps(summary)) == words


def test_usage_that_is_not_a_summary_is_shown_as_it_is() -> None:
    from verikyb.web.app import run_usage

    assert run_usage("not json") == "not json"
