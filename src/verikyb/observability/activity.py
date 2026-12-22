"""What the agents are doing right now, for whoever is watching a run.

A step says that it starts, a tool what it looks up, and the model gateway what it asks and how full
the model's context is. They say it through `ACTIVITY`, a context variable the worker sets around a
run; where nobody watches (the command line, the tests), it is not set and nothing is said.
"""

from collections.abc import Callable
from contextvars import ContextVar

from verikyb.models import DomainModel


class ModelUse(DomainModel):
    """One model call's prompt against what the model can take in, and the run so far against its
    budget. Counted before the call, so an estimate: models count tokens a little differently."""

    prompt_tokens: int
    context_tokens: int | None  # what the model can take in; None when config/models.yaml does not say
    run_tokens: int
    run_limit: int
    calls: int  # model calls in this run, this one included


class Activity(DomainModel):
    text: str  # for people: "Checking Eleanor Marsh against the sanctions lists"
    step: str | None = None  # the step this starts, when it is a step's start
    use: ModelUse | None = None


ACTIVITY: ContextVar[Callable[[Activity], None] | None] = ContextVar("activity", default=None)


def tell(text: str, *, step: str | None = None, use: ModelUse | None = None) -> None:
    if watcher := ACTIVITY.get():
        watcher(Activity(text=text, step=step, use=use))
