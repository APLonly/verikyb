"""Nodes 5 to 8 on the demo companies: ownership, the screening agent, adverse media and financials.
Data comes through the real in-process MCP tools and the recorded news; the model is scripted."""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from litellm.types.llms.openai import AllMessageValues
from pydantic import TypeAdapter

from verikyb.agents import screening_agent_raw_sdk as screening
from verikyb.agents.deps import Deps
from verikyb.agents.nodes import adverse_media, entity_resolver, financials, ownership
from verikyb.agents.tools import Toolbox, ToolUnavailableError
from verikyb.case import CaseState
from verikyb.llm.gateway import LLMResult, LLMUnavailableError, ModelTask, ToolCall
from verikyb.mcp_server.schemas import OfficerRecord, Tool
from verikyb.models import Adjudication, KYBRequest
from verikyb.sources.companies_house import Appointment
from verikyb.sources.http import SourceUnavailableError
from verikyb.sources.news import NewsArticle
from verikyb.sources.registry import RegistryCompany, RegistryOfficer

ARDENT_ARTICLE = "https://www.example.com/news/2026/08/ardent-freight-tarnov-shipments"


def _answer(content: str = "", calls: list[ToolCall] | None = None) -> LLMResult:
    return LLMResult(content=content, tool_calls=calls or [], model="scripted", input_tokens=None, output_tokens=None, cost_usd=None)


def screen(name: str, kind: str = "entity", call_id: str = "c") -> ToolCall:
    return ToolCall(id=call_id, name="screen_name", arguments={"name": name, "kind": kind})


class ScriptedModel:
    """The screening agent's turns (tool calls per turn, then none), its verdicts, and the adverse
    media assessments, each as scripted; `None` for one of them means that model does not answer."""

    def __init__(self, turns: list[list[ToolCall]] | None = None, verdicts: list[dict[str, Any]] | None = None, assessments: list[dict[str, Any]] | None = None, endless: bool = False) -> None:
        self.turns, self.verdicts, self.assessments, self.endless = list(turns or []), verdicts, assessments, endless
        self.tool_replies: list[str] = []
        self.tool_turns = 0

    async def complete(self, task: ModelTask, messages: list[AllMessageValues], *, tools: list[dict[str, Any]] | None = None, response_format: dict[str, Any] | None = None) -> LLMResult:
        self.tool_replies = [str(m["content"]) for m in messages if m["role"] == "tool"]
        if task is ModelTask.EXTRACTION:
            if self.assessments is None:
                raise LLMUnavailableError("no extraction model answered")
            return _answer(json.dumps({"articles": self.assessments}))
        if response_format is not None:
            if self.verdicts is None:
                raise LLMUnavailableError("no reasoning model answered")
            return _answer(json.dumps({"verdicts": self.verdicts}))
        self.tool_turns += 1
        if self.endless:
            return _answer(calls=[screen("Ardent Freight Services Ltd", call_id=f"c{self.tool_turns}")])
        return _answer(calls=self.turns.pop(0) if self.turns else [])


@pytest.fixture
def resolved(deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> Callable[..., Any]:
    """A request for a demo company, through the entity resolver, ready for the later nodes."""

    async def resolve(name: str, number: str, jurisdiction: str = "GB") -> CaseState:
        request = KYBRequest(request_id="KYB-01", customer_name=name, company_number=number, jurisdiction=jurisdiction, created_by="analyst-1", created_at=datetime(2026, 12, 1, tzinfo=UTC))
        case: CaseState = await run_node(entity_resolver.run, CaseState(request=request), deps_factory())
        return case

    return resolve


def _with_tools(toolbox: Toolbox, answer: Callable[[Tool, dict[str, Any]], Any]) -> Any:
    """The real toolbox, except for the calls `answer` handles (it returns `...` to pass one on)."""

    class Tools:
        async def call(self, tool: Tool, arguments: dict[str, Any], returns: TypeAdapter[Any]) -> Any:
            result = answer(tool, arguments)
            return await toolbox.call(tool, arguments, returns) if result is ... else result

        async def llm_tools(self, tools: list[Tool]) -> list[dict[str, Any]]:
            return await toolbox.llm_tools(tools)

    return Tools()


# Ownership


@pytest.mark.anyio
async def test_ownership_chains_are_traced_in_code_and_cited(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    case = await run_node(ownership.run, await resolved("Larkfield Ventures Ltd", "99000101"), deps_factory())

    assert case.ownership is not None
    assert {h.name: (h.min_pct, h.max_pct, h.status) for h in case.ownership.holdings} == {"Eleanor Marsh": (28.125, 75.0, "ubo"), "Tomas Varga": (14.0625, 50.0, "possible_ubo")}
    top = next(e for e in case.evidence if e.evidence_id == "companies_house:99000202:owners")
    assert "Eleanor Marsh holds 50-75% of" in top.excerpt
    assert case.unresolved_citations() == []
    assert case.unavailable == []


@pytest.mark.anyio
async def test_owners_that_could_not_be_traced_are_reported(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any], toolbox: Toolbox) -> None:
    case = await resolved("Larkfield Ventures Ltd", "99000101")
    analysis = await toolbox.call(Tool.OWNERSHIP_PATHS, {"company_number": "99000101"}, ownership.ANALYSIS)
    untraced = analysis.model_copy(update={"untraced": ["Offshore Holdings SA: no registration number disclosed"]})
    tools = _with_tools(toolbox, lambda tool, args: untraced if tool is Tool.OWNERSHIP_PATHS else ...)

    case = await run_node(ownership.run, case, deps_factory(tools=tools))

    assert case.unavailable == ["ownership: owners of Offshore Holdings SA: no registration number disclosed"]


@pytest.mark.anyio
async def test_ownership_that_cannot_be_traced_at_all_is_reported(deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    request = KYBRequest(request_id="KYB-01", customer_name="Gone Ltd", company_number="00000000", jurisdiction="GB", created_by="analyst-1", created_at=datetime(2026, 12, 1, tzinfo=UTC))
    case = CaseState(request=request, registry=RegistryCompany(number="00000000", name="Gone Ltd", jurisdiction="GB", status="active"))

    case = await run_node(ownership.run, case, deps_factory())

    assert case.ownership is None
    assert case.unavailable[0].startswith("ownership: ")


# Screening


def _hits(case: CaseState) -> dict[str, tuple[str, Adjudication, float]]:
    return {h.list_entry_id: (h.screened_name, h.adjudication, h.match_score) for h in case.screening_hits}


def _summary(case: CaseState) -> str:
    return next(e.excerpt for e in case.evidence if e.evidence_id == "sanctions:screening:KYB-01")


@pytest.mark.anyio
async def test_without_a_model_every_party_is_screened_and_nothing_is_cleared(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    case = await resolved("Ardent Freight Services Ltd", "99000103")
    parties = screening.parties_to_screen(case)

    case = await run_node(screening.run, case, deps_factory())

    assert {p.name for p in parties} >= {"Ardent Freight Services Ltd", "Kasimir Vondrel", "Tarnov Shipping Ltd"}
    assert f"Screened {len(parties)} of {len(parties)} parties" in _summary(case)
    assert _hits(case)["SYN-0001"][1:] == (Adjudication.NEEDS_REVIEW, 1.0)  # the director's other company
    assert case.screening_hits[0].rationale == screening.NOT_ADJUDICATED
    assert any(note.startswith("screening adjudication: ") for note in case.unavailable)
    assert "sanctions lists not searched (not downloaded): ofac_sdn, un_consolidated, opensanctions_sanctions" in case.unavailable
    assert case.unresolved_citations() == []


@pytest.mark.anyio
async def test_the_agent_loop_with_a_model_that_skips_parties_and_misbehaves(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    model = ScriptedModel(
        turns=[[screen("Ardent Freight Services Ltd", call_id="a"), screen("TARNOV SHIPPING LTD", call_id="b"), screen("Tarnov", kind="company", call_id="c"), ToolCall(id="d", name="approve_customer", arguments={})]],
        verdicts=[
            {"list_name": "synthetic", "list_entry_id": "SYN-0001", "adjudication": "true_match", "rationale": "Same name and country; Vondrel directs both."},
            {"list_name": "synthetic", "list_entry_id": "SYN-9999", "adjudication": "true_match", "rationale": "Invented by the model."},
        ],
    )
    case = await resolved("Ardent Freight Services Ltd", "99000103")
    parties = screening.parties_to_screen(case)

    case = await run_node(screening.run, case, deps_factory(llm=model))

    assert _hits(case) == {"SYN-0001": ("Tarnov Shipping Ltd", Adjudication.TRUE_MATCH, 1.0)}  # no invented hit; the score is the matcher's
    assert f"Screened {len(parties)} of {len(parties)} parties" in _summary(case)  # the code screened whoever the model skipped
    assert "SYN-0001" in model.tool_replies[1]
    assert "kind of 'person' or 'entity'" in model.tool_replies[2]
    assert "unknown tool approve_customer" in model.tool_replies[3]


@pytest.mark.anyio
async def test_a_model_that_never_stops_is_cut_off_by_the_budget(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    model = ScriptedModel(endless=True, verdicts=[])
    deps = deps_factory(llm=model)
    deps = deps_factory(llm=model, thresholds=deps.thresholds.model_copy(update={"budgets": deps.thresholds.budgets.model_copy(update={"screening_tool_calls": 3})}))
    case = await resolved("Ardent Freight Services Ltd", "99000103")

    case = await run_node(screening.run, case, deps)

    assert model.tool_turns == 3
    assert "SYN-0001" in _hits(case)  # the code still screened everyone else


@pytest.mark.anyio
async def test_a_lookalike_the_model_rules_out_is_a_false_positive(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    """Brookmere's owner Viktor Halvorsen resembles the listed Viktor Halvorson, born 1961 in Belarus."""
    verdict = {"list_name": "synthetic", "list_entry_id": "SYN-0002", "adjudication": "false_positive", "rationale": "Born 1985, Norwegian; the listed person was born 1961, Belarusian."}
    case = await resolved("Brookmere Analytics Ltd", "99000104")

    case = await run_node(screening.run, case, deps_factory(llm=ScriptedModel(verdicts=[verdict])))

    name, adjudication, score = _hits(case)["SYN-0002"]
    assert (name, adjudication) == ("Viktor Halvorsen", Adjudication.FALSE_POSITIVE)
    assert score >= 0.85


def _with_officer(case: CaseState, name: str, other_company: str | None = None) -> CaseState:
    others = [Appointment(company_number="09999999", company_name=other_company, role="director")] if other_company else []
    record = OfficerRecord(officer=RegistryOfficer(name=name, role="director"), other_appointments=others)
    return case.model_copy(update={"officers": [*case.officers, record]})


@pytest.mark.anyio
async def test_a_party_that_cannot_be_screened_does_not_stop_the_others(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    case = _with_officer(await resolved("Ardent Freight Services Ltd", "99000103"), "ПЕТРОВ, Иван")

    case = await run_node(screening.run, case, deps_factory())

    assert any(note.startswith("screening of Иван Петров: ") and "cannot be screened" in note for note in case.unavailable)
    assert "SYN-0001" in _hits(case)
    assert "Иван Петров" not in _summary(case).split(";")[0]


@pytest.mark.anyio
async def test_one_verdict_does_not_settle_an_entry_matched_by_two_parties(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    verdict = {"list_name": "synthetic", "list_entry_id": "SYN-0001", "adjudication": "true_match", "rationale": "Same company."}
    case = _with_officer(await resolved("Ardent Freight Services Ltd", "99000103"), "MOSS, Peter", other_company="Tarnov Maritime Services")  # SYN-0001's alias

    case = await run_node(screening.run, case, deps_factory(llm=ScriptedModel(verdicts=[verdict])))

    tarnov = [h for h in case.screening_hits if h.list_entry_id == "SYN-0001"]
    assert {h.screened_name for h in tarnov} == {"Tarnov Shipping Ltd", "Tarnov Maritime Services"}
    assert all(h.adjudication is Adjudication.NEEDS_REVIEW and "Matched 2 parties" in (h.rationale or "") for h in tarnov)


@pytest.mark.anyio
@pytest.mark.parametrize("node", [screening.run, adverse_media.run])
async def test_real_firms_are_not_screened_in_the_public_demo(node: Callable[..., Any], resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    case = await run_node(node, await resolved("Starling Bank Limited", "09092149"), deps_factory())

    assert (case.screening_hits, case.media) == ([], [])
    assert len(case.withheld) == 1
    assert "real firms" in case.withheld[0]


# Adverse media


@pytest.mark.anyio
async def test_without_a_model_articles_stay_unassessed_never_clean(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    case = await run_node(adverse_media.run, await resolved("Ardent Freight Services Ltd", "99000103"), deps_factory())

    assert ARDENT_ARTICLE in {finding.url for finding in case.media}
    assert len(case.media) == 2
    assert all(finding.adverse is None for finding in case.media)  # not assessed: an unverified report
    assert any(note.startswith("adverse media assessment: ") for note in case.unavailable)
    searches = [e for e in case.evidence if e.evidence_id.startswith("news:search:")]
    assert len(searches) == 1 + len(case.officers)  # the company and every director, all recorded
    assert case.unresolved_citations() == []


@pytest.mark.anyio
async def test_the_models_assessment_counts_only_for_articles_the_search_found(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    model = ScriptedModel(
        assessments=[
            {"url": ARDENT_ARTICLE, "adverse": True, "category": "sanctions", "summary": "A forwarder is questioned over shipments for a sanctioned company."},
            {"url": "https://www.example.com/invented", "adverse": True, "category": "fraud", "summary": "Invented."},
        ]
    )

    case = await run_node(adverse_media.run, await resolved("Ardent Freight Services Ltd", "99000103"), deps_factory(llm=model))

    findings = {finding.url: (finding.adverse, finding.category) for finding in case.media}
    assert findings[ARDENT_ARTICLE] == (True, "sanctions")
    assert list(findings.values()).count((None, None)) == 1  # the other article: not assessed by the model
    assert "https://www.example.com/invented" not in findings
    assert case.unavailable == []


@pytest.mark.anyio
async def test_a_failed_news_search_is_reported_and_one_article_found_twice_is_kept_once(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    article = NewsArticle(url="https://news.example/a", title="Ardent and its director in the news", seen_at=datetime(2026, 9, 1, tzinfo=UTC), domain="news.example")

    class News:
        async def search(self, name: str) -> list[NewsArticle]:
            if name == "Helen Okafor":
                raise SourceUnavailableError("gdelt did not answer")
            return [article] if name in {"Ardent Freight Services Ltd", "Kasimir Vondrel"} else []

    case = await run_node(adverse_media.run, await resolved("Ardent Freight Services Ltd", "99000103"), deps_factory(news_search=News()))

    [finding] = case.media
    assert finding.subject == "Ardent Freight Services Ltd; Kasimir Vondrel"
    assert "news for Helen Okafor: gdelt did not answer" in case.unavailable


# Financials


@pytest.mark.anyio
async def test_missing_financials_stay_missing(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    """Calder & Finch files a balance sheet only: no turnover, so no margins or growth either."""
    case = await run_node(financials.run, await resolved("Calder & Finch Payments Ltd", "99000105"), deps_factory())

    assert case.financials
    assert all(year.revenue is None for year in case.financials)
    assert all((r.net_margin, r.operating_margin, r.revenue_growth) == (None, None, None) for r in case.ratios)
    assert case.ratios[0].debt_to_equity is not None
    assert case.unresolved_citations() == []
    assert case.unavailable == []


@pytest.mark.anyio
async def test_no_machine_readable_accounts_is_reported_not_left_empty(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any], toolbox: Toolbox) -> None:
    tools = _with_tools(toolbox, lambda tool, args: [] if tool is Tool.GET_FINANCIALS else ...)

    case = await run_node(financials.run, await resolved("Calder & Finch Payments Ltd", "99000105"), deps_factory(tools=tools))

    assert (case.financials, case.ratios) == ([], [])
    assert case.unavailable == ["UK financials: no machine-readable accounts filed (paper or PDF only, or none yet)"]


@pytest.mark.anyio
async def test_a_us_parent_that_cannot_be_reached_is_reported(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any], toolbox: Toolbox) -> None:
    def edgar_down(tool: Tool, arguments: dict[str, Any]) -> Any:
        if tool is Tool.GET_FINANCIALS and arguments["source"] == "edgar":
            raise ToolUnavailableError("get_financials: edgar did not answer")
        return ...

    deps = deps_factory(tools=_with_tools(toolbox, edgar_down), us_parents={"99000105": "0001633917"})

    case = await run_node(financials.run, await resolved("Calder & Finch Payments Ltd", "99000105"), deps)

    assert case.financials  # the UK figures are still there
    assert case.unavailable == ["US parent financials: get_financials: edgar did not answer"]


@pytest.mark.anyio
async def test_an_indian_company_has_no_free_filings_source(resolved: Callable[..., Any], deps_factory: Callable[..., Deps], run_node: Callable[..., Any]) -> None:
    case = await run_node(financials.run, await resolved("Saraswati Agro Exports Private Limited", "U46201MH2016PTC990107", "IN"), deps_factory())

    assert case.financials == []
    assert case.unavailable == ["financials: no free filings source for this jurisdiction"]
