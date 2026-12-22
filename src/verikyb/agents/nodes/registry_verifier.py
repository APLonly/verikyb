"""RegistryVerifier: compares what the documents say with what the registry says.

Names are compared with the transliteration-aware matcher (a document may spell a shareholder's
name differently from the registry), numbers exactly, and addresses with postcodes taken into
account. It also checks that every document the jurisdiction requires is present and still valid.
Each check cites both the document field and the registry record it was compared with.

A document kept from the models because its text read as an instruction is a suspected-injection
issue, whether or not the company is in the registers: the rules then raise the tier.
"""

import re
from datetime import date
from typing import Any

from pydantic import TypeAdapter

from verikyb.agents.deps import Deps, evidence_for
from verikyb.agents.tools import ToolUnavailableError
from verikyb.case import CaseState, DocumentIssue, FieldCheck, IssueKind, registry_record_id
from verikyb.mcp_server.schemas import Tool
from verikyb.models import Document, DocumentType, ExtractedField, Source
from verikyb.resolution.matcher import address_similarity, company_similarity, name_similarity
from verikyb.sources.registry import RegistryOwner

OWNERS = TypeAdapter(list[RegistryOwner])
NAME_FIELDS = {"company_name", "legal_name", "name"}
ADDRESS_FIELDS = {"registered_office", "address"}
SHAREHOLDER_NAME = re.compile(r"shareholder_\d+_name")  # shareholder_1_name, shareholder_2_name...
DOCUMENT_LABELS = {
    DocumentType.CERTIFICATE_OF_INCORPORATION: "certificate of incorporation",
    DocumentType.GST_CERTIFICATE: "GST certificate",
    DocumentType.PAN_CARD: "PAN card",
    DocumentType.SHAREHOLDING_EXTRACT: "shareholding extract",
    DocumentType.ANNUAL_REPORT: "annual report",
    DocumentType.OTHER: "document",
}


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    request, registry = case.request, case.registry
    suspects = _suspected(case.documents, deps.thresholds.guardrails.document_injection_score)
    if registry is None:
        # Nothing to compare with; the missing company is flagged on its own. Say so rather
        # than let unchecked documents look like documents without issues.
        unchecked = {"unavailable": ["document checks: no registry record to compare the documents with"]} if case.documents else {}
        return unchecked | ({"document_issues": suspects} if suspects else {})
    rid = request.request_id
    profile_id = registry_record_id(request.jurisdiction, registry.number, "profile")
    owners_id = registry_record_id(request.jurisdiction, registry.number, "owners")
    owners: list[RegistryOwner] = []
    found, unavailable = [], []
    if any(SHAREHOLDER_NAME.fullmatch(f.name) for d in case.documents for f in d.fields):
        try:
            owners = await deps.tools.call(Tool.GET_PSC, {"company_number": registry.number, "jurisdiction": request.jurisdiction}, OWNERS)
            found.append(evidence_for(rid, owners_id, "; ".join(f"{o.name} {o.min_pct:g}%" for o in owners if o.min_pct is not None) or "No owners listed"))
        except ToolUnavailableError as error:
            unavailable.append(f"registry owners: {error}")
    address = ", ".join([*registry.address.lines, registry.address.postal_code or ""]) if registry.address else ""
    limits = deps.thresholds.documents

    checks: list[FieldCheck] = []
    for document in case.documents:
        for field in document.fields:
            field_id = f"{Source.DOCUMENT}:{document.document_id}:{field.name}"
            ids = [field_id, profile_id]
            if field.name in NAME_FIELDS:
                score = company_similarity(field.value, registry.name)
                checks.append(_check(document, field, registry.name, score, score >= limits.name_score, ids))
            elif field.name == "cin":
                same = field.value.replace(" ", "").upper() == registry.number
                checks.append(_check(document, field, registry.number, float(same), same, ids))
            elif field.name in ADDRESS_FIELDS and address:
                score = address_similarity(field.value, address)
                checks.append(_check(document, field, address, score, score >= limits.address_score, ids))
            elif SHAREHOLDER_NAME.fullmatch(field.name) and owners:
                best = max(owners, key=lambda owner: name_similarity(field.value, owner.name).overall)
                score = name_similarity(field.value, best.name).overall
                checks.append(_check(document, field, best.name, score, score >= limits.name_score, [field_id, owners_id]))

    issues = suspects + [_issue(check) for check in checks if not check.matches]
    issues += _expired(case.documents, deps.today)
    present = {document.doc_type for document in case.documents}
    issues += [DocumentIssue(document=missing, issue="missing", detail=f"No readable {DOCUMENT_LABELS[missing]} among the documents provided", evidence_ids=[profile_id]) for missing in limits.required.get(request.jurisdiction, []) if missing not in present]
    return {"field_checks": checks, "document_issues": issues, "evidence": found, "unavailable": unavailable}


def _suspected(documents: list[Document], threshold: float) -> list[DocumentIssue]:
    """Each document the screening kept from the models, citing the text that scored."""
    return [
        DocumentIssue(document=d.doc_type, issue="suspected_injection", detail=f"{d.filename}: text addressed to an automated reader (scored {d.injection_score:.3f}); kept from the models, so nothing in it was read", evidence_ids=[f"{Source.DOCUMENT}:{d.document_id}:screening"])
        for d in documents
        if d.injection_score is not None and d.injection_score >= threshold
    ]


def _check(document: Document, field: ExtractedField, registry_value: str, score: float, matches: bool, evidence_ids: list[str]) -> FieldCheck:
    return FieldCheck(document=document.doc_type, field=field.name, document_value=field.value, registry_value=registry_value, score=round(score, 3), matches=matches, evidence_ids=evidence_ids)


def _issue(check: FieldCheck) -> DocumentIssue:
    kind: IssueKind = "address_mismatch" if check.field in ADDRESS_FIELDS else "number_mismatch" if check.field == "cin" else "name_mismatch"
    detail = f"{_named(check.document)}, {check.field.replace('_', ' ')}: the document says '{check.document_value}', the registry '{check.registry_value}'"
    return DocumentIssue(document=check.document, issue=kind, detail=detail, evidence_ids=check.evidence_ids)


def _named(kind: DocumentType) -> str:
    """The document at the start of a sentence: "Certificate of incorporation", "GST certificate"."""
    label = DOCUMENT_LABELS[kind]
    return label[0].upper() + label[1:]


def _expired(documents: list[Document], today: date) -> list[DocumentIssue]:
    """Documents whose `valid_until` date has passed. An unreadable date is left to the analyst,
    not guessed."""
    issues = []
    for document in documents:
        for field in document.fields:
            if field.name != "valid_until":
                continue
            try:
                expired = date.fromisoformat(field.value) < today
            except ValueError:
                continue
            if expired:
                detail = f"{_named(document.doc_type)} {document.filename} was valid until {field.value}"
                issues.append(DocumentIssue(document=document.doc_type, issue="expired", detail=detail, evidence_ids=[f"{Source.DOCUMENT}:{document.document_id}:{field.name}"]))
    return issues
