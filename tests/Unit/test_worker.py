"""The background worker: runs carry on alone, listeners get the steps so far and then the live
ones, and every stream ends with one done event."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest

from verikyb.agents.graph import STEPS
from verikyb.agents.runner import Progress, WrongStepError
from verikyb.api.schemas import ProgressEvent
from verikyb.api.worker import STEP_LABELS, WAITING_LABELS, Worker, ending
from verikyb.case import CaseState, CaseView, ConfirmEntityPause, HumanReviewPause, RunFailure, SecondReviewPause
from verikyb.models import DecisionOutcome, KYBRequest, RequestStatus, RiskLevel

REQUEST = KYBRequest(request_id="KYB-01", customer_name="Ardent Freight Services Ltd", jurisdiction="GB", created_by="analyst-1", created_at=datetime(2026, 12, 1, tzinfo=UTC))
WAITING = CaseView(case=CaseState(request=REQUEST), waiting_for=HumanReviewPause(request_id="KYB-01", suggested_risk_level=RiskLevel.HIGH, flags=2))
SUBMITTED = CaseView(case=CaseState(request=REQUEST.model_copy(update={"status": RequestStatus.SUBMITTED})), waiting_for=None)


class Saved:
    """The request as the pipeline last saved it."""

    def __init__(self, view: CaseView = WAITING) -> None:
        self.view = view

    async def __call__(self, request_id: str) -> CaseView:
        return self.view


class Gated:
    """Work that finishes each step only when the test lets it, then returns `view`."""

    def __init__(self, steps: list[str], view: CaseView = WAITING) -> None:
        self.steps, self.view = steps, view
        self.gates = [asyncio.Event() for _ in steps]

    async def __call__(self, progress: Progress) -> CaseView:
        for step, gate in zip(self.steps, self.gates, strict=True):
            await gate.wait()
            await progress(step)
        return self.view


async def _all(events: AsyncIterator[ProgressEvent]) -> list[ProgressEvent]:
    return [event async for event in events]


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _shown(events: list[ProgressEvent]) -> list[str]:
    return [event.step or f"done:{event.outcome}" for event in events]


@pytest.mark.anyio
async def test_a_late_listener_gets_the_steps_so_far_then_the_live_ones_then_done() -> None:
    worker, work = Worker(Saved()), Gated(["intake", "entity_resolver", "risk_officer"])
    worker.submit("KYB-01", work)
    work.gates[0].set()
    work.gates[1].set()
    await _settle()

    listening = asyncio.create_task(_all(worker.events("KYB-01")))
    await _settle()
    work.gates[2].set()
    events = await listening

    assert _shown(events) == ["intake", "entity_resolver", "risk_officer", "done:waiting"]
    assert [e.label for e in events] == ["Request accepted", "Company identified in the registers", "Risk rules applied", "Waiting for review"]
    assert not worker.is_running("KYB-01")


@pytest.mark.anyio
async def test_the_run_carries_on_when_its_listener_leaves() -> None:
    worker, work = Worker(Saved()), Gated(["intake", "risk_officer"])
    worker.submit("KYB-01", work)
    work.gates[0].set()

    stream = worker.events("KYB-01")
    assert (await anext(stream)).step == "intake"
    await stream.aclose()  # the page was closed
    work.gates[1].set()
    await _settle()

    assert not worker.is_running("KYB-01")
    assert _shown(await _all(worker.events("KYB-01"))) == ["intake", "risk_officer", "done:waiting"]


@pytest.mark.anyio
async def test_with_no_run_going_the_stream_is_the_done_event_for_the_request_as_it_is_now() -> None:
    saved = Saved()
    worker = Worker(saved)

    assert _shown(await _all(worker.events("KYB-01"))) == ["done:waiting"]  # never run in this process

    worker.submit("KYB-01", Gated([]))
    await _settle()
    saved.view = SUBMITTED  # decided since the run paused

    assert _shown(await _all(worker.events("KYB-01"))) == ["done:submitted"]


@pytest.mark.anyio
async def test_work_that_raises_ends_the_stream_with_a_failed_done_event() -> None:
    gate = asyncio.Event()

    async def broken(progress: Progress) -> CaseView:
        await progress("intake")
        await gate.wait()
        raise RuntimeError("the disk is full")

    worker = Worker(Saved())
    worker.submit("KYB-01", broken)
    listening = asyncio.create_task(_all(worker.events("KYB-01")))
    await _settle()
    gate.set()
    events = await listening

    assert _shown(events) == ["intake", "done:failed"]
    assert events[-1].label == "The run stopped: RuntimeError: the disk is full"
    assert not worker.is_running("KYB-01")


@pytest.mark.anyio
async def test_stopping_the_worker_ends_every_stream_with_a_stopped_done_event() -> None:
    worker, work = Worker(Saved()), Gated(["intake", "risk_officer"])
    worker.submit("KYB-01", work)
    worker.submit("KYB-02", Gated(["intake"]))
    work.gates[0].set()
    await asyncio.sleep(0)
    listening = [asyncio.create_task(_all(worker.events(rid))) for rid in ("KYB-01", "KYB-02")]
    await _settle()
    worker.submit("KYB-03", Gated([]))  # cancelled before it ever began

    await worker.stop()

    assert [_shown(await task) for task in listening] == [["intake", "done:stopped"], ["done:stopped"]]
    assert not any(worker.is_running(rid) for rid in ("KYB-01", "KYB-02", "KYB-03"))


@pytest.mark.anyio
async def test_one_run_per_request_at_a_time() -> None:
    worker, work = Worker(Saved()), Gated(["intake"])
    worker.submit("KYB-01", work)

    with pytest.raises(WrongStepError, match="already working on KYB-01"):
        worker.submit("KYB-01", Gated([]))
    worker.submit("KYB-02", Gated([]))  # another request is free to run
    work.gates[0].set()
    await _settle()

    assert not worker.is_running("KYB-01")
    worker.submit("KYB-01", Gated([]))  # once a run ends, the request can run again
    await worker.stop()


@pytest.mark.parametrize(
    ("view", "outcome", "label"),
    [
        (CaseView(case=CaseState(request=REQUEST), waiting_for=None, failed=RunFailure(step="ownership_investigator", error="TimeoutError: registry")), "failed", "The run stopped at ownership investigator: TimeoutError: registry"),
        (WAITING, "waiting", "Waiting for review"),
        (CaseView(case=CaseState(request=REQUEST), waiting_for=SecondReviewPause(request_id="KYB-01", first_reviewer="reviewer-1", outcome=DecisionOutcome.APPROVE, risk_level=RiskLevel.HIGH)), "waiting", "Waiting for a second reviewer"),
        (CaseView(case=CaseState(request=REQUEST), waiting_for=ConfirmEntityPause(request_id="KYB-01", reason="close names", candidates=[])), "waiting", "Waiting for the analyst to confirm the company"),
        (SUBMITTED, "submitted", "Decision submitted"),
        (CaseView(case=CaseState(request=REQUEST), waiting_for=None), "stopped", "The agents stopped before finishing"),
    ],
)
def test_the_done_event_says_how_the_run_ended(view: CaseView, outcome: str, label: str) -> None:
    done = ending(view)

    assert (done.kind, done.outcome, done.label, done.step) == ("done", outcome, label, None)


def test_every_step_and_pause_has_a_label() -> None:
    assert set(STEP_LABELS) == {name for name, _ in STEPS}
    assert set(WAITING_LABELS) == {"human_review", "second_review", "confirm_entity"}


def test_a_step_event_names_its_step_and_a_done_event_its_outcome() -> None:
    at = datetime(2026, 12, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match="a step event names its step"):
        ProgressEvent(kind="step", label="x", at=at)
    with pytest.raises(ValueError, match="a step event names its step"):
        ProgressEvent(kind="done", label="x", at=at, step="intake", outcome="waiting")
