"""QuestionnaireFiller: answers every question with a value, source, citation and confidence.

Facts come from code that reads the case file, so a registry value is copied, never paraphrased.
The model writes the one narrative answer (nature of business) and must cite what it used; only
evidence the case holds counts. A question that no source answers is left as "needs customer
input", never guessed.
"""

from collections.abc import Callable
from typing import Any

from pydantic import Field

from verikyb.agents.deps import Deps
from verikyb.agents.tools import as_json
from verikyb.case import CaseState, registry_source, screening_summary_id, search_key
from verikyb.guardrails.injection import as_data
from verikyb.llm.gateway import LLMUnavailableError, ModelTask
from verikyb.llm.prompts import prompt_messages
from verikyb.llm.structured import complete_structured
from verikyb.models import Adjudication, AnswerStatus, DomainModel, HitKind, QuestionnaireAnswer, Source
from verikyb.resolution.matcher import display_name

Found = tuple[str, Source, list[str], float]  # value, source, evidence IDs, confidence
Resolver = Callable[[CaseState], Found | None]


class NatureOfBusiness(DomainModel):
    nature_of_business: str = Field(min_length=1)
    evidence_ids: list[str]


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    if case.registry is None:
        return {}  # nothing to answer from; the missing company is flagged on its own
    narrative, unavailable = await _nature_of_business(case, deps)
    answers = []
    for question in deps.questionnaire.questions:
        resolve = RESOLVERS.get(question.id)
        found = narrative if question.id == "nature_of_business" else resolve(case) if resolve else None
        if question.customer_input or found is None:
            answers.append(QuestionnaireAnswer(question_id=question.id, status=AnswerStatus.NEEDS_CUSTOMER_INPUT))
            continue
        value, source, evidence_ids, confidence = found
        answers.append(QuestionnaireAnswer(question_id=question.id, status=AnswerStatus.AUTO_FILLED, value=value, source=source, evidence_ids=evidence_ids, confidence=confidence))
    return {"answers": answers, "unavailable": unavailable}


async def _nature_of_business(case: CaseState, deps: Deps) -> tuple[Found | None, list[str]]:
    """The model's description, citing only evidence the case holds; without a model, the
    activity codes as recorded, at a lower confidence."""
    assert case.registry is not None
    source, profile = _profile(case)
    facts: dict[str, Any] = {"name": case.registry.name, "activity_codes": case.registry.activity_codes, "evidence_id": profile}
    if case.fca:
        facts |= {"fca_permissions": case.fca.permissions, "fca_evidence_id": f"{Source.FCA}:{case.fca.firm.frn}:permissions"}
    try:
        messages = prompt_messages("questionnaire", as_data("company facts", as_json(facts)))
        result = await complete_structured(deps.llm, ModelTask.EXTRACTION, messages, NatureOfBusiness)
    except LLMUnavailableError as error:
        codes = ", ".join(case.registry.activity_codes) or "none recorded"
        return (f"Activity codes: {codes}", source, [profile], 0.5), [f"nature of business: {error}"]
    known = {e.evidence_id for e in case.evidence}
    cited = [i for i in result.evidence_ids if i in known] or [profile]
    return (result.nature_of_business, source, cited, 0.7), []


def _profile(case: CaseState) -> tuple[Source, str]:
    assert case.registry is not None
    source = registry_source(case.request.jurisdiction)
    return source, f"{source}:{case.registry.number}:profile"


def _registry_value(read: Callable[[CaseState], object]) -> Resolver:
    def resolve(case: CaseState) -> Found | None:
        value = read(case)
        if value in (None, "", []):
            return None
        source, profile = _profile(case)
        text = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
        return text, source, [profile], 1.0

    return resolve


def _lei(case: CaseState) -> Found | None:
    if case.gleif is None or case.registry is None:
        return None  # GLEIF did not answer: unknown, not "no LEI"
    ids = [f"{Source.GLEIF}:{case.registry.number}"]
    if case.gleif.record:
        return case.gleif.record.lei, Source.GLEIF, ids, 1.0
    return "No LEI registered", Source.GLEIF, ids, 0.9


def _address(case: CaseState) -> Found | None:
    address = case.registry.address if case.registry else None
    if address is None:
        return None
    source, profile = _profile(case)
    return ", ".join(part for part in [*address.lines, address.locality or "", address.postal_code or ""] if part), source, [profile], 1.0


def _countries(case: CaseState) -> Found | None:
    if case.registry is None:
        return None
    source, profile = _profile(case)
    countries, ids = {case.registry.jurisdiction}, [profile]
    if case.gleif and (parents := [p for p in (case.gleif.direct_parent, case.gleif.ultimate_parent) if p]):
        countries |= {parent.country for parent in parents if parent.country}
        ids.append(f"{Source.GLEIF}:{case.registry.number}")
    # Registered countries show where the group is incorporated, not every country it trades in.
    return "; ".join(sorted(countries)), source, ids, 0.6


def _fca_status(case: CaseState) -> Found | None:
    if case.request.jurisdiction != "GB":
        source, profile = _profile(case)
        return "Not applicable: not a UK firm", source, [profile], 1.0
    if case.fca:
        firm = case.fca.firm
        return f"FRN {firm.frn}: {firm.status}", Source.FCA, [f"{Source.FCA}:{firm.frn}:firm"], 1.0
    searched = f"{Source.FCA}:{search_key(case.registry.name)}" if case.registry else ""
    if any(e.evidence_id == searched for e in case.evidence):
        return "Not on the FCA register", Source.FCA, [searched], 0.9
    return None  # the register could not be searched: unknown


def _fca_permissions(case: CaseState) -> Found | None:
    if case.fca is None:
        return None
    return "; ".join(case.fca.permissions) or "None listed", Source.FCA, [f"{Source.FCA}:{case.fca.firm.frn}:permissions"], 1.0


def _directors(case: CaseState) -> Found | None:
    if not case.officers or case.registry is None:
        return None
    source = registry_source(case.request.jurisdiction)
    names = [display_name(r.officer.name) for r in case.officers if "director" in r.officer.role.lower()]
    return "; ".join(names) or "None", source, [f"{source}:{case.registry.number}:officers"], 1.0


def _owner_ids(case: CaseState) -> list[str]:
    edges = case.ownership.edges if case.ownership else []
    return sorted({edge.evidence_ids[0] for edge in edges}) or [_profile(case)[1]]


def _ubos(case: CaseState) -> Found | None:
    if case.ownership is None or case.registry is None:
        return None
    holdings = [h for h in case.ownership.holdings if h.status in {"ubo", "possible_ubo"}]
    text = "; ".join(f"{h.name} ({h.min_pct:g}%)" if h.exact else f"{h.name} ({h.min_pct:g}-{h.max_pct:g}%{', needs review' if h.status == 'possible_ubo' else ''})" for h in holdings)
    return text or "None identified", registry_source(case.request.jurisdiction), _owner_ids(case), 0.9


def _pscs(case: CaseState) -> Found | None:
    if case.ownership is None or case.registry is None:
        return None
    names = {party.party_id: party.name for party in case.ownership.parties}
    direct = [e for e in case.ownership.edges if e.owned_id == case.ownership.customer_id]
    text = "; ".join(f"{names[e.owner_id]} ({e.min_pct:g}-{e.max_pct:g}%)" if e.min_pct is not None and e.max_pct is not None else f"{names[e.owner_id]} (control)" for e in direct)
    ids = sorted({e.evidence_ids[0] for e in direct}) or [_profile(case)[1]]  # none registered: the profile says so
    return text or "None registered", registry_source(case.request.jurisdiction), ids, 1.0


def _parent_group(case: CaseState) -> Found | None:
    if case.gleif is None or case.registry is None:
        return None
    direct, ultimate = case.gleif.direct_parent, case.gleif.ultimate_parent
    ids = [f"{Source.GLEIF}:{case.registry.number}"]
    if not direct and not ultimate:
        return "No parent reported to GLEIF", Source.GLEIF, ids, 0.8
    return f"Direct parent: {direct.legal_name if direct else 'none reported'}; ultimate parent: {ultimate.legal_name if ultimate else 'none reported'}", Source.GLEIF, ids, 1.0


def _screening(kind: HitKind) -> Resolver:
    def resolve(case: CaseState) -> Found | None:
        summary = screening_summary_id(case.request.request_id)
        if not any(e.evidence_id == summary for e in case.evidence):
            return None  # screening did not run, or is withheld for a real firm
        hits = [h for h in case.screening_hits if h.kind is kind]
        confirmed = [h for h in hits if h.adjudication is Adjudication.TRUE_MATCH]
        open_hits = [h for h in hits if h.adjudication is Adjudication.NEEDS_REVIEW]
        ids = list(dict.fromkeys([summary, *(i for h in confirmed + open_hits for i in h.evidence_ids)]))
        if confirmed:
            return "Yes: " + "; ".join(f"{h.screened_name} ({h.party_role}) matches {h.matched_name}" for h in confirmed), Source.SANCTIONS, ids, 0.9
        if open_hits:
            return f"Possible matches under review: {len(open_hits)}", Source.SANCTIONS, ids, 0.6
        return "No", Source.SANCTIONS, ids, 0.9

    return resolve


def _adverse_media(case: CaseState) -> Found | None:
    searches = [e.evidence_id for e in case.evidence if e.evidence_id.startswith(f"{Source.NEWS}:search:")]
    if not searches:
        return None  # no news search answered, or withheld for a real firm
    adverse = [f for f in case.media if f.adverse]
    unassessed = [f for f in case.media if f.adverse is None]
    ids = [*searches, *(i for f in adverse + unassessed for i in f.evidence_ids)]
    if adverse:
        return f"Yes: {len(adverse)} adverse articles", Source.NEWS, ids, 0.8
    if unassessed:
        return f"{len(unassessed)} articles found, not yet assessed", Source.NEWS, ids, 0.5
    return "No adverse media found", Source.NEWS, ids, 0.7


def _uk_only(read: Callable[[CaseState], object]) -> Resolver:
    """Questions the mock India registry cannot answer are left open, not guessed."""
    resolve = _registry_value(read)
    return lambda case: resolve(case) if case.request.jurisdiction == "GB" else None


def _overdue(case: CaseState) -> str | None:
    registry = case.registry
    if registry is None:
        return None
    overdue = [what for what, late in ((f"accounts due {registry.accounts_next_due}", registry.accounts_overdue), ("the confirmation statement", registry.confirmation_statement_overdue)) if late]
    return f"Yes: {' and '.join(overdue)} overdue" if overdue else "No"


RESOLVERS: dict[str, Resolver] = {
    "legal_name": _registry_value(lambda c: c.registry and c.registry.name),
    "company_number": _registry_value(lambda c: c.registry and c.registry.number),
    "lei": _lei,
    "registered_address": _address,
    "incorporation_date": _registry_value(lambda c: c.registry and c.registry.incorporated_on),
    "legal_form": _registry_value(lambda c: c.registry and c.registry.legal_form),
    "countries_of_operation": _countries,
    "fca_status": _fca_status,
    "fca_permissions": _fca_permissions,
    "directors": _directors,
    "pscs": _pscs,
    "ubos": _ubos,
    "parent_group": _parent_group,
    "sanctions_exposure": _screening(HitKind.SANCTION),
    "pep_exposure": _screening(HitKind.PEP),
    "adverse_media": _adverse_media,
    "latest_accounts_date": _registry_value(lambda c: c.registry and c.registry.last_accounts_made_up_to),
    "overdue_filings": _uk_only(_overdue),
    "insolvency_history": _uk_only(lambda c: c.registry and ("Yes" if c.registry.has_insolvency_history else "No")),
    "charges": _uk_only(lambda c: c.registry and ("Charges are registered" if c.registry.has_charges else "No charges registered")),
}
