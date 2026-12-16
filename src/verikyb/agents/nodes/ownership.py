"""OwnershipInvestigator: who owns and controls the customer, through every chain.

The arithmetic (effective ownership, beneficial owners, cycles) is done by the `ownership_paths`
tool in plain code; this node records the result and the evidence behind each holding. A company
whose own owners could not be traced is listed as unavailable: an ownership chain that stops early
must never look complete.
"""

from collections import defaultdict
from typing import Any

from pydantic import TypeAdapter

from verikyb.agents.deps import Deps, evidence
from verikyb.agents.tools import ToolUnavailableError
from verikyb.case import CaseState
from verikyb.graph.ownership import OwnershipAnalysis
from verikyb.mcp_server.schemas import Tool
from verikyb.models import Source

ANALYSIS = TypeAdapter(OwnershipAnalysis)


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    if case.registry is None:
        return {}
    arguments = {"company_number": case.registry.number, "jurisdiction": case.request.jurisdiction}
    try:
        analysis = await deps.tools.call(Tool.OWNERSHIP_PATHS, arguments, ANALYSIS)
    except ToolUnavailableError as error:
        return {"unavailable": [f"ownership: {error}"]}
    names = {party.party_id: party.name for party in analysis.parties}
    holdings: dict[str, list[str]] = defaultdict(list)  # evidence ID -> what that record discloses
    for edge in analysis.edges:
        band = f"{edge.min_pct:g}-{edge.max_pct:g}%" if edge.min_pct is not None and edge.max_pct is not None else "control without a disclosed share"
        holdings[edge.evidence_ids[0]].append(f"{names[edge.owner_id]} holds {band} of {names[edge.owned_id]}")
    found = []
    for evidence_id, lines in holdings.items():
        source, key = evidence_id.split(":", 1)
        found.append(evidence(case.request.request_id, Source(source), key, "; ".join(lines)))
    return {"ownership": analysis, "evidence": found, "unavailable": [f"ownership: owners of {line}" for line in analysis.untraced]}
