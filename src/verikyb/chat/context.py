"""What the chat answers from: the whole case file, the same on every tab.

An answer that depended on the open tab would change when the same question is asked beside another,
so every question gets the whole file: what the agents and the analysts found, in parts, and the
request's evidence. An answer may cite that evidence, or a part of the file ("case:flags") for a fact
no record stands behind, such as that no flag was cleared.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from pydantic.main import IncEx
from pydantic_core import to_jsonable_python

from verikyb.case import CaseState, owner_evidence_ids
from verikyb.config import Questionnaire
from verikyb.finance.concentration import Concentration
from verikyb.graph.profile import profile
from verikyb.models import FIGURES, AnswerStatus, Evidence, FlagStatus, RiskFlag, Source, most_severe_first
from verikyb.wording import plain_note, policy_section

FILED_AS: IncEx = {figure: {"source_element"} for figure in FIGURES}  # the element a figure was filed as: long, and no reader asks


@dataclass(frozen=True)
class File:
    """One request as the chat reads it: the case, the questions of its questionnaire, and how it
    compares with the other requests (the portfolio measures need them all)."""

    case: CaseState
    questionnaire: Questionnaire
    measures: Concentration


def case_content(file: File) -> dict[str, Any]:
    """The case file, JSON-ready, each part under the name an answer cites it by. Internal IDs and rule
    names stay out, as a model would quote them; an empty list says that there is none."""
    case, ownership = file.case, file.case.ownership
    parts = {
        "request": case.request.model_dump(mode="json", exclude={"risk_tier"}) | {"risk_tier_the_rules_suggest": case.request.risk_tier},
        "decision": {"made": case.decision, "sent_back": case.returned_reviews},
        "customer": case.customer,
        "hierarchy": profile(case),
        "owners": ownership and ownership.model_dump(mode="json", exclude={"parties", "edges"}) | {"evidence_ids": owner_evidence_ids(case)},  # the parties and the edges are the hierarchy's
        "flags": {status: [_flag(flag) for flag in most_severe_first(case.flags) if flag.status is status] for status in FlagStatus},
        "screening": {"possible_matches": _without({"hit_id"}, case.screening_hits), "news": case.media},
        "documents": {"uploaded": _without({"fields"}, case.documents), "compared_with_the_register": case.field_checks, "issues": case.document_issues},  # each field read is an evidence record
        "checks_not_run": [plain_note(note) for note in case.unavailable],
        "withheld": case.withheld,
        "questionnaire": _questionnaire(file),
        "financials": _without(FILED_AS, case.financials),
        "us_parent_financials": _without(FILED_AS, case.parent_financials),
        "ratios": case.ratios,
        "insights": _without({"insight_id"}, case.insights),
        "concentration": file.measures,
        "report": case.report,
        "removed_by_critic": case.critic_notes,
    }
    return {f"case:{name}": to_jsonable_python(part) for name, part in parts.items()}


def _flag(flag: RiskFlag) -> dict[str, Any]:
    policies = [policy_section(citation) for citation in flag.policy_citations]
    return flag.model_dump(mode="json", include={"severity", "title", "cleared_reason", "evidence_ids"}, exclude_none=True) | {"policies": policies}


def _questionnaire(file: File) -> dict[str, list[dict[str, Any]]]:
    """Each question with its answer, by how it was answered."""
    answers = {answer.question_id: answer for answer in file.case.answers}
    found: dict[str, list[dict[str, Any]]] = {status.replace("_", " "): [] for status in (*AnswerStatus, "not_answered_yet")}
    for question in file.questionnaire.questions:
        answer = answers.get(question.id)
        given = answer.model_dump(mode="json", include={"value", "confidence", "evidence_ids"}, exclude_none=True) if answer else {}
        found[(answer.status if answer else "not_answered_yet").replace("_", " ")].append({"question": question.text, **given})
    return found


def readable(case: CaseState) -> list[Evidence]:
    """The evidence a model may read: all of the request's, but for a record that quotes a document's
    text because it reads as an instruction (agents/nodes/documents.py). People see it; no model does."""
    return [e for e in case.evidence if not (e.source is Source.DOCUMENT and e.evidence_id.endswith(":screening"))]


def citable(case: CaseState, content: dict[str, Any]) -> set[str]:
    """What an answer may cite: the request's evidence and the parts of its file. Anything else is a
    source it was never given."""
    return {e.evidence_id for e in case.evidence} | content.keys()


def _without[M: BaseModel](fields: IncEx, items: Iterable[M]) -> list[dict[str, Any]]:
    return [item.model_dump(mode="json", exclude=fields) for item in items]
