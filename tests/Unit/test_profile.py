"""The Profile tab's hierarchy: the ownership graph and GLEIF's parents joined without drawing a
company twice or merging two that only share a name, every node and officer citing evidence the
case holds."""

from datetime import date

from verikyb.graph.ownership import Party
from verikyb.graph.profile import profile
from verikyb.mcp_server.schemas import GleifParents, OfficerRecord
from verikyb.models import OwnershipKind, PartyKind
from verikyb.sources.gleif import LeiRecord
from verikyb.sources.registry import RegistryOfficer

from .test_concentration import OWNERS, _edge, case


def _parent(name: str, country: str = "GB", registered_as: str | None = None, lei: str = "SYNT00TEST000000TEST") -> LeiRecord:
    return LeiRecord(lei=lei, legal_name=name, country=country, registered_as=registered_as, entity_status="ACTIVE", registration_status="ISSUED")


def test_the_hierarchy_has_the_customer_its_owners_and_their_links_with_sources() -> None:
    result = profile(case("KYB-01"))

    assert [(n.id, n.kind, n.label) for n in result.nodes] == [("customer", "customer", "Larkfield Ventures Ltd"), ("em", "person", "Eleanor Marsh"), ("tv", "person", "Tomas Varga"), ("gx", "person", "Gideon Ashworth")]
    assert result.nodes[0].evidence_ids == ["companies_house:1:profile"]  # the registry profile, as the case holds it
    assert all(n.evidence_ids == [OWNERS] for n in result.nodes[1:])
    assert [(k.owner, k.label) for k in result.links] == [("tv", "25-50% shares"), ("em", "50-75% shares"), ("gx", "significant control")]


def test_a_gleif_parent_already_in_the_ownership_graph_is_one_node() -> None:
    mine = case("KYB-01", edges=[_edge("hold", band=(75, 100))])
    assert mine.ownership is not None
    parties = [mine.ownership.parties[0], Party(party_id="hold", name="LARKFIELD HOLDINGS LIMITED", kind=PartyKind.ENTITY, country="England")]
    mine = mine.model_copy(update={"ownership": mine.ownership.model_copy(update={"parties": parties}), "gleif": GleifParents(record=None, direct_parent=_parent("Larkfield Holdings Ltd"), ultimate_parent=_parent("Larkfield Holdings Ltd"))})

    result = profile(mine)

    assert [n.id for n in result.nodes] == ["customer", "hold"]
    assert [(k.owner, k.owned, k.label) for k in result.links] == [("hold", "customer", "75-100% shares")]  # the GLEIF link is the same one


def test_a_company_that_only_shares_a_name_is_not_merged() -> None:
    mine = case("KYB-01", edges=[_edge("hold", band=(75, 100))])
    assert mine.ownership is not None
    parties = [mine.ownership.parties[0], Party(party_id="hold", name="Larkfield Holdings Ltd", kind=PartyKind.ENTITY, country="Jersey")]
    mine = mine.model_copy(update={"ownership": mine.ownership.model_copy(update={"parties": parties}), "gleif": GleifParents(record=None, direct_parent=None, ultimate_parent=_parent("Larkfield Holdings Ltd", country="GB"))})

    result = profile(mine)

    assert [n.id for n in result.nodes] == ["customer", "hold", "lei:SYNT00TEST000000TEST"]
    assert ("lei:SYNT00TEST000000TEST", "customer", "ultimate parent (GLEIF)") in [(k.owner, k.owned, k.label) for k in result.links]


def test_the_same_registration_number_is_the_same_company_whatever_its_name() -> None:
    mine = case("KYB-01", edges=[_edge("hold", band=(75, 100))])
    assert mine.ownership is not None
    parties = [mine.ownership.parties[0], Party(party_id="hold", name="LVH Ltd", kind=PartyKind.ENTITY, registration_number="09876543")]
    mine = mine.model_copy(update={"ownership": mine.ownership.model_copy(update={"parties": parties}), "gleif": GleifParents(record=None, direct_parent=_parent("Larkfield Ventures Holdings Limited", registered_as="09876543"), ultimate_parent=None)})

    assert [n.id for n in profile(mine).nodes] == ["customer", "hold"]


def test_a_parent_chain_links_each_parent_to_its_child() -> None:
    mine = case("KYB-01", edges=[]).model_copy(update={"gleif": GleifParents(record=None, direct_parent=_parent("Larkfield Holdings Ltd", lei="SYNT00DIRECT0000TEST"), ultimate_parent=_parent("Larkfield Group PLC", lei="SYNT00ULTIMATE00TEST"))})

    links = [(k.owner, k.owned, k.label) for k in profile(mine).links]

    assert links == [("lei:SYNT00DIRECT0000TEST", "customer", "direct parent (GLEIF)"), ("lei:SYNT00ULTIMATE00TEST", "lei:SYNT00DIRECT0000TEST", "ultimate parent (GLEIF)")]


def test_officers_keep_the_registrys_role_and_cite_only_evidence_the_case_holds() -> None:
    officers = [
        RegistryOfficer(name="ASH, Priya", role="secretary", resigned_on=date(2021, 5, 1)),
        RegistryOfficer(name="MARSH, Eleanor", role="llp-designated-member", officer_id="OF1", birth_year=1971, birth_month=4, appointed_on=date(2019, 3, 2)),
    ]
    mine = case("KYB-01", officers=officers)

    result = profile(mine)

    assert [(o.name, o.role, o.born, o.appointed_on, o.resigned_on) for o in result.officers] == [("Eleanor Marsh", "llp designated member", "1971-04", "2019-03-02", None), ("Priya Ash", "secretary", None, None, "2021-05-01")]
    assert all(o.evidence_ids == ["companies_house:1:officers"] for o in result.officers)  # no appointments record in the case, so none cited


def test_officer_records_not_in_the_case_are_not_cited() -> None:
    mine = case("KYB-01", officers=[RegistryOfficer(name="MARSH, Eleanor", role="director")])
    mine = mine.model_copy(update={"evidence": [e for e in mine.evidence if not e.evidence_id.endswith(":officers")], "officers": [OfficerRecord(officer=RegistryOfficer(name="MARSH, Eleanor", role="director"))]})

    assert profile(mine).officers[0].evidence_ids == []


def test_no_registry_record_is_an_empty_profile() -> None:
    result = profile(case("KYB-01").model_copy(update={"registry": None}))

    assert (result.nodes, result.links, result.officers) == ([], [], [])


def test_link_labels_say_the_band_or_the_kind() -> None:
    mine = case("KYB-01", edges=[_edge("em", band=(60, 60)), _edge("tv", OwnershipKind.VOTING_RIGHTS, band=(25, 50))])

    assert [k.label for k in profile(mine).links] == ["60% shares", "25-50% voting rights"]
