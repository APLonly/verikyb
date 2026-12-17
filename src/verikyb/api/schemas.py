"""The API's request and response contract, beyond the domain models themselves. Shared with the
web client, so no FastAPI imports."""

from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, StringConstraints, model_validator

from verikyb.case import CaseView
from verikyb.config import Question
from verikyb.models import DomainModel, KYBRequest

# What a new request's form accepts. Surrounding spaces are dropped before the limits apply, so a
# name of only spaces is refused, not saved blank.
CustomerName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
CompanyNumber = Annotated[str, StringConstraints(strip_whitespace=True, max_length=30, pattern=r"^[A-Za-z0-9]*$")]
Jurisdiction = Literal["GB", "IN"]  # the registries the agents can search


class ErrorResponse(DomainModel):
    """Why the API refused a call (a 4xx other than 422, whose detail lists the invalid fields)."""

    detail: str


class HealthResponse(DomainModel):
    status: Literal["ok"]
    version: str


class RequestDetail(CaseView):
    """One request as the workspace pages show it: the case, what it waits for, the error it
    stopped on, and whether the agents are working on it right now."""

    running: bool


class ProgressEvent(DomainModel):
    """One message on a request's live status stream: a step the agents finished, or, last, how
    the run ended. Every stream ends with exactly one `done` event."""

    kind: Literal["step", "done"]
    label: str  # for people: "Ownership traced", "Waiting for review"
    at: AwareDatetime
    step: str | None = None  # the graph step that finished, on a step event
    # On the done event: paused for a person, decided, stopped on an error, or stopped before
    # finishing (the API was shut down mid-run).
    outcome: Literal["waiting", "submitted", "failed", "stopped"] | None = None

    @model_validator(mode="after")
    def _step_or_outcome(self) -> Self:
        if (self.kind == "step") != (self.step is not None) or (self.kind == "done") != (self.outcome is not None):
            raise ValueError("a step event names its step; a done event, its outcome")
        return self


class RequestList(DomainModel):
    requests: list[KYBRequest]  # newest first


class QuestionView(DomainModel):
    """A questionnaire question as the workspace shows it, without the sources the agents use."""

    id: str
    section: str
    text: str
    answer_type: str
    customer_input: bool

    @classmethod
    def of(cls, question: Question) -> Self:
        return cls.model_validate(question.model_dump(include=set(cls.model_fields)))
