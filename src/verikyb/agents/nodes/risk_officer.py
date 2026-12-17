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
    findings = evaluate(case, RuleContext(thresholds=deps.thresholds, high_risk=deps.high_risk, screen_real_firms=deps.screen_real_firms))
    flags, unavailable = [], []
    guidance_ok = True
    for number, finding in enumerate(findings, 1):
        citations = [f"{INTERNAL_POLICY}#{finding.policy_rule}"]
        if guidance_ok:
            try:
                guidance = await deps.tools.call(Tool.SEARCH_POLICY, {"query": finding.query, "jurisdiction": case.request.jurisdiction, "limit": GUIDANCE_PER_FLAG}, POLICY_HITS)
                citations += [g.chunk.chunk_id for g in guidance if g.chunk.chunk_id not in citations]
            except ToolUnavailableError as error:
                guidance_ok = False  # it will not answer the next flag either
                unavailable.append(f"policy search: {error}; flags cite the internal policy only")
        flags.append(RiskFlag(flag_id=f"FLAG-{number}", rule_id=finding.rule_id, category=finding.category, severity=finding.severity, title=finding.title, evidence_ids=finding.evidence_ids, policy_citations=citations))
    request = case.request.model_copy(update={"risk_tier": risk_tier(findings)})
    return {"flags": flags, "request": request, "unavailable": unavailable}
