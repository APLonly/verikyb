"""What the pipeline's nodes may use, handed to them when the graph is built.

Nodes never import clients, settings or globals: everything comes through `Deps`, so a test can
swap any part of it (a scripted model, a fake news search, a fixed date).
"""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from verikyb.agents.tools import Toolbox
from verikyb.audit.log import AuditLog
from verikyb.config import HighRiskCountries, Questionnaire, Thresholds
from verikyb.guardrails.injection import InjectionDetector, PatternDetector
from verikyb.llm.gateway import LLM
from verikyb.models import Evidence, Source
from verikyb.sources.news import NewsSearch

EXCERPT_LIMIT = 500  # characters of the source kept with each evidence record


@dataclass(frozen=True)
class Deps:
    tools: Toolbox  # the only way to the registries, lists and policies: the MCP tools
    llm: LLM
    news: NewsSearch
    audit: AuditLog
    thresholds: Thresholds
    questionnaire: Questionnaire
    high_risk: HighRiskCountries
    us_parents: dict[str, str]  # UK company number -> CIK of its US-listed parent
    prior_permissions: dict[str, list[str]]  # company number -> FCA permissions at the last review
    synthetic_companies: frozenset[str]  # registration numbers of the fictional companies
    screen_real_firms: bool
    today: date
    injection: InjectionDetector = field(default_factory=PatternDetector)  # screens document text before any model reads it


def evidence(request_id: str, source: Source, key: str, excerpt: str) -> Evidence:
    """An evidence record with a stable ID, `<source>:<key>`, so re-running a node cites the same
    records and the case keeps one copy of each."""
    return Evidence(
        evidence_id=f"{source}:{key}",
        request_id=request_id,
        source=source,
        locator=f"{source}/{key.replace(':', '/')}",
        excerpt=excerpt[:EXCERPT_LIMIT],
        retrieved_at=datetime.now(UTC),
    )


def evidence_for(request_id: str, evidence_id: str, excerpt: str) -> Evidence:
    """The record behind an evidence ID another step already cites, e.g. the filing a figure names."""
    source, key = evidence_id.split(":", 1)
    return evidence(request_id, Source(source), key, excerpt)
