"""EntityResolver: finds the customer in its registry and links its FCA and GLEIF records.

Candidates are ranked by registration number (exact) or company-name similarity. The best one is
taken only when it is clearly ahead; a borderline one goes to the LLM adjudicator, which must be
confident; anything else goes to the analyst through an interrupt. A number that belongs to a
company with another name is also confirmed by the analyst, never taken on trust. The FCA record
is linked only if its Companies House number agrees (or it gives none), the strongest status of
several speaking for the company, and the LEI through the registration number.

A company that cannot be found leaves no registry record and cites the search that found nothing;
the risk rules treat that as high risk, never as a clean result.

When the analyst answers, LangGraph runs this node again from the start and `interrupt` returns
their answer: the company number chosen, or `NONE_OF_THESE`, which leaves the company not found.
"""

from datetime import UTC, datetime
from typing import Any

from langgraph.types import interrupt
from pydantic import TypeAdapter

from verikyb.agents.deps import Deps, evidence, evidence_for
from verikyb.agents.tools import ToolUnavailableError
from verikyb.case import Candidate, CaseState, ConfirmEntityPause, interrupt_payload, registry_lookup_id, registry_record_id, registry_source, search_key
from verikyb.mcp_server.schemas import FcaFirmDetails, GleifParents, OfficerRecord, Tool
from verikyb.models import Customer, Evidence, KYBRequest, Source
from verikyb.resolution.adjudicator import MatchDecision, confirmed_by_adjudicator, match_decision
from verikyb.resolution.matcher import company_similarity
from verikyb.sources.fca import FcaSearchHit, standing
from verikyb.sources.registry import RegistryCompany
from verikyb.wording import plain_note

COMPANIES = TypeAdapter(list[RegistryCompany])
OFFICERS = TypeAdapter(list[OfficerRecord])
FCA_HITS = TypeAdapter(list[FcaSearchHit])
FCA_FIRM: TypeAdapter[FcaFirmDetails | None] = TypeAdapter(FcaFirmDetails | None)
PARENTS = TypeAdapter(GleifParents)
CANDIDATES_SHOWN = 5
FCA_CANDIDATES = 3  # FCA records read per company: enough for one listed under several FRNs, within the tool budget
NONE_OF_THESE = "none"  # the analyst's answer when no candidate is the customer


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    request = case.request
    query = request.company_number or request.customer_name
    try:
        candidates = await _lookup(query, request.jurisdiction, deps)
        company = await _choose(request, candidates, deps)
        if company and not request.company_number:
            # A search result is a summary (upper-case name, no accounts or activity codes):
            # fetch the full record by number.
            full = await _lookup(company.number, request.jurisdiction, deps)
            company = full[0] if full else company
    except ToolUnavailableError as error:
        return _not_found(request, f"Registry lookup for '{query}' failed: {error}")
    if company is None:
        return _not_found(request, f"No company in the registry matches '{query}'")

    rid = request.request_id
    profile = evidence_for(rid, registry_record_id(request.jurisdiction, company.number, "profile"), _describe(company))
    found, unavailable = [profile], []
    officers: list[OfficerRecord] = []
    try:
        officers = await deps.tools.call(Tool.GET_OFFICERS, {"company_number": company.number, "jurisdiction": request.jurisdiction}, OFFICERS)
        names = "; ".join(f"{r.officer.name} ({r.officer.role})" for r in officers)
        found.append(evidence_for(rid, registry_record_id(request.jurisdiction, company.number, "officers"), names or "No current officers"))
        found += [_other_appointments(rid, request.jurisdiction, record) for record in officers if record.other_appointments and record.officer.officer_id]
    except ToolUnavailableError as error:
        unavailable.append(f"officers: {error}")

    fca = None
    if request.jurisdiction == "GB":
        fca, fca_evidence, fca_unavailable = await _fca(company, rid, deps)
        found, unavailable = found + fca_evidence, unavailable + fca_unavailable
    parents = None
    try:
        parents = await deps.tools.call(Tool.GLEIF_PARENTS, {"company_number": company.number}, PARENTS)
        found.append(evidence(rid, Source.GLEIF, company.number, _describe_parents(company, parents)))
    except ToolUnavailableError as error:
        unavailable.append(f"GLEIF: {error}")

    return {
        "registry": company,
        "officers": officers,
        "fca": fca,
        "gleif": parents,
        "prior_fca_permissions": deps.prior_permissions.get(company.number),
        "customer": _customer(request, company, fca, parents, profile, deps),
        "evidence": found,
        "unavailable": unavailable,
    }


async def _lookup(query: str, jurisdiction: str, deps: Deps) -> list[RegistryCompany]:
    return await deps.tools.call(Tool.LOOKUP_COMPANY, {"query": query, "jurisdiction": jurisdiction}, COMPANIES)


def _not_found(request: KYBRequest, detail: str) -> dict[str, Any]:
    """No registry record: the search that found nothing is the evidence, and the rules cite it."""
    return {"evidence": [evidence_for(request.request_id, registry_lookup_id(request), plain_note(detail))], "unavailable": [f"registry: {detail}"]}


def _other_appointments(rid: str, jurisdiction: str, record: OfficerRecord) -> Evidence:
    """The other companies an officer serves: how a director shared with a listed company shows."""
    companies = "; ".join(f"{a.company_name} ({a.company_number})" for a in record.other_appointments)
    return evidence(rid, registry_source(jurisdiction), f"officer:{record.officer.officer_id}:appointments", f"{record.officer.name} also serves: {companies}")


async def _choose(request: KYBRequest, candidates: list[RegistryCompany], deps: Deps) -> RegistryCompany | None:
    if not candidates:
        return None
    limits = deps.thresholds.entity_matching
    ranked = sorted(candidates, key=lambda candidate: _score(request, candidate), reverse=True)
    best = ranked[0]
    if request.company_number and best.number == request.company_number:
        if company_similarity(request.customer_name, best.name) >= limits.review:
            return best
        return _ask_analyst(request, ranked, f"Company number {best.number} is registered to {best.name}, not '{request.customer_name}'")
    score = _score(request, best)
    runner_up = _score(request, ranked[1]) if len(ranked) > 1 else 0.0
    match match_decision(score, runner_up, limits):
        case MatchDecision.ACCEPT:
            return best
        case MatchDecision.ADJUDICATE if await confirmed_by_adjudicator(deps.llm, request.model_dump_json(), best.model_dump_json(), limits):
            return best
        case MatchDecision.ADJUDICATE:
            reason = f"The adjudicator could not confirm that {best.name} is '{request.customer_name}'"
        case _ if runner_up and score - runner_up < limits.margin:
            reason = f"More than one company matches '{request.customer_name}' closely"
        case _:
            reason = f"No company matches '{request.customer_name}' closely enough"
    return _ask_analyst(request, ranked, reason)


def _ask_analyst(request: KYBRequest, ranked: list[RegistryCompany], reason: str) -> RegistryCompany | None:
    """Pauses the run for the analyst to pick a company; returns their choice, or None when they
    answer `NONE_OF_THESE` (or a number that was not offered)."""
    offered = ranked[:CANDIDATES_SHOWN]
    candidates = [Candidate(number=c.number, name=c.name, status=c.status, score=round(_score(request, c), 3)) for c in offered]
    chosen = interrupt(interrupt_payload(ConfirmEntityPause(request_id=request.request_id, reason=reason, candidates=candidates)))
    return next((company for company in offered if company.number == chosen), None)


def _score(request: KYBRequest, candidate: RegistryCompany) -> float:
    if request.company_number and candidate.number == request.company_number:
        return 1.0
    return company_similarity(request.customer_name, candidate.name)


def fca_candidates(hits: list[FcaSearchHit], name: str, limit: float) -> list[FcaSearchHit]:
    """The register's firms that may be this company: names at least `limit` alike, the closest
    first and, among names alike, the strongest status first; at most FCA_CANDIDATES. `make record`
    records exactly these, so the demo replays what a live run would look up."""
    close = [hit for hit in hits if company_similarity(hit.name, name) >= limit]
    return sorted(close, key=lambda hit: (-company_similarity(hit.name, name), standing(hit.status)))[:FCA_CANDIDATES]


async def _fca(company: RegistryCompany, rid: str, deps: Deps) -> tuple[FcaFirmDetails | None, list[Evidence], list[str]]:
    """The firm the register holds for this company. One company can be listed under several FRNs
    with the same name, so each candidate's record is read: those that give this company's number
    are kept (those that give no number only when none does, and those that give another never),
    the strongest status speaks for the company, and the others are named in its evidence."""
    try:
        hits = await deps.tools.call(Tool.SEARCH_FCA_FIRM, {"name": company.name}, FCA_HITS)
        found = [details for hit in fca_candidates(hits, company.name, deps.thresholds.entity_matching.auto_accept) if (details := await deps.tools.call(Tool.GET_FCA_FIRM, {"frn": hit.frn}, FCA_FIRM))]
    except ToolUnavailableError as error:
        return None, [], [f"FCA register: {error}"]
    same = [details for details in found if details.firm.companies_house_number == company.number]
    pool = same or [details for details in found if not details.firm.companies_house_number]
    if not pool:
        # A fact, not a failure: the register was searched and holds no firm for this company.
        return None, [evidence(rid, Source.FCA, search_key(company.name), f"No firm on the FCA register matches {company.name} ({company.number})")], []
    details = min(pool, key=lambda candidate: standing(candidate.firm.status))  # the first of equals: the closest name
    firm = details.firm
    linked = f"Companies House number {firm.companies_house_number}" if same else "linked by name only: the register gives no Companies House number"
    others = ", ".join(f"FRN {other.firm.frn} ({other.firm.status})" for other in pool if other is not details)
    also = f"; also on the register as {others}" if others else ""
    return (
        details,
        [
            evidence(rid, Source.FCA, f"{firm.frn}:firm", f"{firm.name}, FRN {firm.frn}: {firm.status} since {firm.status_effective_date}; {linked}{also}"),
            evidence(rid, Source.FCA, f"{firm.frn}:permissions", "; ".join(details.permissions) or "No permissions listed"),
        ],
        [],
    )


def _customer(request: KYBRequest, company: RegistryCompany, fca: FcaFirmDetails | None, parents: GleifParents | None, profile: Evidence, deps: Deps) -> Customer:
    lei = parents.record.lei if parents and parents.record else None
    sources = {name: [profile.evidence_id] for name in ("legal_name", "company_number", "registered_address", "incorporation_date", "legal_form", "sic_codes")}
    if lei:
        sources["lei"] = [f"{Source.GLEIF}:{company.number}"]
    if fca:
        firm_id = f"{Source.FCA}:{fca.firm.frn}:firm"
        sources |= {"frn": [firm_id], "fca_status": [firm_id], "fca_permissions": [f"{Source.FCA}:{fca.firm.frn}:permissions"]}
    return Customer(
        request_id=request.request_id,
        legal_name=company.name,
        jurisdiction=request.jurisdiction,
        is_synthetic=company.number in deps.synthetic_companies,
        company_number=company.number,
        lei=lei,
        frn=fca.firm.frn if fca else None,
        fca_status=fca.firm.status if fca else None,
        fca_permissions=fca.permissions if fca else [],
        registered_address=company.address,
        incorporation_date=company.incorporated_on,
        legal_form=company.legal_form,
        sic_codes=company.activity_codes,
        field_sources=sources,
        last_refreshed=datetime.now(UTC),
    )


def _describe(company: RegistryCompany) -> str:
    address = ", ".join([*company.address.lines, company.address.postal_code or ""]) if company.address else "no address"
    codes = ", ".join(company.activity_codes) or "none"
    due = f", next due {company.accounts_next_due}" if company.accounts_next_due else ""
    return f"{company.name} ({company.number}), {company.status}, incorporated {company.incorporated_on}; registered office {address}; activity codes {codes}; accounts overdue: {company.accounts_overdue}{due}; confirmation statement overdue: {company.confirmation_statement_overdue}"


def _describe_parents(company: RegistryCompany, parents: GleifParents) -> str:
    if parents.record is None:
        return f"No LEI is registered with GLEIF for company number {company.number}"
    direct, ultimate = parents.direct_parent, parents.ultimate_parent
    return f"LEI {parents.record.lei}; direct parent: {direct.legal_name if direct else 'none reported'}; ultimate parent: {ultimate.legal_name if ultimate else 'none reported'}"
