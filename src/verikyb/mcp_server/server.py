"""The VeriKYB MCP server: ten read-only KYB data tools.

The pipeline's agents reach every registry, list and policy through these tools, and so can any
MCP client, such as Claude Desktop (docs/mcp.md). No tool can change, approve or submit a request:
none takes a request ID, and none writes anywhere.
"""

import asyncio
import functools
import re
from collections.abc import Awaitable, Callable
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from verikyb.finance.provider import CompaniesHouseFinancials, EdgarFinancials
from verikyb.graph.nx_store import NxOwnershipGraph
from verikyb.graph.ownership import OwnershipAnalysis, analyse, build_ownership_graph
from verikyb.mcp_server.schemas import FcaFirmDetails, GleifParents, OfficerRecord, ScreeningResult
from verikyb.models import FinancialYear, PartyKind
from verikyb.rag.retriever import PolicyHit, PolicySearchUnavailableError
from verikyb.services import Services
from verikyb.sources.fca import FcaSearchHit
from verikyb.sources.http import SourceUnavailableError
from verikyb.sources.registry import RegistryCompany, RegistryOwner

INSTRUCTIONS = "Read-only Know-Your-Business data: UK FCA register, Companies House, a mock India registry, GLEIF, SEC EDGAR financials, sanctions and PEP lists, and the policy corpus."
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
# A UK company number (8 characters, optionally with a 2-letter prefix such as SC) or an Indian CIN.
_REGISTRATION_NUMBER = re.compile(r"[A-Z]{0,2}\d{6,8}|[LU]\d{5}[A-Z]{2}\d{4}[A-Z]{3}\d{6}")
# Failures a client can act on: a source that did not answer, something not found, a bad argument.
_EXPECTED_FAILURES = (SourceUnavailableError, PolicySearchUnavailableError, LookupError, ValueError)


def create_server(services: Services) -> MCPServer:
    server = MCPServer("verikyb", instructions=INSTRUCTIONS, log_level="WARNING")
    tool = _read_only_tool(server)

    @tool
    async def search_fca_firm(name: str) -> list[FcaSearchHit]:
        """Search the FCA Financial Services Register for firms by name."""
        return await services.fca.search_firms(name)

    @tool
    async def get_fca_firm(frn: str) -> FcaFirmDetails | None:
        """An FCA-registered firm's details and permissions, by Firm Reference Number."""
        firm = await services.fca.firm(frn)
        return FcaFirmDetails(firm=firm, permissions=await services.fca.permissions(frn)) if firm else None

    @tool
    async def lookup_company(query: str, jurisdiction: str = "GB") -> list[RegistryCompany]:
        """Find companies by registration number (exact) or by name, in GB or IN."""
        registry = services.registry(jurisdiction)
        number = query.strip().upper()
        if _REGISTRATION_NUMBER.fullmatch(number):
            company = await registry.company(number)
            return [company] if company else []
        return await registry.search(query)

    @tool
    async def get_officers(company_number: str, jurisdiction: str = "GB") -> list[OfficerRecord]:
        """Current officers, each with the other companies they serve (UK only)."""
        records = []
        for officer in await services.registry(jurisdiction).officers(company_number):
            if officer.resigned_on:
                continue
            others = []
            if jurisdiction == "GB" and officer.officer_id:
                appointments = await services.companies_house.officer_appointments(officer.officer_id)
                others = [a for a in appointments if a.company_number != company_number]
            records.append(OfficerRecord(officer=officer, other_appointments=others))
        return records

    @tool
    async def get_psc(company_number: str, jurisdiction: str = "GB") -> list[RegistryOwner]:
        """Persons with significant control (UK) or shareholders (IN), with disclosed shares."""
        return await services.registry(jurisdiction).owners(company_number)

    @tool
    async def gleif_parents(company_number: str) -> GleifParents:
        """The company's LEI record and its direct and ultimate parents reported to GLEIF."""
        records = await services.gleif.by_registration_number(company_number)
        if not records:
            return GleifParents(record=None, direct_parent=None, ultimate_parent=None)
        lei = records[0].lei
        return GleifParents(record=records[0], direct_parent=await services.gleif.direct_parent(lei), ultimate_parent=await services.gleif.ultimate_parent(lei))

    @tool
    async def get_financials(entity_id: str, source: Literal["companies_house", "edgar"]) -> list[FinancialYear]:
        """Up to five years of financials: a UK company number, or a US-listed company's CIK."""
        if source == "edgar":
            return await EdgarFinancials(services.edgar).financial_years(entity_id)
        return await CompaniesHouseFinancials(services.companies_house).financial_years(entity_id)

    @tool
    async def screen_name(name: str, kind: PartyKind) -> ScreeningResult:
        """Sanctions and PEP list entries whose name or alias resembles this name, and which lists
        were searched; a list named in lists_missing was not checked."""
        limits = services.thresholds.screening
        candidates = await asyncio.to_thread(lambda: services.sanctions.search(name, kind, limits.candidate_score, limits.max_candidates))
        searched, missing = services.sanctions_coverage
        return ScreeningResult(candidates=candidates, lists_searched=list(searched), lists_missing=list(missing))

    @tool
    async def ownership_paths(company_number: str, jurisdiction: str = "GB") -> OwnershipAnalysis:
        """Who owns the company, through every chain: effective ownership, beneficial owners,
        cycles, and companies whose owners could not be traced."""
        registry = services.registry(jurisdiction)
        graph = NxOwnershipGraph()
        customer_id = await build_ownership_graph(registry, company_number, graph, services.thresholds.ownership.max_depth)
        return analyse(graph, customer_id, services.thresholds.beneficial_ownership[jurisdiction].more_than_pct)

    @tool
    async def search_policy(query: str, jurisdiction: str, limit: int = 3, document_id: str | None = None) -> list[PolicyHit]:
        """Policy passages (internal policy, FATF, RBI, and the documents admins uploaded to the
        library) on the query, for one jurisdiction; only from one document when document_id is
        given."""
        return await services.policy.search(query, jurisdiction, limit, document_id)

    return server


def _read_only_tool[F: Callable[..., Awaitable[object]]](server: MCPServer) -> Callable[[F], F]:
    """Registers a read-only tool whose expected failures reach the client as a clear tool error."""

    def register(function: F) -> F:
        @functools.wraps(function)
        async def tool(*args: object, **kwargs: object) -> object:
            try:
                return await function(*args, **kwargs)
            except _EXPECTED_FAILURES as error:
                raise ToolError(str(error)) from error

        server.tool(annotations=READ_ONLY)(tool)
        return function

    return register
