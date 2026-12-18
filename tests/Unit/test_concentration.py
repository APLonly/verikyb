"""The concentration measures follow their documented formulas, and say what they cannot measure
rather than showing a figure that looks complete."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from verikyb.case import CaseState
from verikyb.config import HighRiskCountries, load_high_risk_countries
from verikyb.finance.concentration import HIGHLY_CONCENTRATED, NOT_COMPUTED, concentration, country_code
from verikyb.graph.ownership import OwnershipAnalysis, Party
from verikyb.mcp_server.schemas import GleifParents, OfficerRecord
from verikyb.models import Customer, Evidence, KYBRequest, OwnershipEdge, OwnershipKind, PartyKind, Source
from verikyb.sources.gleif import LeiRecord
from verikyb.sources.registry import RegistryCompany, RegistryOfficer

OWNERS = "companies_house:1:owners"


def _edge(owner: str, kind: OwnershipKind = OwnershipKind.SHARES, band: tuple[float, float] | None = None, owned: str = "customer") -> OwnershipEdge:
    pct: dict[str, Any] = {"min_pct": band[0], "max_pct": band[1]} if band else {}
    return OwnershipEdge(owner_id=owner, owner_kind=PartyKind.PERSON, owned_id=owned, kind=kind, evidence_ids=[OWNERS], **pct)


def case(request_id: str, jurisdiction: str = "GB", sic: list[str] | None = None, parent: str | None = None, edges: list[OwnershipEdge] | None = None, officers: list[RegistryOfficer] | None = None) -> CaseState:
    """A customer owned by Tomas Varga (25-50%) and Eleanor Marsh (50-75%), controlled also by
    Gideon Ashworth, with one officer, under a GLEIF ultimate parent when one is named."""
    return CaseState(
        request=KYBRequest(request_id=request_id, customer_name="Larkfield Ventures Ltd", jurisdiction=jurisdiction, created_by="analyst-1", created_at=datetime.now(UTC)),
        registry=RegistryCompany(number="1", name="Larkfield Ventures Ltd", jurisdiction=jurisdiction, status="active"),
        customer=Customer(request_id=request_id, legal_name="Larkfield Ventures Ltd", jurisdiction=jurisdiction, is_synthetic=True, sic_codes=["64209", "70100"] if sic is None else sic, field_sources={"sic_codes": ["companies_house:1:profile"]}),
        ownership=OwnershipAnalysis(
            customer_id="customer",
            threshold_pct=25,
            parties=[
                Party(party_id="customer", name="Larkfield Ventures Ltd", kind=PartyKind.ENTITY),
                Party(party_id="em", name="Eleanor Marsh", kind=PartyKind.PERSON, country="England"),
                Party(party_id="tv", name="Tomas Varga", kind=PartyKind.PERSON, country="Myanmar"),
                Party(party_id="gx", name="Gideon Ashworth", kind=PartyKind.PERSON, country="Jersey"),
            ],
            edges=[_edge("tv", band=(25, 50)), _edge("em", band=(50, 75)), _edge("gx", OwnershipKind.SIGNIFICANT_CONTROL)] if edges is None else edges,
            holdings=[],
            cycles=[],
            depth=1,
            shared_addresses=[],
            untraced=[],
        ),
        officers=[OfficerRecord(officer=o) for o in (officers if officers is not None else [RegistryOfficer(name="MARSH, Eleanor", role="director", country_of_residence="United Kingdom")])],
        gleif=GleifParents(record=None, direct_parent=None, ultimate_parent=LeiRecord(lei="SYNT00TEST000000TEST", legal_name=parent, country="GB", entity_status="ACTIVE", registration_status="ISSUED")) if parent else None,
        evidence=[Evidence(evidence_id=i, request_id=request_id, source=Source.COMPANIES_HOUSE, locator=i, excerpt="-", retrieved_at=datetime.now(UTC)) for i in ("companies_house:1:profile", "companies_house:1:officers", OWNERS)],
    )


@pytest.fixture
def fatf(config_dir: Path) -> HighRiskCountries:
    return load_high_risk_countries(config_dir)


def test_concentration_follows_the_documented_formulas(fatf: HighRiskCountries) -> None:
    mine = case("KYB-01", parent="Larkfield Group PLC")
    sister = case("KYB-02", sic=["66190"], parent="LARKFIELD GROUP PLC")
    other = case("KYB-03", jurisdiction="IN", sic=["64191"])

    result = concentration(mine, [other, sister, mine], fatf)

    ownership = result.ownership
    assert [(h.holder, h.min_pct, h.max_pct) for h in ownership.shareholdings] == [("Eleanor Marsh", 50, 75), ("Tomas Varga", 25, 50)]
    assert ownership.hhi_min == 50**2 + 25**2  # 3,125: highly concentrated even at the low end
    assert ownership.hhi_max == 75**2 + 50**2  # 8,125
    assert ownership.highly_concentrated is True
    assert ownership.not_counted == ["Gideon Ashworth (significant control)"]  # control with no disclosed share
    countries = {c.code: c for c in result.countries}
    assert countries["GB"].parties == ["Larkfield Ventures Ltd (customer)", "Eleanor Marsh (officer, owner)", "Larkfield Group PLC (parent)"]  # "England" and "United Kingdom" are both GB
    assert countries["GB"].evidence_ids == ["companies_house:1:officers", OWNERS, "companies_house:1:profile"]
    assert (countries["MM"].fatf, countries["MM"].fatf_checked) == ("call_for_action", True)
    assert (countries["JE"].fatf, countries["JE"].fatf_checked) == (None, True)
    assert [(s.code, s.division) for s in result.sectors] == [("64209", "64"), ("70100", "70")]
    shares = {(p.dimension, p.value): p.request_ids for p in result.portfolio}
    assert shares == {
        ("group", "Larkfield Group PLC"): ["KYB-02", "KYB-01"],  # names compared by company key
        ("sector", "64"): ["KYB-03", "KYB-01"],
        ("sector", "70"): ["KYB-01"],
        ("country", "GB"): ["KYB-02", "KYB-01"],
    }
    assert {p.total for p in result.portfolio} == {3}
    assert result.not_computed == NOT_COMPUTED


@pytest.mark.parametrize(
    ("bands", "expected"),
    [
        ([(60, 60), (40, 40)], True),  # 3,600 + 1,600
        ([(10, 10)] * 10, False),  # ten equal holders: 1,000
        ([(25, 50), (25, 50)], None),  # 1,250 to 5,000: the bands cannot tell
        ([(30, 50)], False),  # 900 to 2,500: at the threshold is not above it
    ],
)
def test_highly_concentrated_only_when_the_whole_range_says_so(fatf: HighRiskCountries, bands: list[tuple[float, float]], expected: bool | None) -> None:
    edges = [_edge(f"p{n}", band=band) for n, band in enumerate(bands)]
    parties = [Party(party_id="customer", name="Larkfield Ventures Ltd", kind=PartyKind.ENTITY), *(Party(party_id=f"p{n}", name=f"Holder {n}", kind=PartyKind.PERSON) for n in range(len(bands)))]
    mine = case("KYB-01", edges=edges)
    assert mine.ownership is not None
    mine = mine.model_copy(update={"ownership": mine.ownership.model_copy(update={"parties": parties})})

    ownership = concentration(mine, [mine], fatf).ownership

    assert ownership.highly_concentrated is expected
    assert ownership.hhi_max is not None
    assert ownership.hhi_max <= 10_000
    assert (ownership.hhi_min is not None and ownership.hhi_min > HIGHLY_CONCENTRATED) == (expected is True)


def test_no_disclosed_share_is_no_index_never_zero(fatf: HighRiskCountries) -> None:
    mine = case("KYB-01", edges=[_edge("gx", OwnershipKind.SIGNIFICANT_CONTROL), _edge("tv", OwnershipKind.VOTING_RIGHTS, band=(25, 50))])

    ownership = concentration(mine, [mine], fatf).ownership

    assert (ownership.shareholdings, ownership.hhi_min, ownership.hhi_max, ownership.highly_concentrated) == ([], None, None, None)
    assert ownership.not_counted == ["Gideon Ashworth (significant control)", "Tomas Varga (voting rights)"]


def test_only_direct_holdings_are_counted(fatf: HighRiskCountries) -> None:
    mine = case("KYB-01", edges=[_edge("em", band=(75, 100)), _edge("tv", band=(50, 75), owned="em")])  # Varga owns Marsh's stake, not the customer

    ownership = concentration(mine, [mine], fatf).ownership

    assert [h.holder for h in ownership.shareholdings] == ["Eleanor Marsh"]
    assert ownership.not_counted == []


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("GB", ("GB", "United Kingdom", True)),
        ("United Kingdom", ("GB", "United Kingdom", True)),
        ("England", ("GB", "United Kingdom", True)),  # a part of a country
        ("UK", ("GB", "United Kingdom", True)),  # what registries write, though not an ISO code
        ("england and wales", ("GB", "United Kingdom", True)),
        ("Saint George", ("Saint George", "Saint George", False)),  # a parish in five countries: not guessed
        ("Atlantis", ("Atlantis", "Atlantis", False)),
    ],
)
def test_countries_are_normalised_or_kept_as_written(written: str, expected: tuple[str, str, bool]) -> None:
    assert country_code(written) == expected


def test_a_country_that_names_no_known_country_is_not_said_to_be_off_the_fatf_lists(fatf: HighRiskCountries) -> None:
    mine = case("KYB-01", officers=[RegistryOfficer(name="DOE, Jan", role="director", country_of_residence="Atlantis"), RegistryOfficer(name="ROE, Ann", role="director", country_of_residence="Myanmar", resigned_on=datetime(2020, 1, 1, tzinfo=UTC).date())])

    countries = {c.code: c for c in concentration(mine, [mine], fatf).countries}

    assert (countries["Atlantis"].fatf_checked, countries["Atlantis"].fatf) == (False, None)
    assert countries["MM"].parties == ["Tomas Varga (owner)"]  # an officer who resigned is not exposure now


def test_the_case_is_counted_once_whether_the_portfolio_lists_it_or_not(fatf: HighRiskCountries) -> None:
    mine, other = case("KYB-02"), case("KYB-01")
    stale = mine.model_copy(update={"request": mine.request.model_copy(update={"jurisdiction": "IN"})})

    without, twice = concentration(mine, [other], fatf), concentration(mine, [stale, other, mine], fatf)

    for result in (without, twice):
        country = next(p for p in result.portfolio if p.dimension == "country")
        assert (country.request_ids, country.total) == (["KYB-01", "KYB-02"], 2)


def test_a_code_that_does_not_start_with_two_digits_has_no_division(fatf: HighRiskCountries) -> None:
    mine = case("KYB-01", sic=["64209", "None Supplied"])

    result = concentration(mine, [mine], fatf)

    assert [(s.code, s.division) for s in result.sectors] == [("64209", "64"), ("None Supplied", None)]
    assert [p.value for p in result.portfolio if p.dimension == "sector"] == ["64"]


def test_no_registry_record_has_no_geography(fatf: HighRiskCountries) -> None:
    mine = case("KYB-01").model_copy(update={"registry": None})

    assert concentration(mine, [mine], fatf).countries == []
