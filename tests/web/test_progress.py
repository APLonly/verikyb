"""The progress panel, built from a run's events: what is done, what is under way and what is to come,
for a run that finishes, pauses, is resumed, stops or is lost sight of."""

from datetime import UTC, datetime, timedelta

import pytest

from verikyb.api.schemas import RUN_STEPS, ProgressEvent
from verikyb.observability.activity import ModelUse
from verikyb.web.progress import LINES, RunView, duration

START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
USE = ModelUse(prompt_tokens=2_000, context_tokens=128_000, run_tokens=5_000, run_limit=200_000, calls=1)


class Run:
    """A run's events, each a second after the one before."""

    def __init__(self) -> None:
        self.view, self.now = RunView(), START

    def add(self, kind: str, label: str = "x", *, seconds: float = 1, **fields: object) -> None:
        self.now += timedelta(seconds=seconds)
        self.view.add(ProgressEvent.model_validate({"kind": kind, "label": label, "at": self.now, **fields}))

    def step(self, name: str, *, seconds: float = 2) -> None:
        self.add("start", f"Doing {name}", step=name)
        self.add("step", f"Done {name}", step=name, seconds=seconds)

    @property
    def states(self) -> list[str]:
        return [step.state for step in self.view.steps.values()]


@pytest.fixture
def run() -> Run:
    return Run()


def test_before_the_first_event_every_step_is_to_come(run: Run) -> None:
    assert [step.title for step in run.view.steps.values()] == list(RUN_STEPS.values())
    assert set(run.states) == {"waiting"}
    assert (run.view.now, run.view.done, run.view.ended) == ("Starting", 0, None)


def test_a_step_is_current_from_its_start_and_done_with_its_time_at_its_end(run: Run) -> None:
    run.add("start", "Searching the registers", step="entity_resolver")
    current = (run.view.now, run.view.steps["entity_resolver"].state, run.view.since)
    run.add("step", "Company identified", step="entity_resolver", seconds=4)

    step = run.view.steps["entity_resolver"]
    assert current == ("Searching the registers", "current", START + timedelta(seconds=1))
    assert (step.state, step.seconds) == ("done", 4)


def test_what_is_being_done_is_listed_newest_last_and_starts_again_with_each_step(run: Run) -> None:
    run.add("start", "Screening", step="screening_agent")
    for number in range(LINES + 2):
        run.add("doing", f"Checking party {number}")
        run.add("doing", f"Checking party {number}")  # said twice, listed once
    listed = list(run.view.log)
    run.add("start", "Searching the news", step="adverse_media_agent")

    assert listed == [f"Checking party {number}" for number in range(2, LINES + 2)]
    assert list(run.view.log) == []


def test_how_full_the_context_is_stays_until_the_next_model_call(run: Run) -> None:
    run.add("start", step="screening_agent")
    run.add("doing", "Asking the model", use=USE)
    run.add("doing", "Checking a list")  # not a model call
    kept = run.view.use
    run.add("doing", "Asking the model again", use=USE.model_copy(update={"calls": 2}))

    assert kept == USE
    assert run.view.use is not None
    assert run.view.use.calls == 2


def test_a_run_that_pauses_for_a_person_leaves_no_step_under_way(run: Run) -> None:
    for name in RUN_STEPS:
        run.step(name)
    run.add("done", "Waiting for review", outcome="waiting")

    assert set(run.states) == {"done"}
    assert (run.view.done, run.view.now, run.view.ended, list(run.view.log)) == (len(RUN_STEPS), "Waiting for review", "waiting", [])


def test_a_step_that_paused_for_the_analyst_is_to_come_again_not_failed(run: Run) -> None:
    run.step("intake")
    run.add("start", step="entity_resolver")
    run.add("done", "Waiting for the analyst to confirm the company", outcome="waiting")

    assert run.view.steps["entity_resolver"].state == "waiting"


def test_a_run_resumed_half_way_shows_the_steps_before_as_done(run: Run) -> None:
    """The events are of the resumed run only: it starts where the analyst's answer took it."""
    run.step("entity_resolver")

    assert run.states[:2] == ["done", "done"]
    assert run.view.steps["intake"].seconds is None  # not known: another run did it
    assert set(run.states[2:]) == {"waiting"}


@pytest.mark.parametrize("outcome", ["failed", "stopped"])
def test_the_step_a_run_stopped_in_is_marked(run: Run, outcome: str) -> None:
    run.step("intake")
    run.add("start", step="entity_resolver")
    run.add("done", "The run stopped at entity resolver: registry down", outcome=outcome)

    assert run.view.steps["entity_resolver"].state == "stopped"
    assert (run.view.ended, run.view.now) == (outcome, "The run stopped at entity resolver: registry down")


def test_losing_sight_of_a_run_says_so_and_does_not_call_it_failed(run: Run) -> None:
    run.step("intake")
    run.add("start", step="entity_resolver")
    run.view.lost("The live updates stopped. Reload the page to see how the run stands.")

    assert (run.view.ended, run.view.now) == ("lost", "The live updates stopped. Reload the page to see how the run stands.")
    assert run.view.steps["entity_resolver"].state == "current"  # it may well be going on


def test_the_decisions_steps_after_the_review_are_not_part_of_the_panel(run: Run) -> None:
    run.add("start", "Submitting", step="decision")
    run.add("step", "Decision submitted", step="decision")

    assert set(run.states) == {"waiting"}
    assert run.view.done == 0


@pytest.mark.parametrize(("seconds", "said"), [(None, ""), (0.4, "0 s"), (12.4, "12 s"), (59.4, "59 s"), (60, "1 min 0 s"), (200, "3 min 20 s")])
def test_a_time_is_said_in_seconds_then_minutes(seconds: float | None, said: str) -> None:
    assert duration(seconds) == said
