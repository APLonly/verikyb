"""Creating, running, resuming and reading KYB requests: shared by the CLI and (later) the API.

`open_pipeline` wires one process: the MCP tool server with its in-process client, the LLM gateway,
the SQLite checkpointer and the audit log. Every request is a LangGraph thread whose ID is the
request ID, so a request paused in one process is resumed from its checkpoint in another.
"""

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import aiosqlite
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

from verikyb.agents.deps import Deps
from verikyb.agents.graph import build_graph, checkpoint_serializer
from verikyb.agents.tools import open_toolbox
from verikyb.audit.log import REQUEST_CREATED, AuditLog, RequestIdTakenError
from verikyb.case import CaseState, CaseView
from verikyb.config import load_demo_set, load_high_risk_countries, load_questionnaire
from verikyb.llm.gateway import LLM, LLMGateway
from verikyb.models import KYBRequest, Persona
from verikyb.services import Services
from verikyb.settings import Settings
from verikyb.sources.news import GdeltNews, NewsSearch

Progress = Callable[[str], Awaitable[None]]  # told the name of each step as it finishes
ID_ATTEMPTS = 5  # another process may take the next request ID between reading and writing it
SYNTHETIC_COMPANIES = "synthetic_companies.json"


class WrongStepError(Exception):
    """The request is not waiting for this kind of answer (it waits for another, or for nothing)."""


class Pipeline:
    def __init__(self, graph: CompiledStateGraph[CaseState], deps: Deps) -> None:
        self.graph = graph
        self.deps = deps

    def create(self, customer_name: str, jurisdiction: str, company_number: str | None, analyst: str) -> KYBRequest:
        """A new request under the next free ID, recorded in the audit log as `request_created`."""
        for _ in range(ID_ATTEMPTS):
            request = KYBRequest(
                request_id=self.deps.audit.next_request_id(),
                customer_name=customer_name,
                company_number=company_number or None,
                jurisdiction=jurisdiction,
                assignee=analyst,
                created_by=analyst,
                created_at=datetime.now(UTC),
            )
            try:
                self.deps.audit.record(request.request_id, analyst, Persona.ANALYST, REQUEST_CREATED, new_value=request.model_dump_json())
            except RequestIdTakenError:
                continue
            return request
        raise RequestIdTakenError(f"no free request ID after {ID_ATTEMPTS} attempts")

    async def run(self, request: KYBRequest, document_paths: list[str], progress: Progress | None = None) -> CaseView:
        """Runs the agents until the request needs a person, or is decided."""
        await self._drive(CaseState(request=request, document_paths=document_paths), request.request_id, progress)
        return await self.load(request.request_id)

    async def start(self, customer_name: str, jurisdiction: str, company_number: str | None, document_paths: list[str], analyst: str) -> CaseView:
        return await self.run(self.create(customer_name, jurisdiction, company_number, analyst), document_paths)

    async def resume(self, request_id: str, kind: str, answer: Any, progress: Progress | None = None) -> CaseView:
        """Answers the open interrupt, which must be of this kind (e.g. human_review)."""
        await self.expect(request_id, kind)
        await self._drive(Command(resume=answer), request_id, progress)
        return await self.load(request_id)

    async def load(self, request_id: str) -> CaseView:
        """The request as last saved, and what it is waiting for, if anything."""
        snapshot = await self.graph.aget_state(_thread(request_id))
        if not snapshot.values:
            raise LookupError(f"no request {request_id}")
        waiting = snapshot.interrupts[0].value if snapshot.interrupts else None
        return CaseView(case=CaseState.model_validate(snapshot.values), waiting_for=waiting)

    async def expect(self, request_id: str, kind: str) -> CaseView:
        """The request, if it is waiting for this kind of answer."""
        view = await self.load(request_id)
        waiting = view.waiting_for
        if waiting is None or waiting.get("kind") != kind:
            raise WrongStepError(f"{request_id} is not waiting for {kind}; it is waiting for {waiting.get('kind') if waiting else 'nothing'}")
        return view

    async def _drive(self, start: CaseState | Command[Any], request_id: str, progress: Progress | None) -> None:
        """Runs the graph until it pauses or ends, telling `progress` each step as it finishes."""
        async for update in self.graph.astream(start, _thread(request_id), stream_mode="updates"):
            for step in update:
                if progress and step != "__interrupt__":
                    await progress(step)


@asynccontextmanager
async def open_pipeline(settings: Settings, *, llm: LLM | None = None, services: Services | None = None, news: NewsSearch | None = None, today: date | None = None) -> AsyncIterator[Pipeline]:
    """Tests pass their own model, services, news search and date; the rest comes from settings.
    What this opens, it closes; what the caller passed in, the caller closes."""
    config, fixtures = settings.config_dir, settings.fixtures_dir
    # The files first, so a missing one is reported plainly, before anything is opened.
    synthetic = _synthetic_companies(fixtures / SYNTHETIC_COMPANIES)
    prior = _prior_permissions(fixtures / "prior_reviews.json")
    questionnaire, high_risk, demo = load_questionnaire(config), load_high_risk_countries(config), load_demo_set(config)
    async with AsyncExitStack() as stack:
        if services is None:
            services = Services.from_settings(settings)
            stack.push_async_callback(services.aclose)
        if news is None:
            gdelt = GdeltNews(settings)
            stack.push_async_callback(gdelt.aclose)
            news = gdelt
        audit = stack.enter_context(AuditLog(settings.state_dir / "audit.sqlite"))
        toolbox = await stack.enter_async_context(open_toolbox(services))
        db = await stack.enter_async_context(aiosqlite.connect(settings.state_dir / "checkpoints.sqlite"))
        deps = Deps(
            tools=toolbox,
            llm=llm or LLMGateway.from_file(config / "models.yaml"),
            news=news,
            audit=audit,
            thresholds=services.thresholds,
            questionnaire=questionnaire,
            high_risk=high_risk,
            us_parents={firm.company_number: firm.us_parent_cik for firm in demo.real_firms if firm.us_parent_cik},
            prior_permissions=prior,
            synthetic_companies=synthetic,
            screen_real_firms=settings.screen_real_firms,
            today=today or date.today(),
        )
        saver = AsyncSqliteSaver(db, serde=checkpoint_serializer())
        yield Pipeline(build_graph(deps).compile(checkpointer=saver), deps)


def _thread(request_id: str) -> RunnableConfig:
    return RunnableConfig(configurable={"thread_id": request_id})


def _prior_permissions(path: Path) -> dict[str, list[str]]:
    """Company number -> FCA permissions at its last review; no file means no earlier reviews."""
    reviews = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    return {review["company_number"]: review["fca_permissions"] for review in reviews}


def _synthetic_companies(path: Path) -> frozenset[str]:
    """Required: without it every demo company would be taken for a real firm and its screening
    withheld, which would look like a clean result."""
    if not path.exists():
        raise FileNotFoundError(f"{path} is missing; run `make data` to build the synthetic demo set")
    return frozenset(json.loads(path.read_text(encoding="utf-8")))
