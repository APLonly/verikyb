"""Run budgets and tracing on real runs of the pipeline, offline: a spent budget degrades the run
instead of failing it, a run past its time stops and can be run again, every run's usage is in the
audit log, and a run's spans are one trace with the request as its session."""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from verikyb.agents.runner import open_pipeline
from verikyb.observability.tracing import configure_tracing, reset_tracing
from verikyb.services import Services
from verikyb.settings import Settings

from .conftest import TODAY, NoModel

ARDENT = ("Ardent Freight Services Ltd", "GB", "99000103")


def _with_budget(services: Services, **budgets: Any) -> Services:
    services.thresholds = services.thresholds.model_copy(update={"budgets": services.thresholds.budgets.model_copy(update=budgets)})
    return services


def _usage(pipeline: Any, request_id: str = "KYB-01") -> list[dict[str, Any]]:
    return [json.loads(event.new_value) for event in pipeline.deps.audit.events(request_id) if event.action == "run_usage"]


@pytest.mark.anyio
async def test_a_spent_tool_budget_degrades_the_run_and_says_why(settings: Settings, services: Services) -> None:
    async with open_pipeline(settings, llm=NoModel(), services=_with_budget(services, run_tool_calls=2), today=TODAY) as pipeline:
        view = await pipeline.start(*ARDENT, [], "analyst-1")
        [usage] = _usage(pipeline)

    assert view.waiting_for is not None  # the run went on to the review, with less to show
    assert any("the run's budget of 2 tool calls is spent" in note for note in view.case.unavailable)
    assert usage["tool_calls"] == 2


class SilentNews:
    """A news search that never answers: the run reaches the news step, then runs out of time."""

    async def search(self, name: str) -> Any:
        await asyncio.Event().wait()


@pytest.mark.anyio
async def test_a_run_past_its_time_stops_says_so_and_can_be_run_again(settings: Settings, services: Services, news: Any) -> None:
    async with open_pipeline(settings, llm=NoModel(), services=_with_budget(services, run_seconds=2), news=SilentNews(), today=TODAY) as pipeline:
        stopped = await asyncio.wait_for(pipeline.start(*ARDENT, [], "analyst-1"), 30)  # a broken time budget fails here, not hangs
        [failed] = [e for e in pipeline.deps.audit.events("KYB-01") if e.action == "run_failed"]
        assert stopped.waiting_for is None
        assert stopped.case.registry is not None  # the steps before the news were kept
        assert failed.reason == "the run's budget of 2 seconds is spent; run it again to carry on from the last finished step"
        assert len(_usage(pipeline)) == 1  # recorded, also for a run that stopped

    _with_budget(services, run_seconds=900)
    async with open_pipeline(settings, llm=NoModel(), services=services, news=news, today=TODAY) as pipeline:
        resumed = await pipeline.retry("KYB-01")
        assert resumed.waiting_for is not None
        assert resumed.waiting_for.kind == "human_review"
        assert len(_usage(pipeline)) == 2


@pytest.mark.anyio
async def test_a_runs_spans_are_one_trace_with_the_request_as_its_session(settings: Settings, services: Services, open_api: Callable[..., Any]) -> None:
    exporter = InMemorySpanExporter()
    configure_tracing(settings, exporter=exporter)
    try:
        async with open_pipeline(settings, llm=NoModel(), services=services, today=TODAY) as pipeline:
            await pipeline.start(*ARDENT, [], "analyst-1")
    finally:
        reset_tracing()

    spans = exporter.get_finished_spans()
    [run] = [s for s in spans if s.name == "kyb-run"]
    assert (run.attributes or {})["langfuse.session.id"] == "KYB-01"
    assert {s.context.trace_id for s in spans} == {run.context.trace_id}  # one trace
    names = {s.name for s in spans}
    assert {"intake", "entity_resolver", "risk_officer", "report_writer", "critic"} <= names  # each step
    assert any(name.startswith("tool ") for name in names)  # each MCP tool call
    nodes = [s for s in spans if (s.attributes or {}).get("langfuse.observation.type") == "chain"]
    assert all(s.parent is not None and s.parent.span_id == run.context.span_id for s in nodes)  # inside the run
    tool = next(s for s in spans if s.name.startswith("tool "))
    assert tool.parent is not None
    assert tool.parent.span_id in {s.context.span_id for s in nodes}  # inside the step that called it
