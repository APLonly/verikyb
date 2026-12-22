"""Runs requests in the background, and streams their progress to anyone watching.

Each request runs as an asyncio task inside the API process, so the call that starts a run returns
at once and the run carries on without it. Each step that starts, what is being done in it (the
source asked, the model called) and each step that ends is kept and fanned out to every listener: a
page opened mid-run gets everything so far, then the live events. Every stream ends with one `done`
event saying how the run ended.

A restart loses the runs in progress (their checkpoints keep what was done) and the steps kept for
listeners; a queue backed by Redis, surviving restarts and spreading across processes, is not built.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from weakref import WeakValueDictionary

from verikyb.agents.runner import Progress, WrongStepError
from verikyb.api.schemas import ProgressEvent
from verikyb.case import CaseView
from verikyb.models import RequestStatus
from verikyb.observability.activity import ACTIVITY, Activity

logger = logging.getLogger(__name__)
Work = Callable[[Progress], Awaitable[CaseView]]  # told each step as it finishes; returns the request as it ended
Load = Callable[[str], Awaitable[CaseView]]

STEP_LABELS = {
    "intake": "Request accepted",
    "entity_resolver": "Company identified in the registers",
    "document_agent": "Documents read",
    "registry_verifier": "Documents checked against the registry",
    "ownership_investigator": "Ownership traced",
    "screening_agent": "Sanctions and PEP screening done",
    "adverse_media_agent": "News checked",
    "financials_agent": "Financials collected",
    "questionnaire_filler": "Questionnaire filled",
    "risk_officer": "Risk rules applied",
    "report_writer": "Report written",
    "critic": "Report checked against the evidence",
    "human_review": "Review recorded",
    "decision": "Decision submitted",
}
WAITING_LABELS = {
    "human_review": "Waiting for review",
    "second_review": "Waiting for a second reviewer",
    "confirm_entity": "Waiting for the analyst to confirm the company",
}


class Worker:
    def __init__(self, load: Load) -> None:
        self._load = load  # the request as saved, for a listener who comes when no run is going
        # The event loop keeps only a weak reference to a task: this holds each run until it ends.
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._history: dict[str, list[ProgressEvent]] = {}  # the last run's events, per request
        self._listeners: dict[str, list[asyncio.Queue[ProgressEvent]]] = {}
        self._acting: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()  # requests a person is changing right now; a lock lasts while someone holds or waits for it

    def submit(self, request_id: str, work: Work) -> None:
        if self.is_running(request_id):
            raise WrongStepError(f"the agents are already working on {request_id}")
        if request_id in self._acting:
            raise WrongStepError(f"{request_id} is being changed; try again when that is done")
        self._history[request_id] = []
        self._tasks[request_id] = asyncio.create_task(self._run(request_id, work), name=f"run {request_id}")

    def is_running(self, request_id: str) -> bool:
        return request_id in self._tasks

    @asynccontextmanager
    async def acting_on(self, request_id: str) -> AsyncIterator[None]:
        """For a change a person waits for (an edit, a decision): one at a time per request, and
        never during a run. A second one, such as another answer saved right after the first, waits
        for it, and must then look at the request again: without that, two reviewers deciding at once
        could both find it waiting for review, and the second decision would land on the next question."""
        if self.is_running(request_id):
            raise WrongStepError(f"the agents are working on {request_id}; wait for them to pause")
        turn = self._acting.setdefault(request_id, asyncio.Lock())
        async with turn:
            yield

    async def stop(self) -> None:
        """At shutdown: cancel the runs still going and wait for them; each tells its listeners
        it stopped. Their checkpoints keep the steps already done."""
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for request_id in list(self._tasks):  # cancelled before it began, so it never said so
            self._publish(request_id, _done("stopped", "The agents stopped before finishing"))
            del self._tasks[request_id]

    async def events(self, request_id: str) -> AsyncIterator[ProgressEvent]:
        """The steps done so far, then live ones, then `done`. With no run going: the last run's
        steps, if this process saw it, then `done` for the request as it is now, which may have
        moved on since (a decision made, say)."""
        queue: asyncio.Queue[ProgressEvent] = asyncio.Queue()
        listeners = self._listeners.setdefault(request_id, [])
        listeners.append(queue)  # before the history is copied, so no event falls between the two
        past = list(self._history.get(request_id, []))
        try:
            if not self.is_running(request_id):
                for event in past:
                    if event.kind != "done":
                        yield event
                yield ending(await self._load(request_id))
                return
            for event in past:
                yield event
            while True:
                event = await queue.get()
                yield event
                if event.kind == "done":
                    return
        finally:
            listeners.remove(queue)
            if not listeners:
                self._listeners.pop(request_id, None)

    async def _run(self, request_id: str, work: Work) -> None:
        async def progress(step: str) -> None:
            self._publish(request_id, ProgressEvent(kind="step", step=step, label=STEP_LABELS.get(step, step.replace("_", " ").capitalize()), at=_now()))

        def doing(activity: Activity) -> None:
            self._publish(request_id, ProgressEvent(kind="start" if activity.step else "doing", step=activity.step, label=activity.text or STEP_LABELS.get(activity.step or "", "Working"), use=activity.use, at=_now()))

        last = _done("stopped", "The agents stopped before finishing")
        watched = ACTIVITY.set(doing)
        try:
            last = ending(await work(progress))
        except Exception as error:
            # The runner keeps a failed step in the checkpoint itself; this is anything that escaped it.
            logger.exception("the background run of %s failed", request_id)
            last = _done("failed", f"The run stopped: {type(error).__name__}: {error}")
        finally:  # cancelled at shutdown included: listeners always get their done event
            ACTIVITY.reset(watched)
            self._publish(request_id, last)
            del self._tasks[request_id]  # in the same step as done, so no listener sees one without the other

    def _publish(self, request_id: str, event: ProgressEvent) -> None:
        self._history[request_id].append(event)
        for queue in self._listeners.get(request_id, []):
            queue.put_nowait(event)


def ending(view: CaseView) -> ProgressEvent:
    """The done event for a request as saved: stopped on an error, paused for a person, decided,
    or none of these, so stopped before finishing."""
    if view.failed is not None:
        return _done("failed", f"The run stopped at {view.failed.step.replace('_', ' ')}: {view.failed.error}")
    if view.waiting_for is not None:
        return _done("waiting", WAITING_LABELS.get(view.waiting_for.kind, f"Waiting for {view.waiting_for.kind}"))
    if view.case.request.status is RequestStatus.SUBMITTED:
        return _done("submitted", "Decision submitted")
    return _done("stopped", "The agents stopped before finishing")


def _done(outcome: str, label: str) -> ProgressEvent:
    return ProgressEvent.model_validate({"kind": "done", "outcome": outcome, "label": label, "at": _now()})


def _now() -> datetime:
    return datetime.now(UTC)
