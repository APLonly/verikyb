"""Which FCA register record speaks for a company. The register can list one company under several
FRNs with the same name (authorised for one activity, registered for another, an appointed
representative of someone else): the record must name this company, and of those the strongest
status wins, the others named beside it. A record naming another company is never taken."""

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import TypeAdapter

from verikyb.agents.nodes.entity_resolver import FCA_CANDIDATES, _fca, fca_candidates
from verikyb.agents.tools import ToolUnavailableError
from verikyb.mcp_server.schemas import FcaFirmDetails, Tool
from verikyb.sources.fca import FcaFirm, FcaSearchHit, standing
from verikyb.sources.registry import RegistryCompany

NUMBER = "14741686"
COMPANY = RegistryCompany(jurisdiction="GB", number=NUMBER, name="PAYPAL UK LTD", status="active")


def hit(frn: str, status: str, name: str = "PayPal UK Ltd") -> FcaSearchHit:
    return FcaSearchHit(frn=frn, name=name, status=status)


def record(frn: str, status: str, number: str | None = NUMBER) -> FcaFirmDetails:
    return FcaFirmDetails(firm=FcaFirm(frn=frn, name="PayPal UK Ltd", status=status, status_effective_date="31/10/2023", companies_house_number=number), permissions=[f"permission of {frn}"])


class Register:
    """The two FCA tools, answering from the given search hits and records; `failing` FRNs raise."""

    def __init__(self, hits: list[FcaSearchHit], records: dict[str, FcaFirmDetails | None], failing: frozenset[str] = frozenset()) -> None:
        self.hits, self.records, self.failing, self.read = hits, records, failing, list[str]()

    async def call(self, tool: Tool, arguments: dict[str, Any], returns: TypeAdapter[Any]) -> Any:
        if tool is Tool.SEARCH_FCA_FIRM:
            return self.hits
        assert tool is Tool.GET_FCA_FIRM
        frn = arguments["frn"]
        self.read.append(frn)
        if frn in self.failing:
            raise ToolUnavailableError(f"no recorded response for firm {frn}")
        return self.records[frn]


async def choose(register: Register) -> tuple[FcaFirmDetails | None, list[str], list[str]]:
    deps = SimpleNamespace(tools=register, thresholds=SimpleNamespace(entity_matching=SimpleNamespace(auto_accept=0.9)))
    details, found, unavailable = await _fca(COMPANY, "KYB-01", deps)  # type: ignore[arg-type]
    return details, [item.excerpt for item in found], unavailable


def test_statuses_rank_authorised_registered_other_representative_ended() -> None:
    ranked = ["Authorised", "Registered", "EEA Authorised", "Appointed representative - introducer", "No longer authorised"]
    assert sorted(reversed(ranked), key=standing) == ranked
    assert standing(" authorised ") == standing("Authorised")
    assert standing("Cancelled") == standing("No longer registered") == 4


def test_candidates_are_the_close_names_closest_first_then_the_strongest_status() -> None:
    hits = [hit("1", "Registered"), hit("2", "No longer authorised", "PayPal (Europe) Ltd"), hit("3", "Authorised"), hit("4", "Registered", "Paypal UK Ltd")]
    assert [h.frn for h in fca_candidates(hits, "PAYPAL UK LTD", 0.9)] == ["3", "1", "4"]


def test_no_more_candidates_than_the_limit_are_read() -> None:
    hits = [hit(str(n), "Registered") for n in range(FCA_CANDIDATES + 2)]
    assert len(fca_candidates(hits, "PAYPAL UK LTD", 0.9)) == FCA_CANDIDATES


@pytest.mark.anyio
async def test_the_authorised_record_speaks_for_the_company_and_the_others_are_named() -> None:
    register = Register([hit("994790", "Registered"), hit("996405", "Authorised"), hit("1000741", "Registered")], {"994790": record("994790", "Registered"), "996405": record("996405", "Authorised"), "1000741": record("1000741", "Registered")})

    details, found, unavailable = await choose(register)

    assert details is not None
    assert details.firm.frn == "996405"
    assert found[0] == "PayPal UK Ltd, FRN 996405: Authorised since 31/10/2023; Companies House number 14741686; also on the register as FRN 994790 (Registered), FRN 1000741 (Registered)"
    assert found[1] == "permission of 996405"
    assert unavailable == []


@pytest.mark.anyio
async def test_a_record_that_names_another_company_is_never_taken_however_strong() -> None:
    register = Register([hit("1", "Authorised"), hit("2", "Registered")], {"1": record("1", "Authorised", number="00000001"), "2": record("2", "Registered")})

    details, found, _ = await choose(register)

    assert details is not None
    assert details.firm.frn == "2"
    assert "also on the register" not in found[0]  # the other company's record is not this one's


@pytest.mark.anyio
async def test_a_record_naming_the_company_beats_one_that_names_none() -> None:
    register = Register([hit("1", "Authorised"), hit("2", "Registered")], {"1": record("1", "Authorised", number=None), "2": record("2", "Registered")})

    details, found, _ = await choose(register)

    assert details is not None
    assert details.firm.frn == "2"
    assert "Companies House number 14741686" in found[0]


@pytest.mark.anyio
async def test_with_no_record_naming_a_company_one_linked_by_name_is_taken_and_says_so() -> None:
    register = Register([hit("1", "Registered")], {"1": record("1", "Registered", number=None)})

    details, found, _ = await choose(register)

    assert details is not None
    assert "linked by name only" in found[0]


@pytest.mark.anyio
@pytest.mark.parametrize(("hits", "records"), [([], {}), ([hit("1", "Authorised")], {"1": record("1", "Authorised", number="00000001")}), ([hit("1", "Authorised")], {"1": None})], ids=["nothing found", "another company", "record gone"])
async def test_no_record_for_the_company_is_a_fact_not_a_failure(hits: list[FcaSearchHit], records: dict[str, FcaFirmDetails | None]) -> None:
    details, found, unavailable = await choose(Register(hits, records))

    assert details is None
    assert found == ["No firm on the FCA register matches PAYPAL UK LTD (14741686)"]
    assert unavailable == []


@pytest.mark.anyio
async def test_a_record_that_cannot_be_read_leaves_the_register_unavailable_not_a_weaker_choice() -> None:
    register = Register([hit("1", "Authorised"), hit("2", "Registered")], {"2": record("2", "Registered")}, failing=frozenset({"1"}))

    details, found, unavailable = await choose(register)

    assert (details, found) == (None, [])
    assert unavailable == ["FCA register: no recorded response for firm 1"]


@pytest.mark.anyio
async def test_the_records_status_counts_not_the_search_results() -> None:
    register = Register([hit("1", "Authorised"), hit("2", "Registered")], {"1": record("1", "No longer authorised"), "2": record("2", "Registered")})

    details, found, _ = await choose(register)

    assert details is not None
    assert details.firm.frn == "2"
    assert found[0].endswith("also on the register as FRN 1 (No longer authorised)")
