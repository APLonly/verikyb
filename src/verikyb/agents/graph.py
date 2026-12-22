"""The KYB pipeline as a LangGraph state graph, from intake to the reviewer's decision.

Every node is a plain async function `run(case, deps) -> changes`. The checkpointer saves the case
after each node, so a request pauses at an interrupt (an unclear registry
match, or human review) and resumes from the same point later, even in another process.
"""

import typing
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import Any, Protocol

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel

from verikyb.agents import critic, screening_agent_raw_sdk
from verikyb.agents.deps import Deps
from verikyb.agents.nodes import adverse_media, decision, documents, entity_resolver, financials, human_review, intake, ownership, questionnaire, registry_verifier, report_writer, risk_officer
from verikyb.case import CaseState
from verikyb.observability.activity import tell
from verikyb.observability.tracing import span

HUMAN_REVIEW, DECISION = "human_review", "decision"
Node = Callable[[CaseState, Deps], Awaitable[dict[str, Any]]]


class GraphNode(Protocol):
    """What LangGraph calls: the case only, with the dependencies already bound."""

    async def __call__(self, state: CaseState) -> dict[str, Any]: ...


STEPS: tuple[tuple[str, Node], ...] = (
    ("intake", intake.run),
    ("entity_resolver", entity_resolver.run),
    ("document_agent", documents.run),
    ("registry_verifier", registry_verifier.run),
    ("ownership_investigator", ownership.run),
    ("screening_agent", screening_agent_raw_sdk.run),
    ("adverse_media_agent", adverse_media.run),
    ("financials_agent", financials.run),
    ("questionnaire_filler", questionnaire.run),
    ("risk_officer", risk_officer.run),
    ("report_writer", report_writer.run),
    ("critic", critic.run),
    (HUMAN_REVIEW, human_review.run),
    (DECISION, decision.run),
)

# What each step does, for whoever watches the run.
DOING = {
    "intake": "Accepting the request",
    "entity_resolver": "Finding the company in the registers",
    "document_agent": "Reading the uploaded documents",
    "registry_verifier": "Comparing the documents with the registry",
    "ownership_investigator": "Tracing who owns and controls the company",
    "screening_agent": "Checking everyone against sanctions and PEP lists",
    "adverse_media_agent": "Searching the news",
    "financials_agent": "Collecting the filed accounts",
    "questionnaire_filler": "Filling in the KYB questionnaire",
    "risk_officer": "Applying the risk rules",
    "report_writer": "Writing the due diligence report",
    "critic": "Checking every claim against the evidence",
}


def build_graph(deps: Deps) -> StateGraph[CaseState]:
    """The steps in a straight line, START to END: every request takes the same path. The one
    turn back: a decision the second reviewer sent back goes to human review again."""
    graph = StateGraph(CaseState)
    previous = START
    for name, step in STEPS:
        graph.add_node(name, _bind(name, step, deps))
        if previous == HUMAN_REVIEW:
            graph.add_conditional_edges(HUMAN_REVIEW, _after_review, [HUMAN_REVIEW, name])
        else:
            graph.add_edge(previous, name)
        previous = name
    graph.add_edge(previous, END)
    return graph


def _after_review(case: CaseState) -> str:
    return DECISION if case.decision else HUMAN_REVIEW


def checkpoint_serializer() -> JsonPlusSerializer:
    """Only the case file's own models and enums may be revived from a checkpoint (besides
    LangGraph's safe built-ins), so a tampered checkpoint cannot construct arbitrary objects."""
    allowed: list[type] = sorted(_types(CaseState), key=lambda cls: (cls.__module__, cls.__qualname__))
    return JsonPlusSerializer(allowed_msgpack_modules=allowed)


def _bind(name: str, step: Node, deps: Deps) -> GraphNode:
    async def node(state: CaseState) -> dict[str, Any]:
        tell(DOING.get(name, ""), step=name)
        with span(name, "chain"):  # each step a span inside the run's trace
            return await step(state, deps)

    return node


def _types(model: type[BaseModel], seen: set[type] | None = None) -> set[type]:
    """Every model and enum reachable from `model`'s fields, inside `list[...]`, `X | None` and
    `Annotated[...]` too."""
    seen = set() if seen is None else seen
    seen.add(model)
    for field in model.model_fields.values():
        pending: list[Any] = [field.annotation]
        while pending:
            annotation = pending.pop()
            pending += typing.get_args(annotation)
            if isinstance(annotation, type) and annotation not in seen:
                if issubclass(annotation, BaseModel):
                    _types(annotation, seen)
                elif issubclass(annotation, Enum):
                    seen.add(annotation)
    return seen
