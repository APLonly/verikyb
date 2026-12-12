"""Ownership maths: ranges multiply along a chain and add across chains, cycles are found, and a
company whose owners could not be traced says why."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from verikyb.graph.nx_store import NxOwnershipGraph
from verikyb.graph.ownership import OwnershipAnalysis, Party, analyse, build_ownership_graph
from verikyb.models import Address, OwnershipEdge, OwnershipKind, PartyKind, Source
from verikyb.settings import Settings, SourceMode
from verikyb.sources.companies_house import CompaniesHouseClient
from verikyb.sources.http import SourceUnavailableError
from verikyb.sources.registry import RegistryCompany, RegistryOwner

FIXTURES = Path(__file__).resolve().parents[2] / "data" / "fixtures"
CUSTOMER = "company:GB:00000001"


@pytest.fixture
async def companies_house() -> AsyncIterator[CompaniesHouseClient]:
    client = CompaniesHouseClient(Settings(sources=SourceMode.REPLAY, fixtures_dir=FIXTURES))
    yield client
    await client.aclose()


async def _analyse_synthetic(registry: CompaniesHouseClient, company_number: str) -> OwnershipAnalysis:
    graph = NxOwnershipGraph()
    customer_id = await build_ownership_graph(registry, company_number, graph, max_depth=6)
    return analyse(graph, customer_id, threshold_pct=25)


@pytest.mark.anyio
async def test_effective_ownership_follows_every_chain(companies_house: CompaniesHouseClient) -> None:
    """Larkfield is owned three layers up: the expected outcome in ground_truth.json."""
    larkfield = await _analyse_synthetic(companies_house, "99000101")

    holdings = {h.name: (h.min_pct, h.max_pct, h.status) for h in larkfield.holdings}
    assert holdings == {
        "Eleanor Marsh": (28.125, 75.0, "ubo"),  # 75-100% x 75-100% x 50-75%
        "Tomas Varga": (14.0625, 50.0, "possible_ubo"),  # the band straddles 25%
    }
    assert larkfield.depth == 3
    assert larkfield.cycles == []
    assert larkfield.untraced == []
    assert len(larkfield.shared_addresses) == 1  # Larkfield Ventures and Holdings: 12 Harbour Walk
    edge = next(e for e in larkfield.edges if e.owned_id == "company:GB:99000101")
    assert edge.evidence_ids == ["companies_house:99000101:owners"]


@pytest.mark.anyio
async def test_circular_ownership_is_a_cycle_not_a_loop(companies_house: CompaniesHouseClient) -> None:
    """Quillon owns itself through two other companies."""
    quillon = await _analyse_synthetic(companies_house, "99000102")

    assert [[name.casefold() for name in cycle] for cycle in quillon.cycles] == [["quillon trade finance ltd", "pellmont ltd", "quillon group ltd"]]
    statuses = {h.name: h.status for h in quillon.holdings}
    assert statuses == {
        "Priya Raman": "ubo",  # a 25-50% band means more than 25%
        "Gideon Ashworth": "possible_ubo",  # holds through the circular chain
    }
    assert next(h for h in quillon.holdings if h.name == "Gideon Ashworth").through_cycle


# The arithmetic, on graphs built by hand.


def _graph(*edges: tuple[str, str, float | None, float | None]) -> NxOwnershipGraph:
    """Edges as (owner, owned, min %, max %); a name starting with a capital is a person."""
    graph = NxOwnershipGraph()
    for owner, owned, low, high in edges:
        for name in (owner, owned):
            kind = PartyKind.PERSON if name[0].isupper() else PartyKind.ENTITY
            graph.add_party(Party(party_id=_id(name), name=name, kind=kind))
        graph.add_edge(
            OwnershipEdge(
                owner_id=_id(owner),
                owner_kind=PartyKind.PERSON if owner[0].isupper() else PartyKind.ENTITY,
                owned_id=_id(owned),
                kind=OwnershipKind.SHARES if low is not None else OwnershipKind.SIGNIFICANT_CONTROL,
                min_pct=low,
                max_pct=high,
                evidence_ids=[f"test:{owned}:owners"],
            )
        )
    return graph


def _id(name: str) -> str:
    return CUSTOMER if name == "customer" else f"party:{name}"


def _holdings(graph: NxOwnershipGraph, threshold: float = 25) -> dict[str, tuple[float, float, str]]:
    return {h.name: (h.min_pct, h.max_pct, h.status) for h in analyse(graph, CUSTOMER, threshold).holdings}


@pytest.mark.parametrize(
    ("low", "high", "status"),
    [
        (25, 25, "below_threshold"),  # exactly 25% is not MORE than 25%
        (25.01, 25.01, "ubo"),
        (25, 50, "ubo"),  # a band's lower bound already means "more than 25%"
        (10, 25, "below_threshold"),  # the most it can be is 25%: still not more than 25%
        (10, 30, "possible_ubo"),  # straddles the threshold
    ],
)
def test_more_than_the_threshold_means_strictly_more(low: float, high: float, status: str) -> None:
    assert _holdings(_graph(("Ann", "customer", low, high)))["Ann"][2] == status


def test_an_exact_product_at_the_threshold_is_not_above_it() -> None:
    """0.5 x 0.5 is 25% exactly; floating point must not turn it into 25.000000000000004%."""
    graph = _graph(("Ann", "holdco", 50, 50), ("holdco", "customer", 50, 50))

    assert _holdings(graph)["Ann"] == (25.0, 25.0, "below_threshold")


def test_shares_multiply_along_a_chain_and_add_across_chains() -> None:
    graph = _graph(
        ("Ann", "a", 60, 60),
        ("a", "customer", 50, 50),  # 30% through a
        ("Ann", "b", 20, 20),
        ("b", "customer", 50, 50),  # 10% through b
    )

    analysis = analyse(graph, CUSTOMER, 25)
    ann = next(h for h in analysis.holdings if h.name == "Ann")
    assert (ann.min_pct, ann.max_pct, ann.status, ann.exact) == (40.0, 40.0, "ubo", True)
    assert sorted(ann.paths) == [["Ann", "a", "customer"], ["Ann", "b", "customer"]]
    assert ann.layers == 2


def test_overlapping_bands_never_add_up_past_100_percent() -> None:
    graph = _graph(("Ann", "customer", 75, 100), ("Ann", "a", 75, 100), ("a", "customer", 75, 100))

    assert _holdings(graph)["Ann"][1] == 100.0


def test_control_without_a_share_needs_review() -> None:
    graph = _graph(("Ann", "customer", None, None))

    holding = analyse(graph, CUSTOMER, 25).holdings[0]
    assert (holding.min_pct, holding.max_pct, holding.status, holding.control_only) == (0.0, 0.0, "possible_ubo", True)


def test_only_people_and_companies_at_the_top_are_holders() -> None:
    graph = _graph(("Ann", "holdco", 100, 100), ("holdco", "customer", 100, 100), ("topco", "customer", 10, 10))

    assert set(_holdings(graph)) == {"Ann", "topco"}  # holdco is owned by Ann, so it is a layer


def test_a_small_holding_through_a_cycle_is_never_cleared() -> None:
    """Shares that feed back on themselves can make a holding bigger than its simple paths show."""
    graph = _graph(("Ann", "a", 10, 10), ("a", "customer", 50, 50), ("customer", "a", 30, 30))

    analysis = analyse(graph, CUSTOMER, 25)
    assert analysis.cycles == [["customer", "a"]]
    assert _holdings(graph)["Ann"] == (5.0, 5.0, "possible_ubo")


def test_a_customer_with_no_owners_has_no_holdings() -> None:
    graph = NxOwnershipGraph()
    graph.add_party(Party(party_id=CUSTOMER, name="customer", kind=PartyKind.ENTITY))

    analysis = analyse(graph, CUSTOMER, 25)
    assert (analysis.holdings, analysis.depth, analysis.cycles) == ([], 0, [])


def test_a_party_seen_twice_keeps_what_both_records_know() -> None:
    graph = NxOwnershipGraph()
    graph.add_party(Party(party_id="company:GB:1", name="Holdco Ltd", kind=PartyKind.ENTITY, country="England"))
    graph.add_party(Party(party_id="company:GB:1", name="HOLDCO LIMITED", kind=PartyKind.ENTITY, address="1 Main Street, AB1 2CD"))
    graph.add_party(Party(party_id="company:GB:1", name="Holdco Ltd", kind=PartyKind.ENTITY, owners_untraced="why"))

    (party,) = graph.parties()
    assert (party.name, party.country, party.address, party.owners_untraced) == ("Holdco Ltd", "England", "1 Main Street, AB1 2CD", "why")


# Where the walk stops, and why.


class FakeRegistry:
    jurisdiction = "GB"
    source = Source.COMPANIES_HOUSE

    def __init__(self, companies: dict[str, str], owners: dict[str, list[RegistryOwner]], unavailable: frozenset[str] = frozenset()) -> None:
        self._companies, self._owners, self._unavailable = companies, owners, unavailable

    async def company(self, number: str) -> RegistryCompany | None:
        if number in self._unavailable:
            raise SourceUnavailableError(f"no recorded response for {number}")
        name = self._companies.get(number)
        address = Address(lines=["1 Main Street"], postal_code="AB1 2CD", country="GB")
        return RegistryCompany(number=number, name=name, jurisdiction="GB", status="active", address=address) if name else None

    async def owners(self, number: str) -> list[RegistryOwner]:
        if f"owners:{number}" in self._unavailable:
            raise SourceUnavailableError(f"no recorded owners for {number}")
        return self._owners.get(number, [])

    async def search(self, name: str) -> list[RegistryCompany]:
        return []

    async def officers(self, number: str) -> list[object]:
        return []


def company_owner(name: str, number: str | None, pct: float = 100) -> RegistryOwner:
    return RegistryOwner(name=name, kind=PartyKind.ENTITY, min_pct=pct, max_pct=pct, registration_number=number)


async def _walk(registry: FakeRegistry, max_depth: int = 6) -> OwnershipAnalysis:
    graph = NxOwnershipGraph()
    customer_id = await build_ownership_graph(registry, "00000001", graph, max_depth)  # type: ignore[arg-type]
    return analyse(graph, customer_id, 25)


@pytest.mark.anyio
async def test_owners_that_could_not_be_traced_say_why() -> None:
    registry = FakeRegistry(
        companies={"00000001": "Customer Ltd", "00000002": "Other Name Ltd", "00000005": "Parent Ltd"},
        owners={
            "00000001": [
                company_owner("Offshore Holdings SA", None, 20),  # foreign: no UK number
                company_owner("Gone Ltd", "00000003", 20),  # not in the registry
                company_owner("Holdco Ltd", "00000002", 20),  # the number belongs to another company
                company_owner("Flaky Ltd", "00000004", 20),  # the lookup failed
                company_owner("Parent Ltd", "00000005", 20),  # found, but its owners are not
            ]
        },
        unavailable=frozenset({"00000004", "owners:00000005"}),
    )

    analysis = await _walk(registry)

    assert analysis.untraced == [
        "Flaky Ltd: registry lookup failed (no recorded response for 00000004)",
        "Gone Ltd: not found in the GB registry",
        "Holdco Ltd: the GB registry's 00000002 is Other Name Ltd, not this company",
        "Offshore Holdings SA: no registration number disclosed",
        "Parent Ltd: owners unavailable (no recorded owners for 00000005)",
    ]
    assert {h.name for h in analysis.holdings} == {"Offshore Holdings SA", "Gone Ltd", "Holdco Ltd", "Flaky Ltd", "Parent Ltd"}


@pytest.mark.anyio
async def test_the_walk_stops_at_the_depth_limit_and_says_so() -> None:
    chain = {f"0000000{n}": [company_owner(f"Layer {n + 1} Ltd", f"0000000{n + 1}")] for n in range(1, 6)}
    names = {"00000001": "Customer Ltd"} | {f"0000000{n}": f"Layer {n} Ltd" for n in range(2, 7)}

    analysis = await _walk(FakeRegistry(names, chain), max_depth=3)

    assert analysis.depth == 3
    assert analysis.untraced == ["Layer 4 Ltd: more than 3 layers above the customer"]


@pytest.mark.anyio
async def test_ceased_owners_are_left_out() -> None:
    ceased = RegistryOwner(name="Former Owner", kind=PartyKind.PERSON, min_pct=75, max_pct=100, ceased_on="2024-01-01")

    analysis = await _walk(FakeRegistry({"00000001": "Customer Ltd"}, {"00000001": [ceased]}))

    assert analysis.holdings == []


@pytest.mark.anyio
async def test_a_customer_that_cannot_be_found_or_traced_is_an_error_not_a_clean_result() -> None:
    with pytest.raises(LookupError, match="00000001 is not in the GB registry"):
        await _walk(FakeRegistry({}, {}))
    with pytest.raises(SourceUnavailableError):
        await _walk(FakeRegistry({"00000001": "Customer Ltd"}, {}, unavailable=frozenset({"owners:00000001"})))
