"""The Profile tab's view of a customer: its corporate hierarchy and its officers.

The hierarchy joins two sources: the ownership graph (the companies and people that own the
customer, from the registry) and GLEIF's direct and ultimate parents. A parent the ownership graph
already has is one node, not two: the same registration number, or the same name in the same
country (a name alone is not enough: "Larkfield Holdings Ltd" in Jersey is not the one in England).

Every node, link and officer cites the evidence it comes from, and only evidence the case holds.
GLEIF child records are not fetched, so subsidiaries are not shown.
"""

from typing import Literal

from verikyb.case import CaseState, registry_record_id, registry_source
from verikyb.finance.concentration import country_code
from verikyb.graph.ownership import Party
from verikyb.models import DomainModel, OwnershipEdge, PartyKind, Source
from verikyb.resolution.matcher import company_key, display_name
from verikyb.sources.gleif import LeiRecord

NodeKind = Literal["customer", "company", "person", "parent"]


class Node(DomainModel):
    id: str
    label: str
    kind: NodeKind
    country: str | None  # as the source wrote it
    evidence_ids: list[str]


class Link(DomainModel):
    owner: str  # node IDs
    owned: str
    label: str  # "50-75% shares", "significant control", "direct parent (GLEIF)"
    evidence_ids: list[str]


class Officer(DomainModel):
    """An officer as the registry lists it: the role in its own words ("director", "LLP member",
    "nominee secretary"), never folded into a fixed list."""

    name: str
    role: str
    nationality: str | None
    country_of_residence: str | None
    born: str | None  # "1971-04": registries publish the month and year only
    appointed_on: str | None
    resigned_on: str | None
    evidence_ids: list[str]


class Profile(DomainModel):
    nodes: list[Node]  # the customer first
    links: list[Link]
    officers: list[Officer]  # serving ones first, then those who resigned


def profile(case: CaseState) -> Profile:
    """No registry record, no hierarchy: the company was not identified, and nothing is guessed."""
    registry = case.registry
    if registry is None:
        return Profile(nodes=[], links=[], officers=[])
    known = {e.evidence_id for e in case.evidence}
    jurisdiction = case.request.jurisdiction
    ownership = case.ownership
    customer_id = ownership.customer_id if ownership else registry.number
    cited_profile = _cited(known, registry_record_id(jurisdiction, registry.number, "profile"))
    customer_ids = (case.customer.field_sources.get("legal_name") if case.customer else None) or cited_profile
    nodes = {customer_id: Node(id=customer_id, label=registry.name, kind="customer", country=registry.jurisdiction, evidence_ids=customer_ids)}
    parties: dict[str, Party] = {}
    links: list[Link] = []
    if ownership:
        for party in ownership.parties:
            if party.party_id != customer_id:
                owns = [e for e in ownership.edges if e.owner_id == party.party_id]
                parties[party.party_id] = party
                nodes[party.party_id] = Node(id=party.party_id, label=party.name, kind="person" if party.kind is PartyKind.PERSON else "company", country=party.country, evidence_ids=sorted({i for edge in owns for i in edge.evidence_ids}))
        links = [Link(owner=e.owner_id, owned=e.owned_id, label=_band(e), evidence_ids=e.evidence_ids) for e in ownership.edges]
    if case.gleif:
        gleif_ids = _cited(known, f"{Source.GLEIF}:{registry.number}")
        child = customer_id
        for role, parent in (("direct parent", case.gleif.direct_parent), ("ultimate parent", case.gleif.ultimate_parent)):
            if parent is None:
                continue
            node_id = next((n.id for n in nodes.values() if n.kind != "person" and _same_company(n, parties.get(n.id), parent)), f"lei:{parent.lei}")
            nodes.setdefault(node_id, Node(id=node_id, label=parent.legal_name, kind="parent", country=parent.country, evidence_ids=gleif_ids))
            if node_id != child and not any(k.owner == node_id and k.owned == child for k in links):
                links.append(Link(owner=node_id, owned=child, label=f"{role} (GLEIF)", evidence_ids=gleif_ids))
            child = node_id
    listed = _cited(known, registry_record_id(jurisdiction, registry.number, "officers"))
    source = registry_source(jurisdiction)
    officers = [
        Officer(
            name=display_name(r.officer.name),
            role=r.officer.role.replace("-", " "),
            nationality=r.officer.nationality,
            country_of_residence=r.officer.country_of_residence,
            born=f"{r.officer.birth_year}-{r.officer.birth_month:02d}" if r.officer.birth_year and r.officer.birth_month else (str(r.officer.birth_year) if r.officer.birth_year else None),
            appointed_on=r.officer.appointed_on.isoformat() if r.officer.appointed_on else None,
            resigned_on=r.officer.resigned_on.isoformat() if r.officer.resigned_on else None,
            evidence_ids=listed + (_cited(known, f"{source}:officer:{r.officer.officer_id}:appointments") if r.officer.officer_id else []),
        )
        for r in case.officers
    ]
    officers.sort(key=lambda officer: officer.resigned_on is not None)  # stable: the registry's order within each
    return Profile(nodes=list(nodes.values()), links=links, officers=officers)


def _same_company(node: Node, party: Party | None, parent: LeiRecord) -> bool:
    """A GLEIF parent is this node's company when both name the same registration number, or the
    same name in the same country (or a country only one of them gives)."""
    if party and party.registration_number and parent.registered_as:
        return party.registration_number.casefold() == parent.registered_as.casefold()
    if company_key(node.label) != company_key(parent.legal_name):
        return False
    return not node.country or not parent.country or country_code(node.country)[0] == country_code(parent.country)[0]


def _band(edge: OwnershipEdge) -> str:
    """A link's label: "25-50% shares", "60% voting rights", or "significant control"."""
    kind = edge.kind.replace("_", " ")
    if edge.min_pct is None or edge.max_pct is None:
        return kind
    if edge.min_pct == edge.max_pct:
        return f"{edge.min_pct:g}% {kind}"
    return f"{edge.min_pct:g}-{edge.max_pct:g}% {kind}"


def _cited(known: set[str], evidence_id: str) -> list[str]:
    return [evidence_id] if evidence_id in known else []
