"""Concentration measures for the Concentration tab, computed in code from the case.

Ownership
    The direct shareholdings in the customer with a disclosed share, largest first.
    Herfindahl-Hirschman index: HHI = sum of (share in %)^2 over those holdings, from 0 (spread) to
    10,000 (one holder). Registries disclose bands, so HHI is a range: low = sum(min_pct^2), high =
    min(10,000, sum(max_pct^2)). Above 2,500 is highly concentrated: `highly_concentrated` is true
    when even the low end is above it, false when even the high end is not, and None when the
    bands cannot tell. A holder without a disclosed share (control, voting rights only) cannot be
    counted, and is named in `not_counted`, so the index never looks complete when it is not.
Geography
    The countries of the group's companies (the customer, its company owners, its GLEIF parents),
    of its owners and of its officers (country of residence), each listing its parties. Countries
    are normalised to ISO codes ("England" and "United Kingdom" are both GB); one that names no
    country is kept as written, and not checked against the FATF lists, which says so.
Sector
    The customer's activity codes (SIC in the UK, NIC in India) and their divisions: the first two
    digits of each code.
Portfolio
    For the customer's group (its GLEIF ultimate parent, else its largest company owner, else
    itself), each of its sector divisions and its country:
    share = requests in the workbench that match / all requests, this one included.

Customer or revenue concentration needs annual-report text, which no recorded source provides,
so it is not computed: `not_computed` says so.
"""

from collections import defaultdict
from collections.abc import Iterable
from functools import cache
from typing import Literal

import pycountry

from verikyb.case import CaseState, registry_record_id
from verikyb.config import HighRiskCountries
from verikyb.graph.ownership import OwnershipAnalysis
from verikyb.models import DomainModel, OwnershipKind, PartyKind, Source
from verikyb.resolution.matcher import company_key, display_name

HHI_MAX = 10_000.0
HIGHLY_CONCENTRATED = 2_500.0
NOT_COMPUTED = ["Customer and revenue concentration: it needs annual-report text, which no recorded source provides."]
# What registries write that is not an ISO name: one country, as far as the FATF lists go.
ALIASES = {"uk": "GB", "great britain": "GB", "england and wales": "GB", "england & wales": "GB"}
FatfList = Literal["call_for_action", "increased_monitoring"]
Dimension = Literal["group", "sector", "country"]


class Shareholding(DomainModel):
    holder: str
    min_pct: float
    max_pct: float
    evidence_ids: list[str]


class OwnershipConcentration(DomainModel):
    shareholdings: list[Shareholding]  # direct ones, largest first
    hhi_min: float | None  # None: no disclosed share to measure, never 0
    hhi_max: float | None
    highly_concentrated: bool | None  # None: no shares, or the bands straddle the threshold
    not_counted: list[str]  # "Gideon Ashworth (significant control)": holders with no disclosed share


class CountryExposure(DomainModel):
    code: str  # ISO 3166 alpha-2, or the value as written when it names no known country
    name: str
    parties: list[str]  # "Eleanor Marsh (officer, owner)"
    fatf_checked: bool  # false when the value names no known country
    fatf: FatfList | None
    evidence_ids: list[str]


class SectorCode(DomainModel):
    code: str
    division: str | None  # None for a code that does not start with two digits
    evidence_ids: list[str]


class PortfolioShare(DomainModel):
    dimension: Dimension
    value: str
    request_ids: list[str]  # the matching requests, this one included
    total: int  # all requests in the workbench


class PortfolioEntry(DomainModel):
    """What the portfolio measures need of a request. Kept with its summary (overview.py), so comparing a
    case with every other reads a row for each, not every case."""

    request_id: str
    group: str | None
    divisions: list[str]
    country: str


class Concentration(DomainModel):
    ownership: OwnershipConcentration
    countries: list[CountryExposure]
    sectors: list[SectorCode]
    portfolio: list[PortfolioShare]
    not_computed: list[str]


def portfolio_entry(case: CaseState) -> PortfolioEntry:
    return PortfolioEntry(request_id=case.request.request_id, group=_group(case), divisions=sorted(_divisions(case)), country=case.request.jurisdiction)


def concentration(case: CaseState, portfolio: Iterable[CaseState | PortfolioEntry], fatf: HighRiskCountries) -> Concentration:
    """`portfolio` is every request, as a case or as its entry; this one is counted once, as given,
    whether the list has it or not."""
    entries = [entry if isinstance(entry, PortfolioEntry) else portfolio_entry(entry) for entry in portfolio]
    others = [entry for entry in entries if entry.request_id != case.request.request_id]
    customer = case.customer
    sectors = [SectorCode(code=code, division=_division(code), evidence_ids=customer.field_sources.get("sic_codes", [])) for code in customer.sic_codes] if customer else []
    return Concentration(ownership=_ownership(case.ownership), countries=_countries(case, fatf), sectors=sectors, portfolio=_portfolio(portfolio_entry(case), others), not_computed=NOT_COMPUTED)


def country_code(value: str) -> tuple[str, str, bool]:
    """The ISO code and name for a country as sources write it ("GB", "Jersey", "England", "UK"),
    and whether it was recognised; one that is not is returned as written."""
    return _country(value.strip())


def _ownership(analysis: OwnershipAnalysis | None) -> OwnershipConcentration:
    holdings: list[Shareholding] = []
    not_counted: list[str] = []
    if analysis:
        names = {party.party_id: party.name for party in analysis.parties}
        direct = [edge for edge in analysis.edges if edge.owned_id == analysis.customer_id]
        for edge in direct:
            if edge.kind is OwnershipKind.SHARES and edge.min_pct is not None and edge.max_pct is not None:
                holdings.append(Shareholding(holder=names[edge.owner_id], min_pct=edge.min_pct, max_pct=edge.max_pct, evidence_ids=edge.evidence_ids))
        counted = {edge.owner_id for edge in direct if edge.kind is OwnershipKind.SHARES and edge.min_pct is not None}
        not_counted = sorted({f"{names[e.owner_id]} ({e.kind.replace('_', ' ')})" for e in direct if e.owner_id not in counted})
    holdings.sort(key=lambda holding: (-holding.max_pct, -holding.min_pct, holding.holder))
    if not holdings:
        return OwnershipConcentration(shareholdings=[], hhi_min=None, hhi_max=None, highly_concentrated=None, not_counted=not_counted)
    low = round(min(HHI_MAX, sum(h.min_pct**2 for h in holdings)), 1)
    high = round(min(HHI_MAX, sum(h.max_pct**2 for h in holdings)), 1)
    highly = True if low > HIGHLY_CONCENTRATED else False if high <= HIGHLY_CONCENTRATED else None
    return OwnershipConcentration(shareholdings=holdings, hhi_min=low, hhi_max=high, highly_concentrated=highly, not_counted=not_counted)


def _countries(case: CaseState, fatf: HighRiskCountries) -> list[CountryExposure]:
    registry = case.registry
    if registry is None:
        return []
    known = {e.evidence_id for e in case.evidence}
    jurisdiction = case.request.jurisdiction
    parties: list[tuple[str, str, str | None, list[str]]] = []  # name, role, country, evidence
    customer_ids = (case.customer.field_sources.get("legal_name") if case.customer else None) or _cited(known, registry_record_id(jurisdiction, registry.number, "profile"))
    parties.append((registry.name, "customer", registry.jurisdiction, customer_ids))
    if case.ownership:
        for party in case.ownership.parties:
            if party.party_id != case.ownership.customer_id:
                ids = sorted({i for edge in case.ownership.edges if edge.owner_id == party.party_id for i in edge.evidence_ids})
                parties.append((party.name, "owner" if party.kind is PartyKind.PERSON else "group company", party.country, ids))
    if case.gleif:
        gleif_ids = _cited(known, f"{Source.GLEIF}:{registry.number}")
        parties += [(parent.legal_name, "parent", parent.country, gleif_ids) for parent in (case.gleif.direct_parent, case.gleif.ultimate_parent) if parent]
    officer_ids = _cited(known, registry_record_id(jurisdiction, registry.number, "officers"))
    parties += [(display_name(r.officer.name), "officer", r.officer.country_of_residence, officer_ids) for r in case.officers if r.officer.resigned_on is None]

    roles: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    shown: dict[str, dict[str, str]] = defaultdict(dict)  # code -> party key -> the name as first written
    evidence: dict[str, set[str]] = defaultdict(set)
    countries: dict[str, tuple[str, bool]] = {}
    for name, role, country, ids in parties:
        if not country or not country.strip():
            continue
        code, country_name, recognised = country_code(country)
        countries[code] = (country_name, recognised)
        key = company_key(name) or name.casefold()
        shown[code].setdefault(key, name)
        roles[code][key].add(role)
        evidence[code].update(ids)
    exposures = [
        CountryExposure(
            code=code,
            name=countries[code][0],
            parties=[f"{shown[code][key]} ({', '.join(sorted(r))})" for key, r in by_party.items()],
            fatf_checked=countries[code][1],
            fatf=_fatf(code, fatf) if countries[code][1] else None,
            evidence_ids=sorted(evidence[code]),
        )
        for code, by_party in roles.items()
    ]
    return sorted(exposures, key=lambda exposure: (-len(exposure.parties), exposure.name))


def _portfolio(mine: PortfolioEntry, others: list[PortfolioEntry]) -> list[PortfolioShare]:
    portfolio = [*others, mine]
    total, shares = len(portfolio), []
    if mine.group:
        shares.append(_share("group", mine.group, [e for e in portfolio if e.group and company_key(e.group) == company_key(mine.group)], total))
    for division in mine.divisions:
        shares.append(_share("sector", division, [e for e in portfolio if division in e.divisions], total))
    shares.append(_share("country", mine.country, [e for e in portfolio if e.country == mine.country], total))
    return shares


def _share(dimension: Dimension, value: str, matches: list[PortfolioEntry], total: int) -> PortfolioShare:
    return PortfolioShare(dimension=dimension, value=value, request_ids=[e.request_id for e in matches], total=total)


def _group(case: CaseState) -> str | None:
    """The group's name: the GLEIF ultimate parent, else the largest company owner, else itself."""
    if case.gleif and case.gleif.ultimate_parent:
        return case.gleif.ultimate_parent.legal_name
    if case.ownership:
        companies = [h.name for h in case.ownership.holdings if h.kind is PartyKind.ENTITY]
        if companies:
            return companies[0]  # holdings come largest first
    return case.registry.name if case.registry else None


def _divisions(case: CaseState) -> set[str]:
    return {division for code in case.customer.sic_codes if (division := _division(code))} if case.customer else set()


def _division(code: str) -> str | None:
    return code[:2] if code[:2].isdigit() and len(code) >= 2 else None


@cache
def _country(value: str) -> tuple[str, str, bool]:
    if value.casefold() in ALIASES:
        value = ALIASES[value.casefold()]
    try:
        country = pycountry.countries.lookup(value)
    except LookupError:
        # A part of a country, such as England: only when its name is one country's part. "Saint
        # George" names a part of five, and is kept as written rather than guessed.
        owners = {s.country_code for s in pycountry.subdivisions if s.name.casefold() == value.casefold()}
        if len(owners) != 1:
            return value, value, False
        found = pycountry.countries.get(alpha_2=owners.pop())
        if found is None:
            return value, value, False
        country = found
    return country.alpha_2, country.name, True


def _fatf(code: str, fatf: HighRiskCountries) -> FatfList | None:
    if code in fatf.call_for_action:
        return "call_for_action"
    if code in fatf.increased_monitoring:
        return "increased_monitoring"
    return None


def _cited(known: set[str], evidence_id: str) -> list[str]:
    return [evidence_id] if evidence_id in known else []
