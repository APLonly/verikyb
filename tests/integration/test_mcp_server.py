"""The MCP tool server, called the way the agents call it: through the in-process client, answering
from the recorded fixtures and the synthetic sanctions list."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from verikyb.agents.tools import Toolbox, ToolUnavailableError, open_toolbox
from verikyb.graph.ownership import OwnershipAnalysis
from verikyb.mcp_server.schemas import FcaFirmDetails, GleifParents, OfficerRecord, ScreeningResult, Tool
from verikyb.models import FinancialYear
from verikyb.rag.corpus import PolicyChunk
from verikyb.rag.retriever import PolicyHit
from verikyb.services import Services
from verikyb.settings import Settings, SourceMode
from verikyb.sources.fca import FcaSearchHit
from verikyb.sources.registry import RegistryCompany, RegistryOwner

ROOT = Path(__file__).resolve().parents[2]


class FakePolicySearch:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, int, str | None]] = []

    async def search(self, query: str, jurisdiction: str, limit: int = 3, document_id: str | None = None) -> list[PolicyHit]:
        self.calls.append((query, jurisdiction, limit, document_id))
        chunk = PolicyChunk(chunk_id="internal#POL-2.1", document_id="internal", title="Internal policy", jurisdictions=["GB", "IN"], text="Ownership structure: Circular ownership...")
        return [PolicyHit(chunk=chunk, score=5.0)]


@pytest.fixture
async def services(tmp_path: Path) -> AsyncIterator[Services]:
    settings = Settings(sources=SourceMode.REPLAY, config_dir=ROOT / "config", fixtures_dir=ROOT / "data" / "fixtures", sanctions_dir=tmp_path)  # no downloaded lists
    built = Services.from_settings(settings)
    built.policy_search = FakePolicySearch()
    yield built
    await built.aclose()


@pytest.fixture
async def toolbox(services: Services) -> AsyncIterator[Toolbox]:
    async with open_toolbox(services) as box:
        yield box


@pytest.mark.anyio
async def test_ten_tools_and_every_one_is_read_only(toolbox: Toolbox) -> None:
    tools = (await toolbox._client.list_tools()).tools

    assert {tool.name for tool in tools} == {str(tool) for tool in Tool}
    for tool in tools:
        assert tool.annotations is not None
        assert (tool.annotations.read_only_hint, tool.annotations.destructive_hint) == (True, False), tool.name
        assert tool.description, tool.name
        assert "request_id" not in tool.input_schema.get("properties", {}), tool.name  # none can touch a request


@pytest.mark.anyio
async def test_a_company_by_number_or_by_name(toolbox: Toolbox) -> None:
    companies = TypeAdapter(list[RegistryCompany])

    [by_number] = await toolbox.call(Tool.LOOKUP_COMPANY, {"query": " 99000103 "}, companies)
    by_name = await toolbox.call(Tool.LOOKUP_COMPANY, {"query": "Ardent Freight Services Ltd"}, companies)
    [indian] = await toolbox.call(Tool.LOOKUP_COMPANY, {"query": "u46201mh2016ptc990107", "jurisdiction": "IN"}, companies)

    assert by_number.name == "Ardent Freight Services Ltd"
    assert "99000103" in {company.number for company in by_name}
    assert indian.name == "Saraswati Agro Exports Private Limited"


@pytest.mark.anyio
async def test_officers_come_with_the_other_companies_they_serve(toolbox: Toolbox) -> None:
    """The Ardent scenario: its director also directs Tarnov Shipping Ltd."""
    officers = await toolbox.call(Tool.GET_OFFICERS, {"company_number": "99000103"}, TypeAdapter(list[OfficerRecord]))

    vondrel = next(record for record in officers if record.officer.name.startswith("VONDREL"))
    assert "99000203" in {appointment.company_number for appointment in vondrel.other_appointments}
    assert all(record.officer.resigned_on is None for record in officers)
    assert all(a.company_number != "99000103" for record in officers for a in record.other_appointments)


@pytest.mark.anyio
async def test_owners_parents_and_financials(toolbox: Toolbox) -> None:
    owners = await toolbox.call(Tool.GET_PSC, {"company_number": "99000103"}, TypeAdapter(list[RegistryOwner]))
    parents = await toolbox.call(Tool.GLEIF_PARENTS, {"company_number": "99000101"}, TypeAdapter(GleifParents))
    years = await toolbox.call(Tool.GET_FINANCIALS, {"entity_id": "99000105", "source": "companies_house"}, TypeAdapter(list[FinancialYear]))

    assert {(o.name, o.min_pct, o.max_pct) for o in owners} >= {("Kasimir Vondrel", 50, 75)}
    assert parents.record is not None
    assert parents.record.legal_name == "Larkfield Ventures Ltd"
    assert parents.direct_parent is not None
    assert years[0].revenue is None  # Calder & Finch files no turnover: missing, never 0


@pytest.mark.anyio
async def test_fca_firm_search_then_details(toolbox: Toolbox) -> None:
    hits = await toolbox.call(Tool.SEARCH_FCA_FIRM, {"name": "Hollin Bay Money Ltd"}, TypeAdapter(list[FcaSearchHit]))

    details = await toolbox.call(Tool.GET_FCA_FIRM, {"frn": hits[0].frn}, TypeAdapter(FcaFirmDetails | None))

    assert details is not None
    assert details.firm.frn == hits[0].frn


@pytest.mark.anyio
async def test_screening_says_which_lists_it_searched(toolbox: Toolbox) -> None:
    tarnov = await toolbox.call(Tool.SCREEN_NAME, {"name": "Tarnov Shipping Limited", "kind": "entity"}, TypeAdapter(ScreeningResult))
    clean = await toolbox.call(Tool.SCREEN_NAME, {"name": "Eleanor Marsh", "kind": "person"}, TypeAdapter(ScreeningResult))

    assert [c.entry.entry_id for c in tarnov.candidates] == ["SYN-0001"]
    assert clean.candidates == []
    assert clean.lists_searched == ["synthetic"]
    assert clean.lists_missing == ["ofac_sdn", "un_consolidated", "opensanctions_sanctions"]  # not downloaded here


@pytest.mark.anyio
async def test_ownership_is_computed_by_the_tool(toolbox: Toolbox) -> None:
    analysis = await toolbox.call(Tool.OWNERSHIP_PATHS, {"company_number": "99000101"}, TypeAdapter(OwnershipAnalysis))

    assert {h.name: h.status for h in analysis.holdings} == {"Eleanor Marsh": "ubo", "Tomas Varga": "possible_ubo"}
    assert analysis.threshold_pct == 25


@pytest.mark.anyio
async def test_policy_search_passes_the_document_limit(toolbox: Toolbox, services: Services) -> None:
    hits = await toolbox.call(Tool.SEARCH_POLICY, {"query": "circular ownership", "jurisdiction": "GB", "document_id": "internal"}, TypeAdapter(list[PolicyHit]))

    assert hits[0].chunk.chunk_id == "internal#POL-2.1"
    assert isinstance(services.policy_search, FakePolicySearch)
    assert services.policy_search.calls == [("circular ownership", "GB", 3, "internal")]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        (Tool.LOOKUP_COMPANY, {"query": "Acme", "jurisdiction": "US"}, "no registry adapter for jurisdiction US"),
        (Tool.GET_OFFICERS, {"company_number": "00000000"}, "no recorded response"),
        (Tool.OWNERSHIP_PATHS, {"company_number": "00000000"}, "no recorded response"),
        (Tool.SCREEN_NAME, {"name": "Иван Петров", "kind": "person"}, "cannot be screened"),
    ],
)
async def test_a_tool_that_cannot_answer_says_why(toolbox: Toolbox, tool: Tool, arguments: dict[str, str], message: str) -> None:
    with pytest.raises(ToolUnavailableError, match=message):
        await toolbox.call_raw(tool, arguments)


@pytest.mark.anyio
async def test_models_get_the_same_tool_schemas_as_any_mcp_client(toolbox: Toolbox) -> None:
    [screen] = await toolbox.llm_tools([Tool.SCREEN_NAME])

    assert screen["type"] == "function"
    assert screen["function"]["name"] == "screen_name"
    assert "Sanctions" in screen["function"]["description"]
    assert set(screen["function"]["parameters"]["required"]) == {"name", "kind"}


def test_the_docs_list_every_tool() -> None:
    docs = (ROOT / "docs" / "mcp.md").read_text(encoding="utf-8")

    assert all(f"`{tool}(" in docs for tool in Tool)
