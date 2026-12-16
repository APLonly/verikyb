"""FinancialsAgent: multi-year financials and ratios, all computed in code.

UK companies come from their iXBRL accounts at Companies House; a US-listed parent from its 10-K
facts on EDGAR. A figure a filing does not contain stays missing, and so does every ratio that
needs it. The free sources have nothing for the Indian mock registry, and some UK companies file
only on paper: both are reported as unavailable rather than filled in or left silently empty.
"""

from typing import Any

from pydantic import TypeAdapter

from verikyb.agents.deps import Deps, evidence
from verikyb.agents.tools import ToolUnavailableError
from verikyb.case import CaseState
from verikyb.finance.ratios import compute_ratios
from verikyb.mcp_server.schemas import Tool
from verikyb.models import Evidence, FinancialYear, Source

YEARS = TypeAdapter(list[FinancialYear])
FIGURES = ("revenue", "operating_profit", "net_income", "total_assets", "total_liabilities", "current_assets", "current_liabilities", "equity", "cash")


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    registry = case.registry
    if registry is None:
        return {}
    if case.request.jurisdiction != "GB":
        return {"unavailable": ["financials: no free filings source for this jurisdiction"]}
    rid, unavailable = case.request.request_id, []
    update: dict[str, Any] = {}
    years: list[FinancialYear] = []
    try:
        years = await deps.tools.call(Tool.GET_FINANCIALS, {"entity_id": registry.number, "source": "companies_house"}, YEARS)
        update |= {"financials": years, "ratios": compute_ratios(years)}
        if not years:
            unavailable.append("UK financials: no machine-readable accounts filed (paper or PDF only, or none yet)")
    except ToolUnavailableError as error:
        unavailable.append(f"UK financials: {error}")
    parent_years: list[FinancialYear] = []
    if cik := deps.us_parents.get(registry.number):
        try:
            parent_years = await deps.tools.call(Tool.GET_FINANCIALS, {"entity_id": cik, "source": "edgar"}, YEARS)
            update["parent_financials"] = parent_years
        except ToolUnavailableError as error:
            unavailable.append(f"US parent financials: {error}")
    return {**update, "evidence": _filings(rid, years + parent_years), "unavailable": unavailable}


def _filings(rid: str, years: list[FinancialYear]) -> list[Evidence]:
    """One evidence record per filing the figures cite, naming the periods it covers."""
    periods: dict[str, list[str]] = {}
    for year in years:
        for name in FIGURES:
            if figure := getattr(year, name):
                periods.setdefault(figure.evidence_id, []).append(str(year.period_end))
    found = []
    for evidence_id, ends in periods.items():
        source, key = evidence_id.split(":", 1)
        found.append(evidence(rid, Source(source), key, f"Filed accounts covering periods ending {', '.join(sorted(set(ends)))}"))
    return found
