"""The case file: everything the pipeline learns about one KYB request.

Each node reads the case and returns the fields it adds. LangGraph checkpoints the case after
every node, so a request can stop for human review and resume later, in another process.

Every fact cites evidence IDs, and every cited ID should resolve to an `Evidence` record in the
case: `unresolved_citations` lists those that do not, so a claim with nothing behind it is caught.
"""

import hashlib
from operator import add
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime

from verikyb.finance.ratios import Ratios
from verikyb.graph.ownership import OwnershipAnalysis
from verikyb.mcp_server.schemas import FcaFirmDetails, GleifParents, OfficerRecord
from verikyb.models import Customer, Decision, Document, DocumentType, DomainModel, Evidence, FinancialYear, Insight, KYBRequest, QuestionnaireAnswer, Report, RiskFlag, ScreeningHit, Source
from verikyb.models.common import CitedIds
from verikyb.resolution.matcher import company_key
from verikyb.sources.registry import RegistryCompany

# The screening role of a company that one of the customer's directors also serves.
OTHER_COMPANY = "other company of director"
# How `unavailable` notes begin for a check that ran only in part; the rules look for them.
UNSCREENED_PARTY = "screening of "
NEWS_SEARCH_FAILED = "news for "


def screening_summary_id(request_id: str) -> str:
    """The evidence ID of the screening summary, written whenever screening ran."""
    return f"{Source.SANCTIONS}:screening:{request_id}"


REGISTRY_SOURCES = {"GB": Source.COMPANIES_HOUSE, "IN": Source.INDIA_REGISTRY}


def search_key(name: str) -> str:
    """The evidence key of a search by name, e.g. 'search:calder-and-finch-payments'. A name with
    no Latin letters keeps a key of its own (a short hash), never an empty one shared by all."""
    key = company_key(name).replace(" ", "-")
    return f"search:{key or hashlib.sha256(name.strip().encode()).hexdigest()[:12]}"


def registry_source(jurisdiction: str) -> Source:
    """The source the registry of a jurisdiction is cited as."""
    if jurisdiction not in REGISTRY_SOURCES:
        raise ValueError(f"no registry for jurisdiction {jurisdiction}")
    return REGISTRY_SOURCES[jurisdiction]


def merge_evidence(current: list[Evidence], new: list[Evidence]) -> list[Evidence]:
    """Evidence accumulates across nodes; the first record of an ID is kept."""
    merged, known = list(current), {evidence.evidence_id for evidence in current}
    for evidence in new:
        if evidence.evidence_id not in known:
            merged.append(evidence)
            known.add(evidence.evidence_id)
    return merged


class FieldCheck(DomainModel):
    """One document field compared with the registry."""

    document: DocumentType
    field: str
    document_value: str
    registry_value: str
    score: float
    matches: bool
    evidence_ids: CitedIds


IssueKind = Literal["missing", "expired", "name_mismatch", "number_mismatch", "address_mismatch", "suspected_injection"]


class DocumentIssue(DomainModel):
    document: DocumentType
    issue: IssueKind
    detail: str
    evidence_ids: CitedIds


class MediaFinding(DomainModel):
    subject: str
    title: str
    url: str
    outlet: str
    seen_at: AwareDatetime
    adverse: bool | None  # None: not assessed, so it counts as an unverified report
    category: str | None = None
    summary: str | None = None
    evidence_ids: CitedIds


class CaseState(DomainModel):
    request: KYBRequest
    document_paths: list[str] = []
    registry: RegistryCompany | None = None
    customer: Customer | None = None
    officers: list[OfficerRecord] = []
    fca: FcaFirmDetails | None = None
    prior_fca_permissions: list[str] | None = None  # at the last review, if there was one
    gleif: GleifParents | None = None
    documents: list[Document] = []
    field_checks: list[FieldCheck] = []
    document_issues: list[DocumentIssue] = []
    ownership: OwnershipAnalysis | None = None
    screening_hits: list[ScreeningHit] = []
    media: list[MediaFinding] = []
    financials: list[FinancialYear] = []
    parent_financials: list[FinancialYear] = []  # a US-listed parent's, from EDGAR
    ratios: list[Ratios] = []
    answers: list[QuestionnaireAnswer] = []
    flags: list[RiskFlag] = []
    report: Report | None = None
    insights: list[Insight] = []
    critic_notes: list[str] = []
    decision: Decision | None = None
    # Reducers: what a node returns for these is added to the case, not put in its place.
    evidence: Annotated[list[Evidence], merge_evidence] = []
    unavailable: Annotated[list[str], add] = []  # sources or model steps that could not answer
    withheld: Annotated[list[str], add] = []  # checks deliberately not shown, and why

    def cited_ids(self) -> set[str]:
        """Every evidence ID a fact in the case cites, wherever it is."""
        return _cited(self.model_dump(exclude={"evidence"}))

    def unresolved_citations(self) -> list[str]:
        """Cited evidence IDs with no `Evidence` record in the case: facts with nothing behind them."""
        return sorted(self.cited_ids() - {evidence.evidence_id for evidence in self.evidence})


class CaseView(DomainModel):
    """A case as the outside world sees it: its state, and what it is waiting for, if anything."""

    case: CaseState
    waiting_for: dict[str, Any] | None  # the open interrupt, if the graph is paused


def _cited(value: Any) -> set[str]:
    """The IDs under every `evidence_ids`, `evidence_id` and `field_sources` key, at any depth."""
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "evidence_ids" and isinstance(item, list):
                found.update(item)
            elif key == "evidence_id" and isinstance(item, str):
                found.add(item)
            elif key == "field_sources" and isinstance(item, dict):
                found.update(evidence_id for ids in item.values() for evidence_id in ids)
            else:
                found |= _cited(item)
    elif isinstance(value, list):
        for item in value:
            found |= _cited(item)
    return found
