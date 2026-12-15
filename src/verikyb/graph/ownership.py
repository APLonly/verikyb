"""Ownership analysis: who owns the customer, directly or through other companies.

Effective ownership follows every chain from a holder to the customer: shares multiply along a path and add up across paths. Registries often disclose bands (a UK PSC holds "more than 25% but not more than 50%"), so every figure is a range: the product of the lower bounds and of the upperbounds.
A band's lower bound means "more than", so when the lower bound of a banded holding reaches the threshold, beneficial ownership is proven; when only the upper bound passes it, the holder is a possible beneficial owner and needs review.

Nothing missing looks clean: a company whose owners could not be traced says why, and a holding that runs through circular ownership (where shares feed back on themselves, so simple paths can understate it) is never below the threshold.

The storage behind the analysis is an `OwnershipGraph` protocol: NetworkX today; a Neo4j store could implement the same protocol.
"""

from typing import Literal, Protocol

from verikyb.models import DomainModel, OwnershipEdge, OwnershipKind, PartyKind
from verikyb.resolution.matcher import company_key, normalise
from verikyb.sources.http import SourceUnavailableError
from verikyb.sources.registry import RegistryAdapter, RegistryCompany, RegistryOwner

HoldingStatus = Literal["ubo", "possible_ubo", "below_threshold"]
PRECISION = 9  # decimal places kept before comparing with the threshold: 0.5 x 0.5 is exactly 25%


class Party(DomainModel):
    party_id: str
    name: str
    kind: PartyKind
    registration_number: str | None = None
    country: str | None = None
    address: str | None = None
    owners_untraced: str | None = None  # for a company: why its own owners were not followed


class Holding(DomainModel):
    """A person's or top-level company's effective share of the customer."""

    party_id: str
    name: str
    kind: PartyKind
    min_pct: float
    max_pct: float
    exact: bool  # every holding on every path disclosed an exact percentage
    control_only: bool  # some path is control without a disclosed share
    through_cycle: bool  # some path passes through circular ownership
    layers: int
    status: HoldingStatus
    paths: list[list[str]]  # party names from holder to customer


class OwnershipAnalysis(DomainModel):
    customer_id: str
    threshold_pct: float
    parties: list[Party]
    edges: list[OwnershipEdge]
    holdings: list[Holding]
    cycles: list[list[str]]  # party names, starting from the customer when it is in the cycle
    depth: int  # the most company layers between a holder and the customer
    shared_addresses: list[list[str]]  # companies registered at the same address
    untraced: list[str]  # "Company: why its owners were not followed"


class OwnershipGraph(Protocol):
    def add_party(self, party: Party) -> None:
        """Adds a party, or fills in what an earlier record of the same party lacked."""
        ...

    def add_edge(self, edge: OwnershipEdge) -> None: ...

    def parties(self) -> list[Party]: ...

    def edges(self) -> list[OwnershipEdge]: ...

    def paths_to(self, target_id: str) -> dict[str, list[list[OwnershipEdge]]]:
        """Every simple path from each direct or indirect holder to the target."""
        ...

    def cycles(self) -> list[list[str]]: ...


async def build_ownership_graph(registry: RegistryAdapter, company_number: str, graph: OwnershipGraph, max_depth: int) -> str:
    """Walks owners upwards from the customer through company owners; returns its party ID."""
    customer = await registry.company(company_number)
    if customer is None:
        raise LookupError(f"{company_number} is not in the {registry.jurisdiction} registry")
    customer_party = _company_party(_company_id(registry.jurisdiction, company_number), customer)
    graph.add_party(customer_party)
    to_walk, walked = [(company_number, customer_party, 0)], {company_number}
    while to_walk:
        number, owned, depth = to_walk.pop()
        try:
            owners = await registry.owners(number)
        except SourceUnavailableError as error:
            if depth == 0:
                raise
            graph.add_party(owned.model_copy(update={"owners_untraced": f"owners unavailable ({error})"}))
            continue
        for owner in owners:
            if owner.ceased_on:
                continue
            party = _owner_party(registry.jurisdiction, owner)
            graph.add_party(party)
            graph.add_edge(_edge(party, owned, owner, f"{registry.source}:{number}:owners"))
            parent = owner.registration_number
            if owner.kind is not PartyKind.ENTITY or (parent and parent in walked):
                continue
            if not parent:
                graph.add_party(party.model_copy(update={"owners_untraced": "no registration number disclosed"}))
                continue
            walked.add(parent)
            company: RegistryCompany | str = f"more than {max_depth} layers above the customer"
            if depth + 1 < max_depth:
                company = await _company_or_reason(registry, parent)
            if isinstance(company, str):
                reason = company
            elif company_key(company.name) != company_key(owner.name):
                reason = f"the {registry.jurisdiction} registry's {parent} is {company.name}, not this company"
            else:
                parent_party = _company_party(party.party_id, company)
                graph.add_party(parent_party)
                to_walk.append((parent, parent_party, depth + 1))
                continue
            graph.add_party(party.model_copy(update={"owners_untraced": reason}))
    return customer_party.party_id


def analyse(graph: OwnershipGraph, customer_id: str, threshold_pct: float) -> OwnershipAnalysis:
    parties = {party.party_id: party for party in graph.parties()}
    owned = {edge.owned_id for edge in graph.edges()}
    cycles = [_from_customer(cycle, customer_id) for cycle in graph.cycles()]
    in_cycle = {party_id for cycle in cycles for party_id in cycle}
    holdings = [_holding(parties[holder_id], paths, parties, threshold_pct, in_cycle) for holder_id, paths in graph.paths_to(customer_id).items() if parties[holder_id].kind is PartyKind.PERSON or holder_id not in owned]
    by_address: dict[str, list[str]] = {}
    for party in parties.values():
        if party.kind is PartyKind.ENTITY and party.address:
            by_address.setdefault(normalise(party.address), []).append(party.name)
    return OwnershipAnalysis(
        customer_id=customer_id,
        threshold_pct=threshold_pct,
        parties=list(parties.values()),
        edges=graph.edges(),
        holdings=sorted(holdings, key=lambda h: (-h.max_pct, h.name)),
        cycles=sorted([parties[party_id].name for party_id in cycle] for cycle in cycles),
        depth=max((holding.layers for holding in holdings), default=0),
        shared_addresses=sorted(sorted(names) for names in by_address.values() if len(names) > 1),
        untraced=sorted(f"{party.name}: {party.owners_untraced}" for party in parties.values() if party.owners_untraced),
    )


def _holding(holder: Party, paths: list[list[OwnershipEdge]], parties: dict[str, Party], threshold: float, in_cycle: set[str]) -> Holding:
    low = high = 0.0
    control_only = False
    for path in paths:
        if any(edge.min_pct is None or edge.max_pct is None for edge in path):
            control_only = True  # a right to control, with no share to add up
            continue
        path_low = path_high = 1.0
        for edge in path:
            path_low *= (edge.min_pct or 0) / 100
            path_high *= (edge.max_pct or 0) / 100
        low, high = low + path_low * 100, high + path_high * 100
    low, high = round(min(low, 100.0), PRECISION), round(min(high, 100.0), PRECISION)
    exact = not control_only and all(edge.min_pct == edge.max_pct for path in paths for edge in path)
    through_cycle = any(edge.owned_id in in_cycle for path in paths for edge in path)
    status: HoldingStatus
    # The law says MORE THAN the threshold: an exact 25% is not more than 25%, but a band's lower
    # bound already means "more than", so a banded 25% is.
    if (exact and low > threshold) or (not exact and low >= threshold and low > 0):
        status = "ubo"
    elif high > threshold or control_only or through_cycle:
        status = "possible_ubo"
    else:
        status = "below_threshold"
    return Holding(
        party_id=holder.party_id,
        name=holder.name,
        kind=holder.kind,
        min_pct=round(low, 4),
        max_pct=round(high, 4),
        exact=exact,
        control_only=control_only,
        through_cycle=through_cycle,
        layers=max(len(path) for path in paths),
        status=status,
        paths=[[holder.name, *(parties[edge.owned_id].name for edge in path)] for path in paths],
    )


def _from_customer(cycle: list[str], customer_id: str) -> list[str]:
    """The same cycle in a stable order: from the customer if it is in it, each owning the next."""
    start = cycle.index(customer_id) if customer_id in cycle else cycle.index(min(cycle))
    return cycle[start:] + cycle[:start]


async def _company_or_reason(registry: RegistryAdapter, number: str) -> RegistryCompany | str:
    """The parent company, or why the walk ends there: not in the registry, or the lookup failed."""
    try:
        company = await registry.company(number)
    except SourceUnavailableError as error:
        return f"registry lookup failed ({error})"
    return company or f"not found in the {registry.jurisdiction} registry"


def _company_id(jurisdiction: str, number: str) -> str:
    return f"company:{jurisdiction}:{number}"


def _owner_party(jurisdiction: str, owner: RegistryOwner) -> Party:
    # A company with a registration number is the same party wherever it appears; anyone else is
    # known by their name.
    number = owner.registration_number if owner.kind is PartyKind.ENTITY else None
    party_id = _company_id(jurisdiction, number) if number else f"{owner.kind}:{normalise(owner.name)}"
    return Party(party_id=party_id, name=owner.name, kind=owner.kind, registration_number=owner.registration_number, country=owner.country)


def _edge(owner: Party, owned: Party, record: RegistryOwner, evidence_id: str) -> OwnershipEdge:
    return OwnershipEdge(
        owner_id=owner.party_id,
        owner_kind=owner.kind,
        owned_id=owned.party_id,
        kind=OwnershipKind.SHARES if record.min_pct is not None else OwnershipKind.SIGNIFICANT_CONTROL,
        min_pct=record.min_pct,
        max_pct=record.max_pct,
        evidence_ids=[evidence_id],
    )


def _company_party(party_id: str, company: RegistryCompany) -> Party:
    address = company.address
    return Party(
        party_id=party_id,
        name=company.name,
        kind=PartyKind.ENTITY,
        registration_number=company.number,
        country=company.jurisdiction,
        address=", ".join([*address.lines, address.postal_code or ""]) if address else None,
    )
