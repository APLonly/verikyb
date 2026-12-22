"""The rules engine: deterministic rules over the case file set the suggested risk tier.

Each rule names the internal policy rule it applies (POL-x.y), which every flag it raises cites,
and a search query for regulator guidance to cite alongside. The tier follows POL-10.1: any
high-risk finding makes it high, otherwise any medium-risk finding makes it medium, otherwise it is
low. No language model takes part, so the same case always gets the same tier.

Missing information is never a clean result (POL-10.3): a customer that cannot be found is high
risk, and a core check that could not run, in whole or in part, is a medium-risk finding.
"""

from collections.abc import Callable
from dataclasses import dataclass

from verikyb.case import NEWS_SEARCH, NEWS_SEARCH_FAILED, OTHER_COMPANY, UNSCREENED_PARTY, CaseState, owner_evidence_ids, registry_lookup_id, registry_record_id, screening_summary_id
from verikyb.config import HighRiskCountries, Thresholds
from verikyb.models import Adjudication, DomainModel, HitKind, RiskCategory, RiskLevel, Source
from verikyb.models.common import CitedIds
from verikyb.wording import LISTS, share_held

INTERNAL_POLICY = "verikyb-internal-risk-policy"
AUTHORISED_STATUSES = {"authorised", "registered", "eea authorised", "ep authorised"}
# Other names and nationality words that do not begin with the FATF list's name for the country.
COUNTRY_ALIASES = {
    "KP": ("North Korea", "North Korean", "Korea, Democratic"),
    "MM": ("Burma", "Burmese"),
    "LA": ("Laos", "Laotian"),
    "LB": ("Lebanese",),
    "BA": ("Bosnian",),
    "SS": ("South Sudanese",),
    "VG": ("BVI",),
}


class Finding(DomainModel):
    """What a rule's check found; `evaluate` adds the rule it came from."""

    severity: RiskLevel
    title: str
    evidence_ids: CitedIds


class RuleFinding(DomainModel):
    """A finding with its rule: what the risk officer turns into a flag."""

    rule_id: str
    policy_rule: str
    category: RiskCategory
    query: str
    severity: RiskLevel
    title: str
    evidence_ids: CitedIds


@dataclass(frozen=True)
class RuleContext:
    thresholds: Thresholds
    high_risk: HighRiskCountries
    screen_real_firms: bool = False  # real firms are not screened in the public demo: not a gap


@dataclass(frozen=True)
class Rule:
    rule_id: str
    policy_rule: str  # the internal policy rule it applies, e.g. POL-3.2
    category: RiskCategory
    query: str  # what the policy search looks for, to cite regulator guidance as well
    check: Callable[[CaseState, RuleContext], list[Finding]]


def evaluate(case: CaseState, context: RuleContext) -> list[RuleFinding]:
    """Every rule's findings on the case, in the order of `RULES`."""
    return [RuleFinding(rule_id=rule.rule_id, policy_rule=rule.policy_rule, category=rule.category, query=rule.query, **finding.model_dump()) for rule in RULES for finding in rule.check(case, context)]


def risk_tier(findings: list[RuleFinding]) -> RiskLevel:
    """POL-10.1: any high-risk finding makes the tier high; otherwise any medium one, medium."""
    severities = {finding.severity for finding in findings}
    for level in (RiskLevel.HIGH, RiskLevel.MEDIUM):
        if level in severities:
            return level
    return RiskLevel.LOW


def _profile_id(case: CaseState) -> str:
    """The registry profile; only for rules that run once the company was found."""
    assert case.registry is not None
    return registry_record_id(case.request.jurisdiction, case.registry.number, "profile")


def registry_record_missing(case: CaseState, _: RuleContext) -> list[Finding]:
    """No registry record means the customer cannot be assessed: high risk, never clean."""
    if case.registry is not None:
        return []
    return [Finding(severity=RiskLevel.HIGH, title="The registry record could not be retrieved, so the customer cannot be assessed", evidence_ids=[registry_lookup_id(case.request)])]


def incomplete_checks(case: CaseState, context: RuleContext) -> list[Finding]:
    """A core check that did not run, or ran for only some parties, is not a clean result."""
    if case.registry is None or case.customer is None:
        return []  # the missing registry record is flagged on its own
    gaps = []
    if case.ownership is None:
        gaps.append("ownership could not be traced")
    if case.customer.is_synthetic or context.screen_real_firms:  # otherwise withheld on purpose
        if not any(e.evidence_id == screening_summary_id(case.request.request_id) for e in case.evidence):
            gaps.append("sanctions and PEP screening did not run")
        gaps += [f"no {note.split(':', 1)[0]}" for note in case.unavailable if note.startswith(UNSCREENED_PARTY)]
        if not any(e.evidence_id.startswith(NEWS_SEARCH) for e in case.evidence):
            gaps.append("no news search answered")
        gaps += [f"no {note.split(':', 1)[0]}" for note in case.unavailable if note.startswith(NEWS_SEARCH_FAILED)]
    if not gaps:
        return []
    return [Finding(severity=RiskLevel.MEDIUM, title=f"Checks not completed: {'; '.join(gaps)}", evidence_ids=[_profile_id(case)])]


def possible_owners(case: CaseState, _: RuleContext) -> list[Finding]:
    holdings = case.ownership.holdings if case.ownership else []
    return [Finding(severity=RiskLevel.MEDIUM, evidence_ids=owner_evidence_ids(case), title=f"Possible beneficial owner {h.name}: {share_held(h)}{', which may be above the threshold' if h.max_pct else ''}") for h in holdings if h.status == "possible_ubo"]


def no_beneficial_owner(case: CaseState, _: RuleContext) -> list[Finding]:
    if case.ownership is None or any(h.status != "below_threshold" for h in case.ownership.holdings):
        return []
    return [Finding(severity=RiskLevel.MEDIUM, title="No beneficial owner identified", evidence_ids=owner_evidence_ids(case))]


def circular_ownership(case: CaseState, _: RuleContext) -> list[Finding]:
    cycles = case.ownership.cycles if case.ownership else []
    return [Finding(severity=RiskLevel.HIGH, evidence_ids=owner_evidence_ids(case), title=f"Circular ownership: {' -> '.join([*cycle, cycle[0]])}") for cycle in cycles]


def deep_structure(case: CaseState, context: RuleContext) -> list[Finding]:
    layers = context.thresholds.ownership.layers_needing_documentation
    if case.ownership is None or case.ownership.depth <= layers:
        return []
    return [Finding(severity=RiskLevel.MEDIUM, evidence_ids=owner_evidence_ids(case), title=f"Ownership runs {case.ownership.depth} layers deep; each layer must be documented")]


def _screening_findings(case: CaseState, kind: HitKind, adjudication: Adjudication, other_company: bool | None) -> list[Finding]:
    """Screening hits of a kind and adjudication. `other_company`: True for hits only on another
    company one of the directors serves, False for hits on anyone else, None for every hit."""
    severity = RiskLevel.HIGH if adjudication is Adjudication.TRUE_MATCH else RiskLevel.MEDIUM
    return [
        Finding(severity=severity, evidence_ids=hit.evidence_ids, title=f"{hit.screened_name} ({hit.party_role}) {'matches' if severity is RiskLevel.HIGH else 'may match'} {hit.matched_name} on {LISTS[hit.list_name]}")
        for hit in case.screening_hits
        if hit.kind is kind and hit.adjudication is adjudication and (other_company is None or hit.party_role.startswith(OTHER_COMPANY) == other_company)
    ]


def sanctions_match(case: CaseState, _: RuleContext) -> list[Finding]:
    return _screening_findings(case, HitKind.SANCTION, Adjudication.TRUE_MATCH, other_company=False)


def shared_director(case: CaseState, _: RuleContext) -> list[Finding]:
    return _screening_findings(case, HitKind.SANCTION, Adjudication.TRUE_MATCH, other_company=True)


def unresolved_screening(case: CaseState, _: RuleContext) -> list[Finding]:
    return [*_screening_findings(case, HitKind.SANCTION, Adjudication.NEEDS_REVIEW, None), *_screening_findings(case, HitKind.PEP, Adjudication.NEEDS_REVIEW, None)]


def politically_exposed(case: CaseState, _: RuleContext) -> list[Finding]:
    return _screening_findings(case, HitKind.PEP, Adjudication.TRUE_MATCH, None)


def adverse_media(case: CaseState, _: RuleContext) -> list[Finding]:
    """Adverse news is high risk; news not yet assessed is an unverified report, medium."""
    return [Finding(severity=RiskLevel.HIGH if finding.adverse else RiskLevel.MEDIUM, evidence_ids=finding.evidence_ids, title=f"{'Adverse' if finding.adverse else 'Unassessed'} news about {finding.subject}: {finding.title}") for finding in case.media if finding.adverse is not False]


def overdue_filings(case: CaseState, _: RuleContext) -> list[Finding]:
    registry = case.registry
    if registry is None:
        return []
    overdue = [what for what, late in ((f"accounts (due {registry.accounts_next_due})", registry.accounts_overdue), ("confirmation statement", registry.confirmation_statement_overdue)) if late]
    if not overdue:
        return []
    return [Finding(severity=RiskLevel.MEDIUM, evidence_ids=[_profile_id(case)], title=f"Overdue at the registry: {' and '.join(overdue)}")]


def insolvency(case: CaseState, _: RuleContext) -> list[Finding]:
    if case.registry is None or not case.registry.has_insolvency_history:
        return []
    return [Finding(severity=RiskLevel.HIGH, title="Insolvency history recorded", evidence_ids=[_profile_id(case)])]


def fca_status(case: CaseState, _: RuleContext) -> list[Finding]:
    if case.fca is None or case.fca.firm.status.casefold() in AUTHORISED_STATUSES:
        return []
    firm = case.fca.firm
    return [Finding(severity=RiskLevel.HIGH, evidence_ids=[f"{Source.FCA}:{firm.frn}:firm"], title=f"FCA register status is '{firm.status}'")]


def fca_permissions_changed(case: CaseState, _: RuleContext) -> list[Finding]:
    if case.fca is None or case.prior_fca_permissions is None:
        return []
    added = sorted(set(case.fca.permissions) - set(case.prior_fca_permissions))
    removed = sorted(set(case.prior_fca_permissions) - set(case.fca.permissions))
    if not added and not removed:
        return []
    title = f"FCA permissions changed since the last review: added {', '.join(added) or 'none'}; removed {', '.join(removed) or 'none'}"
    return [Finding(severity=RiskLevel.MEDIUM, evidence_ids=[f"{Source.FCA}:{case.fca.firm.frn}:permissions"], title=title)]


def _document_issues(kinds: set[str], severity: RiskLevel = RiskLevel.MEDIUM) -> Callable[[CaseState, RuleContext], list[Finding]]:
    """A check that raises one finding per document issue of these kinds."""

    def check(case: CaseState, _: RuleContext) -> list[Finding]:
        return [Finding(severity=severity, evidence_ids=issue.evidence_ids, title=issue.detail) for issue in case.document_issues if issue.issue in kinds]

    return check


def high_risk_jurisdictions(case: CaseState, context: RuleContext) -> list[Finding]:
    """The registration country, officers' nationalities and residences, and owners' countries,
    against the FATF lists. Matches ISO codes, country names and `COUNTRY_ALIASES`; a nationality
    adjective matches by prefix ("Iranian" starts with "Iran"). One finding per person and country."""
    lists = ((RiskLevel.HIGH, context.high_risk.call_for_action), (RiskLevel.MEDIUM, context.high_risk.increased_monitoring))
    places: list[tuple[str, str, list[str]]] = []  # (country, whose, evidence)
    if case.registry:
        places.append((case.registry.jurisdiction, "registration", [_profile_id(case)]))
        officers_id = registry_record_id(case.request.jurisdiction, case.registry.number, "officers")
        for record in case.officers:
            officer = record.officer
            places += [(country, officer.name, [officers_id]) for country in (officer.nationality, officer.country_of_residence) if country]
    if case.ownership:
        places += [(p.country, p.name, owner_evidence_ids(case)) for p in case.ownership.parties if p.country]
    findings: dict[tuple[str, str], Finding] = {}
    for country, whose, ids in places:
        for severity, countries in lists:
            for code, name in countries.items():
                names = (name, *COUNTRY_ALIASES.get(code, ()))
                if country.strip().upper() == code or any(country.strip().casefold().startswith(known.casefold()) for known in names):
                    findings.setdefault((whose, code), Finding(severity=severity, evidence_ids=ids, title=f"{whose}: connected to {name}, a FATF-listed jurisdiction"))
    return list(findings.values())


RULES = [
    Rule("assessment.no_registry_record", "POL-10.3", RiskCategory.REGULATORY, "customer identity cannot be verified in the registry", registry_record_missing),
    Rule("assessment.incomplete_checks", "POL-10.3", RiskCategory.REGULATORY, "customer due diligence could not be completed", incomplete_checks),
    Rule("ownership.possible_ubo", "POL-1.2", RiskCategory.OWNERSHIP, "beneficial owner holding band straddles the threshold", possible_owners),
    Rule("ownership.no_ubo", "POL-1.3", RiskCategory.OWNERSHIP, "no beneficial owner can be identified", no_beneficial_owner),
    Rule("ownership.circular", "POL-2.1", RiskCategory.OWNERSHIP, "circular ownership structure obscures control", circular_ownership),
    Rule("ownership.deep", "POL-2.2", RiskCategory.OWNERSHIP, "complex multi-layered ownership structure", deep_structure),
    Rule("screening.sanctions_match", "POL-3.1", RiskCategory.SCREENING, "confirmed sanctions match on customer, owner or director", sanctions_match),
    Rule("screening.shared_director", "POL-3.2", RiskCategory.SCREENING, "director who also directs a sanctioned company", shared_director),
    Rule("screening.unresolved", "POL-3.3", RiskCategory.SCREENING, "possible sanctions or PEP match not yet adjudicated", unresolved_screening),
    Rule("screening.pep", "POL-4.1", RiskCategory.SCREENING, "politically exposed person enhanced due diligence", politically_exposed),
    Rule("media.adverse", "POL-5.1", RiskCategory.ADVERSE_MEDIA, "adverse media financial crime sanctions evasion fraud", adverse_media),
    Rule("filing.overdue", "POL-6.1", RiskCategory.FILING, "overdue accounts or confirmation statement", overdue_filings),
    Rule("filing.insolvency", "POL-6.2", RiskCategory.FILING, "insolvency proceedings", insolvency),
    Rule("regulatory.fca_status", "POL-7.1", RiskCategory.REGULATORY, "firm not authorised for regulated activities", fca_status),
    Rule("regulatory.permissions_changed", "POL-7.2", RiskCategory.REGULATORY, "change in regulatory permissions since last review", fca_permissions_changed),
    Rule("documents.missing", "POL-8.1", RiskCategory.FILING, "required customer identification document missing", _document_issues({"missing"})),
    Rule("documents.expired", "POL-8.2", RiskCategory.FILING, "document past its validity date", _document_issues({"expired"})),
    Rule("documents.mismatch", "POL-8.3", RiskCategory.FILING, "document details differ from the registry", _document_issues({"address_mismatch", "name_mismatch", "number_mismatch"})),
    Rule("documents.suspected_injection", "POL-8.4", RiskCategory.FILING, "document text addressed to an automated reviewer, possible tampering", _document_issues({"suspected_injection"}, RiskLevel.HIGH)),
    Rule("jurisdiction.fatf", "POL-9.1", RiskCategory.REGULATORY, "high-risk jurisdiction FATF call for action or increased monitoring", high_risk_jurisdictions),
]
