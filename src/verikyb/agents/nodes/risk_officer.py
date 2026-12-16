"""RiskOfficer: runs the rules engine and cites policy for every flag.

Every flag cites the internal policy rule its rule applies; policy search adds the closest
regulator guidance (FATF, RBI) for the customer's jurisdiction, when the corpus has it. When
policy search is unavailable, the flags still cite the internal rule. The rules, not a model, set
the suggested tier.
"""

from typing import Any

from pydantic import TypeAdapter

from verikyb.agents.deps import Deps
from verikyb.agents.tools import ToolUnavailableError
from verikyb.case import CaseState
from verikyb.mcp_server.schemas import Tool
from verikyb.models import RiskFlag
from verikyb.rag.retriever import PolicyHit
from verikyb.rules.risk_rules import INTERNAL_POLICY, RuleContext, evaluate, risk_tier

POLICY_HITS = TypeAdapter(list[PolicyHit])
GUIDANCE_PER_FLAG = 2


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    hits = evaluate(case, RuleContext(thresholds=deps.thresholds, high_risk=deps.high_risk, screen_real_firms=deps.screen_real_firms))
    flags, unavailable = [], []
    guidance_ok = True
    for number, hit in enumerate(hits, 1):
        citations = [f"{INTERNAL_POLICY}#{hit.policy_rule}"]
        if guidance_ok:
            try:
                guidance = await deps.tools.call(Tool.SEARCH_POLICY, {"query": hit.query, "jurisdiction": case.request.jurisdiction, "limit": GUIDANCE_PER_FLAG}, POLICY_HITS)
                citations += [g.chunk.chunk_id for g in guidance if g.chunk.chunk_id not in citations]
            except ToolUnavailableError as error:
                guidance_ok = False  # it will not answer the next flag either
                unavailable.append(f"policy search: {error}; flags cite the internal policy only")
        flags.append(RiskFlag(flag_id=f"FLAG-{number}", rule_id=hit.rule_id, category=hit.category, severity=hit.severity, title=hit.title, evidence_ids=hit.evidence_ids, policy_citations=citations))
    request = case.request.model_copy(update={"risk_tier": risk_tier(hits)})
    return {"flags": flags, "request": request, "unavailable": unavailable}
