"""The progress panel of a run: every step the agents take, the one under way, what is being done in it
right now, and how full the model's context is.

Built up from the run's events, all of them from its start, so a page opened in the middle of a run
shows what one open since the beginning shows.
"""

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

from verikyb.api.schemas import RUN_STEPS, ProgressEvent
from verikyb.observability.activity import ModelUse

LINES = 4  # of what was done last


@dataclass
class StepView:
    title: str
    state: str = "waiting"  # "waiting", "current" or "done"
    since: datetime | None = None
    seconds: float | None = None


@dataclass
class RunView:
    steps: dict[str, StepView] = field(default_factory=lambda: {name: StepView(title) for name, title in RUN_STEPS.items()})
    now: str = "Starting"
    since: datetime | None = None
    log: deque[str] = field(default_factory=lambda: deque(maxlen=LINES))
    use: ModelUse | None = None
    ended: str | None = None  # how the run ended: "waiting", "submitted", "failed", "stopped" or "lost"

    @property
    def done(self) -> int:
        return sum(step.state == "done" for step in self.steps.values())

    def add(self, event: ProgressEvent) -> None:
        step = self.steps.get(event.step or "")
        if event.kind == "start" and step:
            step.state, step.since = "current", event.at
            self.now, self.since = event.label, event.at
            self.log.clear()
        elif event.kind == "doing":
            self.use = event.use or self.use
            if not self.log or self.log[-1] != event.label:
                self.log.append(event.label)
        elif event.kind == "step" and step:
            step.state = "done"
            step.seconds = (event.at - step.since).total_seconds() if step.since else None
            for before in list(self.steps)[: list(self.steps).index(event.step or "")]:
                self.steps[before].state = "done"  # a run resumed after a pause: they were done before it
        elif event.kind == "done":
            self.now, self.ended = event.label, event.outcome
            self.log.clear()
            for current in self.steps.values():
                if current.state == "current":
                    current.state = "stopped" if event.outcome in ("failed", "stopped") else "waiting"

    def lost(self, message: str) -> None:
        self.now, self.ended = message, "lost"
        self.log.clear()


def duration(seconds: float | None) -> str:
    if seconds is None:
        return ""
    return f"{seconds:.0f} s" if seconds < 60 else f"{int(seconds // 60)} min {int(seconds % 60)} s"
