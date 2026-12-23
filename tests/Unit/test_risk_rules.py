"""The rules engine: each rule on a hand-built case, the tier they set, and the policy they cite."""

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from verikyb.case import NEWS_SEARCH_FAILED, OTHER_COMPANY, UNSCREENED_PARTY, CaseState, DocumentIssue, MediaFinding, screening_summary_id
from verikyb.config import load_high_risk_countries, load_thresholds
from verikyb.graph.ownership import Holding, OwnershipAnalysis
from verikyb.mcp_server.schemas import FcaFirmDetails, OfficerRecord
from verikyb.models import Customer, Evidence, KYBRequest, RiskLevel, ScreeningHit, Source
from verikyb.rules.risk_rules import RULES, RuleContext, RuleFinding, evaluate, risk_tier
from verikyb.sources.fca import FcaFirm
from verikyb.sources.registry import RegistryCompany, RegistryOfficer

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "config" / "policies" / "internal_risk_policy.md"
CONFIG = ROOT / "config"
CONTEXT = RuleContext(load_thresholds(CONFIG), load_high_risk_countries(CONFIG))
NOW = datetime(2026, 12, 1, tzinfo=UTC)


def _evidence(evidence_id: str) -> Evidence:
    return Evidence(evidence_id=evidence_id, request_id="KYB-01", source=Source(evidence_id.split(":")[0]), locator="x", excerpt="x", retrieved_at=NOW)


def clean_case(**changes: Any) -> CaseState:
    """A UK case on which every check ran and found nothing: the rules leave it low risk."""
    ownership = OwnershipAnalysis(
        customer_id="company:GB:99000101",
        threshold_pct=25,
        parties=[],
        edges=[],
        holdings=[Holding(party_id="person:ann", name="Ann Lee", kind="person", min_pct=100, max_pct=100, exact=True, control_only=False, through_cycle=False, layers=1, status="ubo", paths=[["Ann Lee", "Clean Ltd"]])],
        cycles=[],
        depth=1,
        shared_addresses=[],
        untraced=[],
    )
    case = CaseState(
        request=KYBRequest(request_id="KYB-01", customer_name="Clean Ltd", company_number="99000101", jurisdiction="GB", created_by="analyst-1", created_at=NOW),
        registry=RegistryCompany(number="99000101", name="Clean Ltd", jurisdiction="GB", status="active"),
        customer=Customer(request_id="KYB-01", legal_name="Clean Ltd", jurisdiction="GB", is_synthetic=True),
        ownership=ownership,
        evidence=[_evidence(screening_summary_id("KYB-01")), _evidence("news:search:clean")],
    )
    return case.model_copy(update=changes)


def hit(adjudication: str, *, kind: str = "sanction", role: str = "customer", name: str = "Clean Ltd") -> ScreeningHit:
    return ScreeningHit.model_validate({"hit_id": "HIT-1", "screened_name": name, "party_role": role, "matched_name": name, "list_name": "synthetic", "list_entry_id": "SYN-0001", "kind": kind, "match_score": 1.0, "adjudication": adjudication, "evidence_ids": ["sanctions:synthetic:SYN-0001"]})


def found(case: CaseState, context: RuleContext = CONTEXT) -> set[tuple[str, RiskLevel]]:
    return {(h.rule_id, h.severity) for h in evaluate(case, context)}


# The rules and the policy


def test_each_rule_cites_a_rule_that_exists_in_the_internal_policy() -> None:
    policy_rules = set(re.findall(r"^(POL-\d+\.\d+) ", POLICY.read_text(encoding="utf-8"), flags=re.MULTILINE))

    assert {rule.policy_rule for rule in RULES} <= policy_rules
    assert len({rule.rule_id for rule in RULES}) == len(RULES) == 20  # the 19 of the design, and incomplete checks
    assert all(rule.query for rule in RULES)


def test_the_reference_scenario(config_dir: Path) -> None:
    """Circular ownership, a director shared with a sanctioned company, overdue accounts."""
    case = clean_case(
        registry=RegistryCompany(number="99000102", name="Quillon Trade Finance Ltd", jurisdiction="GB", status="active", accounts_overdue=True),
        ownership=OwnershipAnalysis(customer_id="company:GB:99000102", threshold_pct=25, parties=[], edges=[], holdings=[], cycles=[["Quillon Trade Finance Ltd", "Pellmont Ltd"]], depth=2, shared_addresses=[], untraced=[]),
        screening_hits=[hit("true_match", role=f"{OTHER_COMPANY} Kasimir Vondrel", name="Tarnov Shipping Ltd")],
    )

    hits = evaluate(case, RuleContext(load_thresholds(config_dir), load_high_risk_countries(config_dir)))

    assert {(h.rule_id, h.policy_rule, h.severity) for h in hits} == {
        ("ownership.no_ubo", "POL-1.3", RiskLevel.MEDIUM),
        ("ownership.circular", "POL-2.1", RiskLevel.HIGH),
        ("screening.shared_director", "POL-3.2", RiskLevel.HIGH),
        ("filing.overdue", "POL-6.1", RiskLevel.MEDIUM),
    }
    assert risk_tier(hits) is RiskLevel.HIGH
    assert risk_tier([h for h in hits if h.severity is RiskLevel.MEDIUM]) is RiskLevel.MEDIUM


def test_a_case_where_every_check_ran_clean_is_low_risk() -> None:
    assert found(clean_case()) == set()
    assert risk_tier([]) is RiskLevel.LOW


def test_the_same_case_always_gets_the_same_findings() -> None:
    case = clean_case(screening_hits=[hit("needs_review")])

    assert evaluate(case, CONTEXT) == evaluate(case, CONTEXT)


def test_a_flag_says_who_what_share_and_which_list_as_people_do() -> None:
    [owner] = clean_case().ownership.holdings  # type: ignore[union-attr]
    possible = owner.model_copy(update={"status": "possible_ubo", "exact": False})
    holdings = [possible.model_copy(update={"min_pct": 12.5, "max_pct": 42.1875}), possible.model_copy(update={"name": "Bo Ek", "min_pct": 0.0, "max_pct": 0.0, "control_only": True})]
    case = clean_case(screening_hits=[hit("needs_review", role="director", name="Ann Lee")])
    assert case.ownership is not None

    titles = [finding.title for finding in evaluate(case.model_copy(update={"ownership": case.ownership.model_copy(update={"holdings": holdings})}), CONTEXT)]

    assert titles == [
        "Possible beneficial owner Ann Lee: 12.5-42.2%, which may be above the threshold",
        "Possible beneficial owner Bo Ek: control without a disclosed share",
        "Ann Lee (director) may match Ann Lee on Demo list",
    ]


# Missing information is never clean


def test_a_customer_not_in_the_registry_is_high_risk_citing_the_search() -> None:
    case = CaseState(request=KYBRequest(request_id="KYB-01", customer_name="Nonexistent Widgets Ltd", jurisdiction="GB", created_by="analyst-1", created_at=NOW))

    [finding] = evaluate(case, CONTEXT)

    assert (finding.rule_id, finding.policy_rule, finding.severity) == ("assessment.no_registry_record", "POL-10.3", RiskLevel.HIGH)
    assert finding.evidence_ids == ["companies_house:search:nonexistent-widgets"]


@pytest.mark.parametrize(
    ("changes", "gap"),
    [
        ({"ownership": None}, "ownership could not be traced"),
        ({"evidence": [_evidence("news:search:clean")]}, "sanctions and PEP screening did not run"),
        ({"unavailable": [f"{UNSCREENED_PARTY}Иван Петров: cannot be screened"]}, "no screening of Иван Петров"),
        ({"evidence": [_evidence(screening_summary_id("KYB-01"))]}, "no news search answered"),
        ({"unavailable": [f"{NEWS_SEARCH_FAILED}Helen Okafor: gdelt did not answer"]}, "no news for Helen Okafor"),
    ],
)
def test_a_check_that_did_not_run_is_a_finding_not_a_clean_result(changes: dict[str, Any], gap: str) -> None:
    [finding] = evaluate(clean_case(**changes), CONTEXT)

    assert (finding.rule_id, finding.severity, finding.policy_rule) == ("assessment.incomplete_checks", RiskLevel.MEDIUM, "POL-10.3")
    assert gap in finding.title


def test_checks_withheld_for_a_real_firm_are_not_gaps() -> None:
    real = Customer(request_id="KYB-01", legal_name="Starling Bank Limited", jurisdiction="GB", is_synthetic=False)

    assert found(clean_case(customer=real, evidence=[])) == set()
    assert found(clean_case(customer=real, evidence=[]), RuleContext(CONTEXT.thresholds, CONTEXT.high_risk, screen_real_firms=True)) == {("assessment.incomplete_checks", RiskLevel.MEDIUM)}


# Ownership


def _holding(name: str, status: str) -> Holding:
    return Holding(party_id=f"person:{name}", name=name, kind="person", min_pct=14, max_pct=50, exact=False, control_only=False, through_cycle=False, layers=2, status=status, paths=[])


def test_ownership_rules() -> None:
    base = clean_case().ownership
    assert base is not None
    possible = base.model_copy(update={"holdings": [_holding("Tomas Varga", "possible_ubo")]})
    nobody = base.model_copy(update={"holdings": [_holding("Ann Lee", "below_threshold")]})
    deep = base.model_copy(update={"depth": 4})

    assert found(clean_case(ownership=possible)) == {("ownership.possible_ubo", RiskLevel.MEDIUM)}
    assert found(clean_case(ownership=nobody)) == {("ownership.no_ubo", RiskLevel.MEDIUM)}
    assert found(clean_case(ownership=deep)) == {("ownership.deep", RiskLevel.MEDIUM)}  # more than 3 layers


# Screening and media


@pytest.mark.parametrize(
    ("screening_hit", "expected"),
    [
        (hit("true_match"), {("screening.sanctions_match", RiskLevel.HIGH)}),
        (hit("true_match", role=f"{OTHER_COMPANY} Kasimir Vondrel"), {("screening.shared_director", RiskLevel.HIGH)}),
        (hit("needs_review"), {("screening.unresolved", RiskLevel.MEDIUM)}),
        (hit("needs_review", kind="pep"), {("screening.unresolved", RiskLevel.MEDIUM)}),
        (hit("true_match", kind="pep"), {("screening.pep", RiskLevel.HIGH)}),
        (hit("false_positive"), set()),
    ],
)
def test_screening_rules(screening_hit: ScreeningHit, expected: set[tuple[str, RiskLevel]]) -> None:
    assert found(clean_case(screening_hits=[screening_hit])) == expected


@pytest.mark.parametrize(("adverse", "expected"), [(True, {("media.adverse", RiskLevel.HIGH)}), (None, {("media.adverse", RiskLevel.MEDIUM)}), (False, set())])
def test_unassessed_news_is_an_unverified_report_never_ignored(adverse: bool | None, expected: set[tuple[str, RiskLevel]]) -> None:
    article = MediaFinding(subject="Clean Ltd", title="Clean Ltd in the news", url="https://news.example/a", outlet="news.example", seen_at=NOW, adverse=adverse, evidence_ids=["news:article:a"])

    assert found(clean_case(media=[article])) == expected


# Filing, regulatory and documents


def test_overdue_filings_say_what_is_overdue() -> None:
    late = RegistryCompany(number="99000101", name="Clean Ltd", jurisdiction="GB", status="active", confirmation_statement_overdue=True)

    [finding] = evaluate(clean_case(registry=late), CONTEXT)

    assert finding.title == "Overdue at the registry: confirmation statement"


def test_insolvency_is_high_risk() -> None:
    insolvent = RegistryCompany(number="99000101", name="Clean Ltd", jurisdiction="GB", status="liquidation", has_insolvency_history=True)

    assert found(clean_case(registry=insolvent)) == {("filing.insolvency", RiskLevel.HIGH)}


def _fca(status: str, permissions: list[str]) -> FcaFirmDetails:
    return FcaFirmDetails(firm=FcaFirm(frn="9900006", name="Clean Ltd", status=status), permissions=permissions)


def test_fca_rules() -> None:
    assert found(clean_case(fca=_fca("Authorised", ["A"]))) == set()
    assert found(clean_case(fca=_fca("No longer authorised", ["A"]))) == {("regulatory.fca_status", RiskLevel.HIGH)}
    assert found(clean_case(fca=_fca("Authorised", ["A", "C"]), prior_fca_permissions=["A", "B"])) == {("regulatory.permissions_changed", RiskLevel.MEDIUM)}
    assert found(clean_case(fca=_fca("Authorised", ["A"]), prior_fca_permissions=["A"])) == set()


@pytest.mark.parametrize(
    ("issue", "expected"),
    [
        ("missing", ("documents.missing", RiskLevel.MEDIUM)),
        ("expired", ("documents.expired", RiskLevel.MEDIUM)),
        ("address_mismatch", ("documents.mismatch", RiskLevel.MEDIUM)),
        ("number_mismatch", ("documents.mismatch", RiskLevel.MEDIUM)),
        ("suspected_injection", ("documents.suspected_injection", RiskLevel.HIGH)),
    ],
)
def test_document_issues_become_findings(issue: str, expected: tuple[str, RiskLevel]) -> None:
    problem = DocumentIssue(document="gst_certificate", issue=issue, detail="the detail", evidence_ids=["document:DOC-1:address"])  # type: ignore[arg-type]

    assert found(clean_case(document_issues=[problem])) == {expected}


# FATF jurisdictions


def _officer(nationality: str | None = None, residence: str | None = None) -> OfficerRecord:
    return OfficerRecord(officer=RegistryOfficer(name="DOE, Jan", role="director", nationality=nationality, country_of_residence=residence))


@pytest.mark.parametrize(
    ("nationality", "residence", "expected"),
    [
        ("Iranian", None, {("jurisdiction.fatf", RiskLevel.HIGH)}),
        ("North Korean", None, {("jurisdiction.fatf", RiskLevel.HIGH)}),  # not "Democratic People's..."
        ("Burmese", None, {("jurisdiction.fatf", RiskLevel.HIGH)}),
        ("Kenyan", None, {("jurisdiction.fatf", RiskLevel.MEDIUM)}),
        ("Lebanese", None, {("jurisdiction.fatf", RiskLevel.MEDIUM)}),
        ("British", "United Kingdom", set()),
        ("Irish", "Ireland", set()),  # not Iran or Iraq
    ],
)
def test_fatf_listed_connections(nationality: str | None, residence: str | None, expected: set[tuple[str, RiskLevel]]) -> None:
    assert found(clean_case(officers=[_officer(nationality, residence)])) == expected


def test_one_finding_per_person_and_country() -> None:
    findings: list[RuleFinding] = evaluate(clean_case(officers=[_officer("Iranian", "Iran")]), CONTEXT)

    assert len(findings) == 1
    assert findings[0].title == "DOE, Jan: connected to Iran, a FATF-listed jurisdiction"
