"""Creating, running, resuming and reading KYB requests: shared by the CLI and the API.

`open_pipeline` wires one process: the MCP tool server with its in-process client, the LLM gateway,
the Postgres checkpointer and the audit log. Every request is a LangGraph thread whose ID is the
request ID, so a request paused in one process is resumed from its checkpoint in another.
"""

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

from verikyb.agents.deps import Deps
from verikyb.agents.graph import HUMAN_REVIEW, build_graph, checkpoint_serializer
from verikyb.agents.nodes.entity_resolver import NONE_OF_THESE
from verikyb.agents.tools import open_toolbox
from verikyb.audit.log import REQUEST_CREATED, AuditLog, RequestIdTakenError
from verikyb.case import CaseState, CaseView, ConfirmEntityPause, RunFailure
from verikyb.config import Question, load_demo_set, load_high_risk_countries, load_questionnaire
from verikyb.db.checkpoints import open_checkpointer
from verikyb.limits import RunLimitStore
from verikyb.llm.gateway import LLM, LLMGateway
from verikyb.models import AnswerStatus, FlagStatus, KYBRequest, Persona, QuestionnaireAnswer, RequestStatus, RiskFlag, Source
from verikyb.observability.costs import RUN_USAGE, RunUsage
from verikyb.observability.spend import SPEND, SpendContext, SpendLedger
from verikyb.observability.tracing import span
from verikyb.overview import RequestSummaries
from verikyb.services import Services
from verikyb.settings import Settings
from verikyb.sources.news import GdeltNews, NewsSearch

logger = logging.getLogger(__name__)
Progress = Callable[[str], Awaitable[None]]  # told the name of each step as it finishes
ID_ATTEMPTS = 5  # another process may take the next request ID between reading and writing it
SYNTHETIC_COMPANIES = "synthetic_companies.json"
SECOND_REVIEW, CONFIRM_ENTITY = "second_review", "confirm_entity"  # the other pauses' kinds, beside HUMAN_REVIEW


class NotFoundError(LookupError):
    """No request, or nothing in it, has this ID. (A bare KeyError is a bug, not this.)"""


class InvalidAnswerError(ValueError):
    """A person's answer that breaks a rule of the question or of the review."""


class WrongStepError(Exception):
    """The request is not waiting for this kind of answer (it waits for another, or for nothing)."""


class Pipeline:
    def __init__(self, graph: CompiledStateGraph[CaseState], deps: Deps, limits: RunLimitStore | None = None, summaries: RequestSummaries | None = None) -> None:
        self.graph = graph
        self.deps = deps
        self.limits = limits  # the run limits an admin sets; without them, config/thresholds.yaml's
        self.summaries = summaries  # one row per request, for the admin's reports (overview.py)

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
                if self.summaries:
                    self.summaries.write(CaseView(case=CaseState(request=request), waiting_for=None))
            except RequestIdTakenError:
                continue
            return request
        raise RequestIdTakenError(f"no free request ID after {ID_ATTEMPTS} attempts")

    async def run(self, request: KYBRequest, document_paths: list[str], progress: Progress | None = None) -> CaseView:
        """Runs the agents until the request needs a person, or is decided."""
        await self._run_graph(CaseState(request=request, document_paths=document_paths), request.request_id, progress)
        return await self.load(request.request_id)

    async def start(self, customer_name: str, jurisdiction: str, company_number: str | None, document_paths: list[str], analyst: str) -> CaseView:
        return await self.run(self.create(customer_name, jurisdiction, company_number, analyst), document_paths)

    async def resume(self, request_id: str, kind: str, answer: Any, progress: Progress | None = None) -> CaseView:
        """Answers the open interrupt, which must be of this kind (e.g. human_review)."""
        await self.expect(request_id, kind)
        await self._run_graph(Command(resume=answer), request_id, progress)
        return await self.load(request_id)

    async def confirm_entity(self, request_id: str, company_number: str | None, analyst: str, progress: Progress | None = None) -> CaseView:
        """The analyst's pick among the companies offered, or None for none of them (the company
        is then not found); audited, then the agents carry on."""
        check_entity_choice(await self.expect(request_id, CONFIRM_ENTITY), company_number)
        self.deps.audit.record(request_id, analyst, Persona.ANALYST, "entity_confirmed", target="company_number", new_value=company_number or NONE_OF_THESE)
        await self._run_graph(Command(resume=company_number or NONE_OF_THESE), request_id, progress)
        return await self.load(request_id)

    async def retry(self, request_id: str, progress: Progress | None = None) -> CaseView:
        """Runs a request that stopped again, from where it stopped: the step that failed, or the
        next step of a run cut off before it finished (the process was stopped mid-run)."""
        await self.expect_stopped(request_id)
        await self._run_graph(None, request_id, progress)
        return await self.load(request_id)

    async def expect_stopped(self, request_id: str) -> CaseView:
        """The request, if its run stopped on an error or before it finished; not one that is
        paused for a person, decided, or not started."""
        view = await self.load(request_id)
        snapshot = await self.graph.aget_state(_thread(request_id))
        if view.failed is None and (view.waiting_for is not None or not snapshot.next):
            raise WrongStepError(f"{request_id} has not stopped: {_state_of(view, started=bool(snapshot.values))}")
        return view

    async def edit_answer(self, request_id: str, question_id: str, value: str, reason: str, analyst: str) -> CaseView:
        """An analyst's correction of a questionnaire answer, with the reason, while the request
        awaits review. Any question can be answered, also one the agents left without an answer
        (when the company was not found, they answer none).

        The new answer cites no evidence: the agents' evidence backed the old value, not this one,
        and the audit log keeps the reason. Editing the case clears the pending interrupt, so the
        graph runs again to pause at human review once more (see `clear_flag`).
        """
        view = await self.expect(request_id, HUMAN_REVIEW)
        question = next((q for q in self.deps.questionnaire.questions if q.id == question_id), None)
        if question is None:
            raise NotFoundError(f"the questionnaire has no question {question_id}")
        new_value = checked_answer(question, value)
        answers = view.case.answers
        old = next((a for a in answers if a.question_id == question_id), None)
        if old is not None and old.value == new_value:
            raise InvalidAnswerError(f"{question_id} already says {new_value!r}")
        new = QuestionnaireAnswer(question_id=question_id, status=AnswerStatus.EDITED_BY_ANALYST, value=new_value, source=Source.ANALYST)
        edited = [new if a is old else a for a in answers] if old else [*answers, new]
        await self.graph.aupdate_state(_thread(request_id), {"answers": edited})
        self.deps.audit.record(request_id, analyst, Persona.ANALYST, "answer_edited", target=question_id, old_value=old.value if old else None, new_value=new_value, reason=reason.strip())
        await self._run_graph(None, request_id, None, recorded=False)  # back to the review step: nothing to account for
        return await self.load(request_id)

    async def clear_flag(self, request_id: str, flag_id: str, reason: str, reviewer: str) -> CaseView:
        """A reviewer's clearing of a risk flag, with the reason, while the request awaits review.

        The suggested risk tier stays as the rules set it: a reviewer who decides on a lower level
        overrides it, with a reason, at the decision. Editing the case clears the pending
        interrupt, so the graph runs again to pause at human review once more; that node does
        nothing before it asks, so nothing is repeated.
        """
        view = await self.expect(request_id, HUMAN_REVIEW)
        flags = view.case.flags
        flag = next((f for f in flags if f.flag_id == flag_id and f.status is FlagStatus.OPEN), None)
        if flag is None:
            raise NotFoundError(f"{request_id} has no open flag {flag_id}")
        cleared = RiskFlag.model_validate({**flag.model_dump(), "status": FlagStatus.CLEARED, "cleared_reason": reason.strip()})
        await self.graph.aupdate_state(_thread(request_id), {"flags": [cleared if f is flag else f for f in flags]})
        self.deps.audit.record(request_id, reviewer, Persona.REVIEWER, "flag_cleared", target=flag_id, old_value=FlagStatus.OPEN, new_value=FlagStatus.CLEARED, reason=cleared.cleared_reason)
        await self._run_graph(None, request_id, None, recorded=False)  # back to the review step: nothing to account for
        return await self.load(request_id)

    async def load(self, request_id: str) -> CaseView:
        """The request as last saved, what it is waiting for, if anything, and the error it
        stopped on, if it did; the checkpoint keeps all three, so they survive a restart. A request
        whose run has not saved anything yet is the request as it was created."""
        snapshot = await self.graph.aget_state(_thread(request_id))
        if not snapshot.values:
            created = self.deps.audit.created_request(request_id)
            if created is None:
                raise NotFoundError(f"no request {request_id}")
            return CaseView(case=CaseState(request=created), waiting_for=None)
        waiting = snapshot.interrupts[0].value if snapshot.interrupts else None
        failed = next((RunFailure(step=task.name, error=_described(task.error)) for task in snapshot.tasks if task.error), None)
        return CaseView(case=CaseState.model_validate(snapshot.values), waiting_for=waiting, failed=failed)

    async def requests(self) -> list[KYBRequest]:
        """Every request, newest first, with its status and risk tier as last saved."""
        found = []
        for created in reversed(self.deps.audit.created_requests()):
            snapshot = await self.graph.aget_state(_thread(created.request_id))
            found.append(KYBRequest.model_validate(snapshot.values["request"]) if snapshot.values else created)
        return found

    async def cases(self) -> list[CaseState]:
        """Every request's case as last saved, newest first: what the portfolio measures compare."""
        return [(await self.load(created.request_id)).case for created in reversed(self.deps.audit.created_requests())]

    async def expect(self, request_id: str, kind: str) -> CaseView:
        """The request, if it is waiting for this kind of answer."""
        view = await self.load(request_id)
        waiting = view.waiting_for
        if waiting is None or waiting.kind != kind:
            raise WrongStepError(f"{request_id} is not waiting for {kind}; it is waiting for {waiting.kind if waiting else 'nothing'}")
        return view

    async def _run_graph(self, start: CaseState | Command[Any] | None, request_id: str, progress: Progress | None, *, recorded: bool = True) -> None:
        """Runs the graph until it pauses or ends, telling `progress` each step as it finishes. A
        step that raises stops the run: the checkpoint keeps the step and its error (see `load`),
        the audit log records it, and `retry` runs that step again.

        The run is charged to its own budget (observability/costs.py) and traced, with the request
        ID as the trace's session. Past its time it stops, as a failed step does. What it used goes
        to the audit log, also when it fails; `recorded=False` for the re-pause after an edit,
        which only reaches the review step again."""
        budget = self.limits.budgets(self.deps.thresholds.budgets) if self.limits else self.deps.thresholds.budgets  # as they are now: a later change waits for the next run
        usage = RunUsage(budget)
        token = RUN_USAGE.set(usage)
        created = self.deps.audit.created_request(request_id)
        spend = SPEND.set(SpendContext(created.created_by if created else "agents", "pipeline", request_id))  # the run's calls are charged to the request's analyst
        try:
            with span("kyb-run", "agent", {"langfuse.session.id": request_id, "langfuse.trace.name": "kyb-run", "langfuse.trace.metadata.request_id": request_id}):
                async with asyncio.timeout(budget.run_seconds):
                    async for update in self.graph.astream(start, _thread(request_id), stream_mode="updates"):
                        for step in update:
                            if progress and step != "__interrupt__":
                                await progress(step)
        except TimeoutError:
            logger.warning("the run of %s ran out of time", request_id)
            self.deps.audit.record(request_id, "agents", Persona.ANALYST, "run_failed", target=None, reason=f"the run's budget of {budget.run_seconds:g} seconds is spent; run it again to carry on from the last finished step")
        except Exception as error:
            logger.exception("the run of %s stopped", request_id)
            snapshot = await self.graph.aget_state(_thread(request_id))
            step = next((task.name for task in snapshot.tasks if task.error), None)
            self.deps.audit.record(request_id, "agents", Persona.ANALYST, "run_failed", target=step, reason=f"{type(error).__name__}: {error}")
        finally:
            RUN_USAGE.reset(token)
            SPEND.reset(spend)
            if recorded:
                self.deps.audit.record(request_id, "agents", Persona.ANALYST, "run_usage", new_value=json.dumps(usage.summary()))
            await self._summarise(request_id)

    async def _summarise(self, request_id: str) -> None:
        """The request's summary for the reports, as the run left it; a failure is logged, never raised."""
        if self.summaries is None:
            return
        try:
            view = await self.load(request_id)
        except Exception:
            logger.exception("the summary of %s could not be read", request_id)
            return
        await asyncio.to_thread(self.summaries.write, view)

    async def summarise_missing(self) -> int:
        """Summarises each request that has none (made before the reports, or whose summary could
        not be written); returns how many."""
        if self.summaries is None:
            return 0
        missing = self.summaries.missing([created.request_id for created in self.deps.audit.created_requests()])
        for request_id in missing:
            await self._summarise(request_id)
        return len(missing)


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
        audit = AuditLog(services.engine)
        toolbox = await stack.enter_async_context(open_toolbox(services))
        saver = stack.enter_context(open_checkpointer(services.settings, checkpoint_serializer()))
        deps = Deps(
            tools=toolbox,
            llm=llm or LLMGateway.from_file(config / "models.yaml", services.pii, SpendLedger(services.engine)),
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
            injection=services.injection,
        )
        yield Pipeline(build_graph(deps).compile(checkpointer=saver), deps, RunLimitStore(services.engine, services.thresholds.budgets), RequestSummaries(services.engine))


def check_entity_choice(view: CaseView, company_number: str | None) -> None:
    """InvalidAnswerError for a number that was not among the companies offered: the resolver
    would take it for none of them, and a typing mistake would leave the company not found."""
    assert isinstance(view.waiting_for, ConfirmEntityPause)
    offered = [candidate.number for candidate in view.waiting_for.candidates]
    if company_number is not None and company_number not in offered:
        raise InvalidAnswerError(f"{company_number} was not offered; choose one of {', '.join(offered)}, or none of them")


def checked_answer(question: Question, value: str) -> str:
    """The value as the answer to this question, or InvalidAnswerError saying why it cannot be: a
    yes/no answer starts with Yes or No (details may follow), a date is YYYY-MM-DD."""
    value = value.strip()
    if not value:
        raise InvalidAnswerError(f"{question.id}: the answer is blank")
    if question.answer_type == "yes_no":
        word = re.match(r"(yes|no)\b", value, re.IGNORECASE)
        if word is None:
            raise InvalidAnswerError(f"{question.id}: a yes/no answer starts with Yes or No")
        return word.group(1).capitalize() + value[word.end() :]
    if question.answer_type == "date":
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            raise InvalidAnswerError(f"{question.id}: a date is written YYYY-MM-DD") from None
    return value


def _state_of(view: CaseView, *, started: bool) -> str:
    if view.waiting_for is not None:
        return f"it is waiting for {view.waiting_for.kind}"
    if view.case.request.status is RequestStatus.SUBMITTED:
        return "it is decided"
    return "it is finished" if started else "its run has not started"


def _described(error: Exception | str) -> str:
    """A stored error is its text already (read back from a checkpoint); a live one is named."""
    return error if isinstance(error, str) else f"{type(error).__name__}: {error}"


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
