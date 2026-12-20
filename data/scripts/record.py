"""Record the real demo firms (config/demo_set.yaml) from the live APIs into data/fixtures, for the
tests and the demo to replay (`make record`). GLEIF needs no key; SEC EDGAR, Companies House and
the FCA register are recorded only when their credentials are set, and each one skipped says why.
A firm a source cannot answer for is reported and the run exits 1, after recording the rest."""

import asyncio
import sys
from collections.abc import Callable
from pathlib import Path

from verikyb.agents.nodes.entity_resolver import fca_candidates
from verikyb.config import RealFirm, Thresholds, load_demo_set, load_thresholds
from verikyb.finance.provider import CompaniesHouseFinancials, EdgarFinancials
from verikyb.graph.nx_store import NxOwnershipGraph
from verikyb.graph.ownership import build_ownership_graph
from verikyb.settings import Settings, SourceMode
from verikyb.sources.companies_house import CompaniesHouseClient
from verikyb.sources.edgar import EdgarClient
from verikyb.sources.fca import FcaClient, FirmResource
from verikyb.sources.gleif import GleifClient
from verikyb.sources.http import SourceClient, SourceUnavailableError

CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"


def connect[T: SourceClient](build: Callable[[Settings], T], settings: Settings) -> T | None:
    """The client, or None without its credentials (the constructor names what is missing)."""
    try:
        return build(settings)
    except ValueError as exc:
        print(f"skipped  {exc}")
        return None


async def record() -> int:
    settings = Settings(sources=SourceMode.LIVE, cache_ttl_hours=0)  # 0: always call the API
    gleif = GleifClient(settings)
    edgar = connect(EdgarClient, settings)
    registry = connect(CompaniesHouseClient, settings)
    fca = connect(FcaClient, settings)
    thresholds = load_thresholds(CONFIG_DIR)
    failed = 0
    try:
        for firm in load_demo_set(CONFIG_DIR).real_firms:
            try:
                await _gleif(gleif, firm)
                if edgar and firm.us_parent_cik:
                    await edgar.company(firm.us_parent_cik)
                    await EdgarFinancials(edgar).financial_years(firm.us_parent_cik)
                name = firm.name
                if registry:
                    name = await _companies_house(registry, firm, thresholds)
                if fca:
                    await _fca(fca, name, thresholds)
            except SourceUnavailableError as exc:
                print(f"FAILED   {firm.name}: {exc}", file=sys.stderr)
                failed += 1
                continue
            print(f"ok       {firm.name}")
    finally:
        for client in (gleif, edgar, registry, fca):
            if client:
                await client.aclose()
    print(f"recorded into {settings.fixtures_dir}")
    return 1 if failed else 0


async def _gleif(gleif: GleifClient, firm: RealFirm) -> None:
    for record in await gleif.by_registration_number(firm.company_number):
        await gleif.record(record.lei)
        await gleif.direct_parent(record.lei)
        await gleif.ultimate_parent(record.lei)


async def _companies_house(registry: CompaniesHouseClient, firm: RealFirm, thresholds: Thresholds) -> str:
    """Everything the pipeline asks Companies House about the firm, the ownership chain walked as
    the `ownership_paths` tool walks it; returns the name the register gives the firm."""
    number = firm.company_number
    await registry.search(firm.name)
    company = await registry.company(number)
    if company is None:
        raise SourceUnavailableError(f"Companies House has no company {number}: check config/demo_set.yaml")
    await build_ownership_graph(registry, number, NxOwnershipGraph(), thresholds.ownership.max_depth)
    await registry.outstanding_charges(number)
    await registry.insolvency_cases(number)
    for officer in await registry.officers(number):
        if officer.officer_id and officer.resigned_on is None:
            await registry.officer_appointments(officer.officer_id)
    await CompaniesHouseFinancials(registry).financial_years(number)
    return company.name


async def _fca(fca: FcaClient, name: str, thresholds: Thresholds) -> None:
    """The search the pipeline makes, by the registered name, and the record of every firm it would
    read from the answer: one company can be listed under several FRNs, and the pipeline chooses
    among them by their records."""
    candidates = fca_candidates(await fca.search_firms(name), name, thresholds.entity_matching.auto_accept)
    if not candidates:
        print(f"         FCA: no firm named like {name}")
    for hit in candidates:
        await fca.firm(hit.frn)
        await fca.permissions(hit.frn)
        for resource in FirmResource:
            await fca.firm_rows(hit.frn, resource)


if __name__ == "__main__":
    sys.exit(asyncio.run(record()))
