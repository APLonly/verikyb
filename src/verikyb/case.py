"""The case file: everything the pipeline learns about one KYB request.

Each node reads the case and returns the fields it adds. LangGraph checkpoints the case after
every node, so a request can stop for human review and resume later, in another process.

Every fact cites evidence IDs, and every cited ID should resolve to an `Evidence` record in the
case: `unresolved_citations` lists those that do not, so a claim with nothing behind it is caught.
"""

import hashlib
from operator import add
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, Field

from verikyb.finance.ratios import Ratios
from verikyb.graph.ownership import OwnershipAnalysis
from verikyb.mcp_server.schemas import FcaFirmDetails, GleifParents, OfficerRecord
from verikyb.models import Customer, Decision, DecisionOutcome, Document, DocumentType, DomainModel, Evidence, FinancialYear, Insight, KYBRequest, QuestionnaireAnswer, Report, RiskFlag, RiskLevel, ScreeningHit, Source
from verikyb.models.common import CitedIds
from verikyb.resolution.matcher import company_key
from verikyb.sources.registry import RegistryCompany

# The screening role of a company that one of the customer's directors also serves.
OTHER_COMPANY = "other company of director"
# How `unavailable` notes begin for a check that ran only in part; the rules look for them.
UNSCREENED_PARTY = "screening of "
NEWS_SEARCH_FAILED = "news for "


REGISTRY_SOURCES = {"GB": Source.COMPANIES_HOUSE, "IN": Source.INDIA_REGISTRY}

# Evidence IDs are `<source>:<key>`. The ones more than one node writes or cites are built here, so
# a citation can be followed back to the node that wrote the record.
RegistryRecord = Literal["profile", "officers", "owners"]
NEWS_SEARCH = f"{Source.NEWS}:search:"  # how the ID of every news search's record begins


def registry_record_id(jurisdiction: str, number: str, record: RegistryRecord) -> str:
    """A company's registry record: its profile, its officers or its owners (PSCs), e.g.
    'companies_house:99000103:profile'."""
    return f"{registry_source(jurisdiction)}:{number}:{record}"


def registry_lookup_id(request: KYBRequest) -> str:
    """The registry search for the customer: what a company that cannot be found cites."""
    return f"{registry_source(request.jurisdiction)}:{search_key(request.company_number or request.customer_name)}"


def screening_summary_id(request_id: str) -> str:
    """The screening summary, written whenever screening ran."""
    return f"{Source.SANCTIONS}:screening:{request_id}"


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


def owner_evidence_ids(case: CaseState) -> list[str]:
    """The registry records behind the ownership analysis; the profile when it recorded no holding
    (no owners registered is itself what the profile says)."""
    edges = case.ownership.edges if case.ownership else []
    ids = sorted({i for edge in edges for i in edge.evidence_ids})
    if ids or case.registry is None:
        return ids
    return [registry_record_id(case.request.jurisdiction, case.registry.number, "profile")]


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


class ReturnedReview(DomainModel):
    """A high-risk approval the second reviewer sent back to the first review, and why."""

    first_reviewer: str
    outcome: DecisionOutcome
    risk_level: RiskLevel
    returned_by: str
    reason: str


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
    returned_reviews: list[ReturnedReview] = []  # second reviews that sent the decision back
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


# What a paused request waits for: the question its interrupt asks, one model per kind.


class HumanReviewPause(DomainModel):
    kind: Literal["human_review"] = "human_review"
    request_id: str
    suggested_risk_level: RiskLevel
    flags: int = Field(ge=0, description="Open risk flags")
    error: str | None = Field(default=None, description="Why the previous answer was refused")
    returned_by: str | None = Field(default=None, description="The second reviewer who sent the decision back")
    returned_reason: str | None = None


class SecondReviewPause(DomainModel):
    kind: Literal["second_review"] = "second_review"
    request_id: str
    first_reviewer: str
    outcome: DecisionOutcome  # what the second reviewer is asked to sign off
    risk_level: RiskLevel
    error: str | None = None


class Candidate(DomainModel):
    number: str
    name: str
    status: str
    score: float


class ConfirmEntityPause(DomainModel):
    kind: Literal["confirm_entity"] = "confirm_entity"
    request_id: str
    reason: str
    candidates: list[Candidate]


Pause = Annotated[HumanReviewPause | SecondReviewPause | ConfirmEntityPause, Field(discriminator="kind")]


def interrupt_payload(pause: HumanReviewPause | SecondReviewPause | ConfirmEntityPause) -> dict[str, Any]:
    """The pause as the interrupt carries it: plain data, so a checkpoint holds no objects."""
    return pause.model_dump(mode="json", exclude_none=True)


class RunFailure(DomainModel):
    """A run that stopped on an error: the step that failed, and the error. Retrying runs that
    step again."""

    step: str
    error: str


class CaseView(DomainModel):
    """A case as the outside world sees it: its state, what it is waiting for, if anything, and
    the error it stopped on, if it did."""

    case: CaseState
    waiting_for: Pause | None  # the open interrupt, if the graph is paused
    failed: RunFailure | None = None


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
