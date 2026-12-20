"""The case file: evidence that accumulates, facts that cite it, and the case as LangGraph state
that survives a checkpoint, filled by nodes that reach data only through `Deps`."""

from collections.abc import AsyncIterator
from dataclasses import FrozenInstanceError
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import Engine

from verikyb.agents.deps import Deps, evidence
from verikyb.agents.tools import open_toolbox
from verikyb.audit.log import AuditLog
from verikyb.case import CaseState, merge_evidence, registry_source, search_key
from verikyb.config import load_high_risk_countries, load_questionnaire, load_thresholds
from verikyb.mcp_server.schemas import Tool
from verikyb.models import Customer, Figure, FinancialYear, KYBRequest, RiskCategory, RiskFlag, RiskLevel, Source
from verikyb.services import Services
from verikyb.settings import Settings, SourceMode
from verikyb.sources.registry import RegistryCompany

ROOT = Path(__file__).resolve().parents[2]
REQUEST = KYBRequest(request_id="KYB-01", customer_name="Ardent Freight Services Ltd", company_number="99000103", jurisdiction="GB", created_by="analyst-1", created_at=datetime(2026, 12, 1, tzinfo=UTC))


def flag(*evidence_ids: str) -> RiskFlag:
    return RiskFlag(flag_id="F-1", rule_id="R-3.2", category=RiskCategory.SCREENING, severity=RiskLevel.HIGH, title="Director shared with a sanctioned company", evidence_ids=list(evidence_ids), policy_citations=["internal#POL-3.2"])


# Evidence


def test_evidence_ids_are_stable_and_excerpts_short() -> None:
    record = evidence("KYB-01", Source.COMPANIES_HOUSE, "99000103:profile", "x" * 2000)

    assert record.evidence_id == "companies_house:99000103:profile"
    assert record.locator == "companies_house/99000103/profile"
    assert len(record.excerpt) == 500
    assert evidence("KYB-01", Source.COMPANIES_HOUSE, "99000103:profile", "again").evidence_id == record.evidence_id


def test_evidence_accumulates_and_the_first_record_of_an_id_is_kept() -> None:
    first = evidence("KYB-01", Source.COMPANIES_HOUSE, "99000103:profile", "first")
    again = evidence("KYB-01", Source.COMPANIES_HOUSE, "99000103:profile", "second")
    other = evidence("KYB-01", Source.SANCTIONS, "SYN-0001", "Tarnov Shipping Ltd")

    merged = merge_evidence([first], [again, other, other])

    assert [(e.evidence_id, e.excerpt) for e in merged] == [("companies_house:99000103:profile", "first"), ("sanctions:SYN-0001", "Tarnov Shipping Ltd")]


def test_search_keys_name_the_search() -> None:
    assert search_key("Calder & Finch Payments Ltd") == "search:calder-and-finch-payments"
    assert search_key("Иван Петров") != search_key("李明")  # never one empty key shared by all
    assert search_key("Иван Петров") == search_key(" Иван Петров ")


def test_each_jurisdiction_cites_its_own_registry() -> None:
    assert registry_source("GB") is Source.COMPANIES_HOUSE
    assert registry_source("IN") is Source.INDIA_REGISTRY
    with pytest.raises(ValueError, match="no registry for jurisdiction US"):
        registry_source("US")  # never quietly cited as India's


# Every fact cites evidence


def test_a_fact_without_evidence_cannot_be_recorded() -> None:
    with pytest.raises(ValidationError, match="evidence_ids"):
        flag()


def test_every_citation_in_the_case_is_found_wherever_it_is() -> None:
    figure = Figure(value=Decimal(1), source_element="uk-core:Equity", evidence_id="companies_house:99000103:T2025")
    customer = Customer(request_id="KYB-01", legal_name="Ardent Freight Services Ltd", jurisdiction="GB", is_synthetic=True, field_sources={"legal_name": ["companies_house:99000103:profile"]})
    case = CaseState(
        request=REQUEST,
        customer=customer,
        flags=[flag("sanctions:SYN-0001", "companies_house:99000103:officers")],
        financials=[FinancialYear(period_end=date(2025, 3, 31), currency="GBP", equity=figure)],
        evidence=[evidence("KYB-01", Source.COMPANIES_HOUSE, "99000103:profile", "Ardent"), evidence("KYB-01", Source.SANCTIONS, "SYN-0001", "Tarnov")],
    )

    assert case.cited_ids() == {"companies_house:99000103:profile", "sanctions:SYN-0001", "companies_house:99000103:officers", "companies_house:99000103:T2025"}
    assert case.unresolved_citations() == ["companies_house:99000103:T2025", "companies_house:99000103:officers"]


# The case as LangGraph state


def _graph(*nodes: Any) -> Any:
    builder = StateGraph(CaseState)
    previous = START
    for number, node in enumerate(nodes):
        builder.add_node(f"node_{number}", node)
        builder.add_edge(previous, f"node_{number}")
        previous = f"node_{number}"
    builder.add_edge(previous, END)
    return builder.compile(checkpointer=InMemorySaver())


@pytest.mark.anyio
async def test_nodes_add_to_evidence_and_unavailable_instead_of_replacing_them() -> None:
    def first(case: CaseState) -> dict[str, Any]:
        return {"evidence": [evidence("KYB-01", Source.FCA, "search:ardent", "no firm")], "unavailable": ["GLEIF: no recording"]}

    def second(case: CaseState) -> dict[str, Any]:
        return {"evidence": [evidence("KYB-01", Source.NEWS, "ardent", "headline")], "unavailable": ["news: rate limited"], "critic_notes": ["replaced, not added"]}

    graph = _graph(first, second)
    config = {"configurable": {"thread_id": "KYB-01"}}

    await graph.ainvoke(CaseState(request=REQUEST, critic_notes=["old"]), config)

    saved = CaseState.model_validate((await graph.aget_state(config)).values)  # back from the checkpoint
    assert [e.evidence_id for e in saved.evidence] == ["fca:search:ardent", "news:ardent"]
    assert saved.unavailable == ["GLEIF: no recording", "news: rate limited"]
    assert saved.critic_notes == ["replaced, not added"]
    assert saved.request == REQUEST


# Nodes reach data only through Deps


@pytest.fixture
async def deps(tmp_path: Path, db_engine: Engine) -> AsyncIterator[Deps]:
    settings = Settings(sources=SourceMode.REPLAY, config_dir=ROOT / "config", fixtures_dir=ROOT / "data" / "fixtures", sanctions_dir=tmp_path)
    services = Services.from_settings(settings)

    class NoNews:
        async def search(self, name: str) -> list[Any]:
            return []

    async with open_toolbox(services) as toolbox:
        with AuditLog(db_engine) as audit:
            yield Deps(
                tools=toolbox,
                llm=None,  # type: ignore[arg-type]  # this node asks no model
                news=NoNews(),
                audit=audit,
                thresholds=load_thresholds(settings.config_dir),
                questionnaire=load_questionnaire(settings.config_dir),
                high_risk=load_high_risk_countries(settings.config_dir),
                us_parents={},
                prior_permissions={},
                synthetic_companies=frozenset({"99000103"}),
                screen_real_firms=False,
                today=date(2026, 12, 16),
            )
    await services.aclose()


@pytest.mark.anyio
async def test_a_node_gets_its_data_through_deps_and_cites_it(deps: Deps) -> None:
    async def registry_lookup(case: CaseState) -> dict[str, Any]:
        number = case.request.company_number or ""
        [company] = await deps.tools.call(Tool.LOOKUP_COMPANY, {"query": number}, TypeAdapter(list[RegistryCompany]))
        found = evidence(case.request.request_id, registry_source(case.request.jurisdiction), f"{number}:profile", company.name)
        customer = Customer(request_id=case.request.request_id, legal_name=company.name, jurisdiction=company.jurisdiction, company_number=number, is_synthetic=number in deps.synthetic_companies, field_sources={"legal_name": [found.evidence_id]})
        return {"registry": company, "customer": customer, "evidence": [found]}

    graph = _graph(registry_lookup)
    config = {"configurable": {"thread_id": "KYB-01"}}
    await graph.ainvoke(CaseState(request=REQUEST), config)

    case = CaseState.model_validate((await graph.aget_state(config)).values)
    assert case.customer is not None
    assert (case.customer.legal_name, case.customer.is_synthetic) == ("Ardent Freight Services Ltd", True)
    assert case.unresolved_citations() == []  # every fact it added is backed by evidence


@pytest.mark.anyio
async def test_deps_cannot_be_changed_by_a_node(deps: Deps) -> None:
    with pytest.raises(FrozenInstanceError):
        deps.screen_real_firms = True  # type: ignore[misc]
