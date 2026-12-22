"""Fixtures for running pipeline nodes: the real in-process MCP tools over the recordings, and a
`Deps` factory whose model, tools and news search a test can swap; and the API over that pipeline."""

import json
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from litellm.types.llms.openai import AllMessageValues
from sqlalchemy import Engine

from verikyb.agents import screening_agent_raw_sdk as screening
from verikyb.agents.deps import Deps
from verikyb.agents.nodes import adverse_media, entity_resolver, financials, ownership, questionnaire, registry_verifier, risk_officer
from verikyb.agents.tools import Toolbox, open_toolbox
from verikyb.api.app import create_app
from verikyb.audit.log import AuditLog
from verikyb.case import CaseState
from verikyb.config import load_high_risk_countries, load_questionnaire, load_thresholds
from verikyb.guardrails.injection import PatternDetector
from verikyb.llm.gateway import LLMResult, LLMUnavailableError, ModelTask
from verikyb.models import Evidence, KYBRequest
from verikyb.rag.evidence_index import Ranked
from verikyb.services import Services
from verikyb.settings import Settings, SourceMode
from verikyb.sources.news import GdeltNews

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2026, 12, 16)
SYNTHETIC_NUMBERS = frozenset(json.loads((ROOT / "data" / "fixtures" / "synthetic_companies.json").read_text(encoding="utf-8")))
# Every node up to the reviewer's pause, in order.
PIPELINE = (entity_resolver.run, registry_verifier.run, ownership.run, screening.run, adverse_media.run, financials.run, questionnaire.run, risk_officer.run)
PRIOR_PERMISSIONS = {"99000106": ["Issuing electronic money", "Payment services - money remittance", "Payment services - issuing payment instruments"]}


class NoModel:
    """A model that never answers, as when no API key is set."""

    async def complete(self, task: ModelTask, messages: list[AllMessageValues], *, tools: list[dict[str, Any]] | None = None, response_format: dict[str, Any] | None = None) -> LLMResult:
        raise LLMUnavailableError(f"no {task} model answered")


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Replay mode on the committed recordings; no sanctions list downloaded; state in a temporary directory."""
    return Settings(sources=SourceMode.REPLAY, config_dir=ROOT / "config", fixtures_dir=ROOT / "data" / "fixtures", sanctions_dir=tmp_path / "sanctions", state_dir=tmp_path / "state")


class NoGuidance:
    """Policy search that finds nothing: the real one would download its models."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    async def search(self, query: str, jurisdiction: str, limit: int = 3, document_id: str | None = None) -> list[Any]:
        self.queries.append(query)
        return []


class InScope:
    """Evidence search in the scope's own order: the real one would download its models."""

    async def search(self, query: str, scope: list[Evidence], limit: int) -> list[Ranked]:
        return [Ranked(evidence, 0.0) for evidence in scope[:limit]]


@pytest.fixture
async def services(settings: Settings) -> AsyncIterator[Services]:
    built = Services.from_settings(settings)
    built.policy_search = NoGuidance()  # a test may put its own in place
    built.evidence_search = InScope()
    built.injection_detector = PatternDetector()  # the classifier would download its model
    yield built
    await built.aclose()


@pytest.fixture
async def toolbox(services: Services) -> AsyncIterator[Toolbox]:
    async with open_toolbox(services) as box:
        yield box


@pytest.fixture
async def news(settings: Settings) -> AsyncIterator[GdeltNews]:
    client = GdeltNews(settings)
    yield client
    await client.aclose()


@pytest.fixture
def deps_factory(toolbox: Toolbox, news: GdeltNews, db_engine: Engine) -> Iterator[Callable[..., Deps]]:
    """`Deps` on the real tools, recorded news and the config; pass `llm`, `tools` or `news` to
    swap one, and any other `Deps` field to override it."""
    with AuditLog(db_engine) as audit:
        config = ROOT / "config"

        def build(llm: Any = None, tools: Any = None, news_search: Any = None, **overrides: Any) -> Deps:
            fields: dict[str, Any] = {
                "tools": tools or toolbox,
                "llm": llm or NoModel(),
                "news": news_search or news,
                "audit": audit,
                "thresholds": load_thresholds(config),
                "questionnaire": load_questionnaire(config),
                "high_risk": load_high_risk_countries(config),
                "us_parents": {},
                "prior_permissions": {},
                "synthetic_companies": SYNTHETIC_NUMBERS,
                "screen_real_firms": False,
                "today": TODAY,
            }
            return Deps(**(fields | overrides))

        yield build


def one_node_graph(node: Callable[..., Any], deps: Deps) -> Any:
    """One node in a graph with a checkpointer, so it can pause for the analyst and resume."""

    async def step(case: CaseState) -> dict[str, Any]:
        result: dict[str, Any] = await node(case, deps)
        return result

    builder = StateGraph(CaseState)
    builder.add_node("step", step)
    builder.add_edge(START, "step")
    builder.add_edge("step", END)
    return builder.compile(checkpointer=InMemorySaver())


@pytest.fixture
def run_node() -> Callable[..., Any]:
    """Runs one node and returns the case with its changes merged in, as the graph merges them."""

    async def apply(node: Callable[..., Any], case: CaseState, deps: Deps) -> CaseState:
        changes = await one_node_graph(node, deps).ainvoke(case, {"configurable": {"thread_id": "t"}})
        return CaseState.model_validate(changes)

    return apply


@pytest.fixture
def assess(deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> Callable[..., Any]:
    """Runs the pipeline up to the risk officer on a request and returns the case."""

    async def run(name: str, number: str | None = None, jurisdiction: str = "GB", **deps_changes: Any) -> CaseState:
        deps = deps_factory(prior_permissions=PRIOR_PERMISSIONS, **deps_changes)
        request = KYBRequest(request_id="KYB-01", customer_name=name, company_number=number, jurisdiction=jurisdiction, created_by="analyst-1", created_at=datetime(2026, 12, 1, tzinfo=UTC))
        case = CaseState(request=request)
        for node in PIPELINE:
            case = await run_node(node, case, deps)
        return case

    return run


@pytest.fixture
def open_api(settings: Settings, services: Services) -> Callable[..., Any]:
    """Opens the app as uvicorn would (its lifespan, then requests) on this test's event loop, so
    a test can wait for the runs the app starts in the background. Pass `llm` or `news` to swap
    the model or the news search, and any setting to change it."""

    def build(llm: Any = None, news: Any = None, **settings_changes: Any) -> RunningApi:
        return RunningApi(create_app(settings.model_copy(update=settings_changes), llm=llm or NoModel(), services=services, news=news, today=TODAY))

    return build


class RunningApi:
    """`async with` it to start the app and get an HTTP client to it; `app` is the app itself."""

    def __init__(self, app: FastAPI) -> None:
        self.app = app

    async def __aenter__(self) -> httpx.AsyncClient:
        self._lifespan = self.app.router.lifespan_context(self.app)
        await self._lifespan.__aenter__()
        self._http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://api")
        return self._http

    async def __aexit__(self, *error: object) -> None:
        await self._http.aclose()
        await self._lifespan.__aexit__(None, None, None)
