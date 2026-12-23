"""The API's request and response contract, beyond the domain models themselves. Shared with the
web client, so no FastAPI imports."""

from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, StringConstraints, model_validator

from verikyb.case import CaseView
from verikyb.config import Question
from verikyb.models import ChatMessage, DecisionOutcome, DomainModel, KYBRequest, RiskLevel
from verikyb.observability.activity import ModelUse

# What a new request's form accepts. Surrounding spaces are dropped before the limits apply, so a
# name of only spaces is refused, not saved blank.
CustomerName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
CompanyNumber = Annotated[str, StringConstraints(strip_whitespace=True, max_length=30, pattern=r"^[A-Za-z0-9]*$")]
Jurisdiction = Literal["GB", "IN"]  # the registries the agents can search
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]  # never blank


# The agents' steps in the order they are taken, as the progress panel names them. (The graph has them
# in agents/graph.py; a test keeps the two alike, as the UI does not load the agents.)
RUN_STEPS = {
    "intake": "Accept the request",
    "entity_resolver": "Find the company",
    "document_agent": "Read the documents",
    "registry_verifier": "Compare documents and registry",
    "ownership_investigator": "Trace the ownership",
    "screening_agent": "Screen for sanctions and PEPs",
    "adverse_media_agent": "Search the news",
    "financials_agent": "Collect the accounts",
    "questionnaire_filler": "Fill in the questionnaire",
    "risk_officer": "Apply the risk rules",
    "report_writer": "Write the report",
    "critic": "Check every claim",
}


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
    """One message on a request's live status stream: a step that starts, what is being done in it, a
    step the agents finished, or, last, how the run ended. Every stream ends with exactly one `done`
    event."""

    kind: Literal["start", "doing", "step", "done"]
    label: str  # for people: "Ownership traced", "Waiting for review"
    at: AwareDatetime
    step: str | None = None  # the graph step that starts or finished, on those events
    use: ModelUse | None = None  # on a call to a model: how full its context is, and the run's budget
    # On the done event: paused for a person, decided, stopped on an error, or stopped before
    # finishing (the API was shut down mid-run).
    outcome: Literal["waiting", "submitted", "failed", "stopped"] | None = None

    @model_validator(mode="after")
    def _step_or_outcome(self) -> Self:
        if (self.kind in ("start", "step")) != (self.step is not None) or (self.kind == "done") != (self.outcome is not None):
            raise ValueError("an event of a step names it; a done event, its outcome")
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


class AnswerEdit(DomainModel):
    """An analyst's correction of a questionnaire answer. A yes/no answer starts with Yes or No;
    a date is YYYY-MM-DD."""

    value: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    reason: Reason  # why the agents' answer was wrong: kept in the audit log


class DecisionForm(DomainModel):
    """A reviewer's decision. Who decided is the caller, never a field of the form."""

    outcome: DecisionOutcome
    risk_level: RiskLevel
    override_reason: Reason | None = None  # needed when the risk level differs from the suggested one


class SecondReviewForm(DomainModel):
    """A second reviewer's answer to a high-risk approval: sign it off, or send it back."""

    approve: bool = True
    reason: Reason | None = None  # needed to send it back

    @model_validator(mode="after")
    def _reason_to_send_back(self) -> Self:
        if not self.approve and self.reason is None:
            raise ValueError("sending a decision back needs a reason")
        return self


class EntityChoice(DomainModel):
    """The analyst's pick among the companies offered, or null when none of them is the customer."""

    company_number: str | None


class FlagClearing(DomainModel):
    reason: Reason  # why the flag does not apply: kept on the flag and in the audit log


class ChatThread(DomainModel):
    """The caller's own conversation about a request, in order, and the questions the tab suggests."""

    messages: list[ChatMessage]
    suggestions: list[str]


class ChatQuestion(DomainModel):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]  # never blank, once trimmed
