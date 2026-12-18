"""What each tab shows, as the facts the chat answers from, and the evidence it cites: the scope.

The scope is read out of the tab's content itself, so it always follows what the tab shows and
never goes stale: a question on the Finances tab cannot be answered from ownership records.
"""

import json
from collections.abc import Iterable
from typing import Any

from pydantic import BaseModel

from verikyb.case import CaseState
from verikyb.config import Questionnaire
from verikyb.finance.concentration import Concentration
from verikyb.graph.profile import profile
from verikyb.models import Evidence, FlagStatus, RiskFlag, RiskLevel, Tab

SEVERITY = {RiskLevel.HIGH: 0, RiskLevel.MEDIUM: 1, RiskLevel.LOW: 2}


def tab_content(case: CaseState, tab: Tab, questionnaire: Questionnaire, concentration: Concentration | None = None) -> dict[str, Any]:
    """The tab's content, JSON-ready. `concentration` is needed on the Concentration tab only;
    without it that tab says the measures were not given, never that there are none."""
    customer = case.customer.model_dump(mode="json") if case.customer else None
    match tab:
        case Tab.SUMMARY:
            return {
                "request": case.request.model_dump(mode="json"),
                "customer": customer,
                "summary": case.report.summary if case.report else None,
                "open_risk_flags": _dump(f for f in case.flags if f.status is FlagStatus.OPEN),
                "document_issues": _dump(case.document_issues),
                "latest_financials": _dump(case.financials[:1]),
                "not_available": case.unavailable,
                "withheld": case.withheld,
            }
        case Tab.QUESTIONNAIRE:
            answers = {a.question_id: a for a in case.answers}
            return {"answers": [{"question": q.text, **(answers[q.id].model_dump(mode="json") if q.id in answers else {"question_id": q.id, "status": "not answered"})} for q in questionnaire.questions]}
        case Tab.REPORT:
            return {"report": case.report.model_dump(mode="json") if case.report else None, "removed_by_critic": case.critic_notes}
        case Tab.PROFILE:
            return {"customer": customer, "profile": profile(case).model_dump(mode="json")}
        case Tab.FINANCES:
            return {"financials": _dump(case.financials), "parent_financials": _dump(case.parent_financials), "ratios": _dump(case.ratios)}
        case Tab.RISKS:
            return {"risk_flags": _dump(sorted(case.flags, key=_open_and_severe))}
        case Tab.INSIGHTS:
            return {"insights": _dump(case.insights)}
        case Tab.CONCENTRATION:
            return {"concentration": concentration.model_dump(mode="json") if concentration else "not given"}


def cited_evidence(case: CaseState, content: dict[str, Any]) -> list[Evidence]:
    """The request's evidence that the tab's content cites. Each ID is matched as a whole JSON
    string, quotes included, so "companies_house:1" never matches inside "companies_house:10"."""
    text = json.dumps(content, default=str, ensure_ascii=False)
    return [e for e in case.evidence if json.dumps(e.evidence_id, ensure_ascii=False) in text]


def _open_and_severe(flag: RiskFlag) -> tuple[bool, int]:
    """Open flags first, the most severe first."""
    return flag.status is not FlagStatus.OPEN, SEVERITY[flag.severity]


def _dump[M: BaseModel](items: Iterable[M]) -> list[dict[str, Any]]:
    return [item.model_dump(mode="json") for item in items]
