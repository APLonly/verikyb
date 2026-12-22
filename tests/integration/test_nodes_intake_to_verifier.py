"""The first four nodes, on the demo companies: intake, the entity resolver, the document agent and
the registry verifier. Data comes through the real in-process MCP tools from the recordings; the
model is a fake that "reads" a synthetic document by returning its ground-truth fields."""

import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from litellm.types.llms.openai import AllMessageValues
from pydantic import TypeAdapter

from verikyb.agents.deps import Deps
from verikyb.agents.nodes import documents, entity_resolver, intake, registry_verifier
from verikyb.agents.tools import Toolbox
from verikyb.case import CaseState
from verikyb.ingestion import ocr
from verikyb.llm.gateway import LLMResult, LLMUnavailableError, ModelTask
from verikyb.mcp_server.schemas import Tool
from verikyb.models import ExtractionMethod, KYBRequest, RequestStatus
from verikyb.sources.registry import RegistryCompany

ROOT = Path(__file__).resolve().parents[2]
SYNTHETIC = ROOT / "data" / "synthetic"
TRUTH = json.loads((SYNTHETIC / "ground_truth.json").read_text(encoding="utf-8"))


def request(name: str, number: str | None = None, jurisdiction: str = "GB") -> KYBRequest:
    return KYBRequest(request_id="KYB-01", customer_name=name, company_number=number, jurisdiction=jurisdiction, created_by="analyst-1", created_at=datetime(2026, 12, 1, tzinfo=UTC))


class FakeLLM:
    """Reads a synthetic document by its file name in the fenced text and answers with its ground
    truth; the vision model answers as told, and the adjudicator gives the verdict it is given."""

    def __init__(self, vision_reads: str | None = None, verdict: tuple[bool, float] | None = None) -> None:
        self.vision_reads, self.verdict = vision_reads, verdict
        self.tasks: list[ModelTask] = []

    async def complete(self, task: ModelTask, messages: list[AllMessageValues], *, tools: list[dict[str, Any]] | None = None, response_format: dict[str, Any] | None = None) -> LLMResult:
        self.tasks.append(task)
        if task is ModelTask.REASONING:
            if self.verdict is None:
                raise LLMUnavailableError("no reasoning model answered")
            return _answer(json.dumps({"same_entity": self.verdict[0], "confidence": self.verdict[1], "explanation": "Name and status agree."}))
        if task is ModelTask.VISION:
            if self.vision_reads is None:
                raise LLMUnavailableError("no vision model answered")
            return _answer(_reading(self.vision_reads))
        text = str(messages[-1]["content"])
        return _answer(_reading(next(d["pdf"] for d in TRUTH["documents"] if d["pdf"] in text or d["scan"] in text)))


def _reading(filename: str) -> str:
    document = next(d for d in TRUTH["documents"] if filename in (d["pdf"], d["scan"]))
    fields = []
    for name, value in document["fields"].items():
        if name == "shareholders":
            for n, holder in enumerate(value, start=1):
                fields += [{"name": f"shareholder_{n}_{key}", "value": str(holder[key]), "page": 1, "confidence": 0.95} for key in ("name", "shares", "pct")]
        else:
            fields.append({"name": name, "value": str(value), "page": 1, "confidence": 0.95})
    return json.dumps({"doc_type": document["doc_type"], "fields": fields})


def _answer(content: str) -> LLMResult:
    return LLMResult(content=content, model="fake", input_tokens=None, output_tokens=None, cost_usd=None)


@pytest.fixture
def make_deps(deps_factory: Callable[..., Deps]) -> Callable[..., Deps]:
    """`Deps` whose model, unless given, is the ground-truth document reader."""

    def build(llm: Any = None, tools: Any = None) -> Deps:
        return deps_factory(llm=llm or FakeLLM(), tools=tools)

    return build


def _graph(node: Callable[..., Any], deps: Deps) -> Any:
    """One node in a graph with a checkpointer, so it can pause for the analyst and resume."""

    async def step(case: CaseState) -> dict[str, Any]:
        result: dict[str, Any] = await node(case, deps)
        return result

    builder = StateGraph(CaseState)
    builder.add_node("step", step)
    builder.add_edge(START, "step")
    builder.add_edge("step", END)
    return builder.compile(checkpointer=InMemorySaver())


async def _apply(node: Callable[..., Any], case: CaseState, deps: Deps) -> CaseState:
    """Runs a node and merges what it returns into the case, as the graph does."""
    changes = await _graph(node, deps).ainvoke(case, {"configurable": {"thread_id": "t"}})
    return CaseState.model_validate(changes)


# Intake


@pytest.mark.anyio
async def test_intake_starts_the_agents_and_records_it(make_deps: Callable[..., Deps]) -> None:
    deps = make_deps()

    case = await _apply(intake.run, CaseState(request=request("Ardent Freight Services Ltd")), deps)

    assert case.request.status is RequestStatus.AGENTS_RUNNING
    [event] = deps.audit.events("KYB-01")
    assert (event.action, event.old_value, event.new_value, event.user_id) == ("status_changed", "draft", "agents_running", "analyst-1")


# The entity resolver


@pytest.mark.anyio
@pytest.mark.parametrize("number", [None, "99000103"])
async def test_a_demo_company_reaches_its_registry_record(make_deps: Callable[..., Deps], number: str | None) -> None:
    case = await _apply(entity_resolver.run, CaseState(request=request("Ardent Freight Services Ltd", number)), make_deps())

    assert case.registry is not None
    assert case.registry.number == "99000103"
    assert case.registry.activity_codes  # the full record, not the search summary
    assert case.customer is not None
    assert (case.customer.legal_name, case.customer.is_synthetic) == ("Ardent Freight Services Ltd", True)
    vondrel = next(r for r in case.officers if r.officer.name.startswith("VONDREL"))
    assert "99000203" in {a.company_number for a in vondrel.other_appointments}  # Tarnov Shipping
    ids = {e.evidence_id for e in case.evidence}
    assert {"companies_house:99000103:profile", "companies_house:99000103:officers", f"companies_house:officer:{vondrel.officer.officer_id}:appointments", "gleif:99000103"} <= ids
    assert any(e.source == "fca" and "No firm on the FCA register" in e.excerpt for e in case.evidence)  # a fact, not a failure
    assert case.unresolved_citations() == []
    assert case.unavailable == []


@pytest.mark.anyio
async def test_a_real_firm_among_many_similar_names_is_found_and_marked_real(make_deps: Callable[..., Deps]) -> None:
    case = await _apply(entity_resolver.run, CaseState(request=request("Starling Bank Limited")), make_deps())

    assert case.registry is not None
    assert case.registry.number == "09092149"
    assert case.customer is not None
    assert not case.customer.is_synthetic


@pytest.mark.anyio
@pytest.mark.parametrize("query", ["Nonexistent Widgets Ltd", None])
async def test_a_company_that_cannot_be_found_leaves_no_record_and_cites_the_search(make_deps: Callable[..., Deps], toolbox: Toolbox, query: str | None) -> None:
    """Either the lookup fails (no recording) or it finds nothing: both are recorded, never clean."""

    class EmptyRegistry:
        async def call(self, tool: Tool, arguments: dict[str, Any], returns: TypeAdapter[Any]) -> Any:
            return [] if tool is Tool.LOOKUP_COMPANY else await toolbox.call(tool, arguments, returns)

    deps = make_deps() if query else make_deps(tools=EmptyRegistry())
    case = await _apply(entity_resolver.run, CaseState(request=request(query or "Ardent Freight Services Ltd")), deps)

    assert (case.registry, case.customer) == (None, None)
    [searched] = case.evidence
    assert searched.evidence_id.startswith("companies_house:search:")
    assert case.unavailable[0].startswith("registry: ")


def _summary(name: str, number: str = "99000103") -> RegistryCompany:
    return RegistryCompany(number=number, name=name, jurisdiction="GB", status="active")


def _offering(toolbox: Toolbox, *candidates: RegistryCompany) -> Any:
    """The real toolbox, except that a search by name returns these candidates."""

    class Offering:
        async def call(self, tool: Tool, arguments: dict[str, Any], returns: TypeAdapter[Any]) -> Any:
            if tool is Tool.LOOKUP_COMPANY and not arguments["query"].isdigit():
                return list(candidates)
            return await toolbox.call(tool, arguments, returns)

    return Offering()


@pytest.mark.anyio
async def test_a_borderline_match_confirmed_by_the_adjudicator_is_taken(make_deps: Callable[..., Deps], toolbox: Toolbox) -> None:
    deps = make_deps(llm=FakeLLM(verdict=(True, 0.9)), tools=_offering(toolbox, _summary("ARDENT FREIGHT SERVICES LTD")))

    case = await _apply(entity_resolver.run, CaseState(request=request("Ardent Freight Ltd")), deps)

    assert case.registry is not None
    assert case.registry.number == "99000103"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "number", "candidates", "verdict", "reason"),
    [
        ("Ardent Freight Ltd", None, [_summary("ARDENT FREIGHT SERVICES LTD")], None, "adjudicator could not confirm"),  # no model
        ("Ardent Freight Ltd", None, [_summary("ARDENT FREIGHT SERVICES LTD")], (True, 0.6), "adjudicator could not confirm"),  # not sure
        ("Ardent Freight Services Ltd", None, [_summary("ARDENT FREIGHT SERVICES LTD"), _summary("ARDENT FREIGHT SERVICE LTD", "99000999")], None, "More than one company"),
        ("Ardent Harbour Cafe Ltd", None, [_summary("ARDENT FREIGHT SERVICES LTD")], None, "No company matches"),
        ("Ardent Freight Services Ltd", "99000101", [], None, "99000101 is registered to Larkfield Ventures Ltd"),  # a mistyped number
    ],
)
async def test_an_unclear_match_pauses_for_the_analyst(make_deps: Callable[..., Deps], toolbox: Toolbox, name: str, number: str | None, candidates: list[RegistryCompany], verdict: tuple[bool, float] | None, reason: str) -> None:
    deps = make_deps(llm=FakeLLM(verdict=verdict), tools=_offering(toolbox, *candidates))
    graph, config = _graph(entity_resolver.run, deps), {"configurable": {"thread_id": "t"}}

    paused = await graph.ainvoke(CaseState(request=request(name, number)), config)

    [question] = paused["__interrupt__"]
    assert question.value["kind"] == "confirm_entity"
    assert reason in question.value["reason"]
    assert question.value["candidates"]
    assert CaseState.model_validate((await graph.aget_state(config)).values).registry is None  # nothing taken yet


@pytest.mark.anyio
@pytest.mark.parametrize(("answer", "resolved"), [("99000101", "99000101"), (entity_resolver.NONE_OF_THESE, None), ("12345678", None)])
async def test_the_analysts_answer_resumes_the_run(make_deps: Callable[..., Deps], answer: str, resolved: str | None) -> None:
    graph, config = _graph(entity_resolver.run, make_deps()), {"configurable": {"thread_id": "t"}}
    await graph.ainvoke(CaseState(request=request("Ardent Freight Services Ltd", "99000101")), config)

    await graph.ainvoke(Command(resume=answer), config)

    case = CaseState.model_validate((await graph.aget_state(config)).values)
    assert (case.registry.number if case.registry else None) == resolved


@pytest.mark.anyio
async def test_only_a_company_that_was_offered_can_be_chosen(make_deps: Callable[..., Deps], toolbox: Toolbox) -> None:
    """Six close names, five offered: the sixth, though the search found it, is not the analyst's to pick."""
    candidates = [_summary(f"ARDENT FREIGHT SERVICES {n} LTD", f"9900090{n}") for n in range(1, 7)]

    class Registry:  # the search returns all six; a lookup by number, that company's full record
        async def call(self, tool: Tool, arguments: dict[str, Any], returns: TypeAdapter[Any]) -> Any:
            if tool is Tool.LOOKUP_COMPANY:
                query = arguments["query"]
                return [c for c in candidates if c.number == query] if query.isdigit() else candidates
            return await toolbox.call(tool, arguments, returns)

    graph, config = _graph(entity_resolver.run, make_deps(tools=Registry())), {"configurable": {"thread_id": "t"}}
    paused = await graph.ainvoke(CaseState(request=request("Ardent Freight Services Ltd")), config)
    [question] = paused["__interrupt__"]
    offered = {candidate["number"] for candidate in question.value["candidates"]}
    [hidden] = {c.number for c in candidates} - offered

    await graph.ainvoke(Command(resume=hidden), config)

    assert len(offered) == entity_resolver.CANDIDATES_SHOWN
    assert CaseState.model_validate((await graph.aget_state(config)).values).registry is None


# The document agent


@pytest.fixture(scope="module")
def drawn(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Every Indian demo company's documents, drawn by the generator: a PDF and a scan each."""
    sys.path.insert(0, str(SYNTHETIC))
    try:
        from documents import render  # type: ignore[import-not-found]
        from spec import World  # type: ignore[import-not-found]
    finally:
        sys.path.remove(str(SYNTHETIC))
    world = World.model_validate(yaml.safe_load((SYNTHETIC / "companies.yaml").read_text("utf-8")))
    out = tmp_path_factory.mktemp("documents")
    for company in world.india_companies:
        for doc_type in company.documents:
            render(company, doc_type, out)
    return out


def _pdfs(drawn: Path, cin: str) -> list[str]:
    return sorted(str(path) for path in drawn.glob(f"{cin}_*.pdf"))


@pytest.mark.anyio
async def test_each_pdf_is_read_into_fields_with_their_pages_and_evidence(make_deps: Callable[..., Deps], drawn: Path) -> None:
    llm = FakeLLM()
    case = CaseState(request=request("Saraswati Agro Exports Private Limited", jurisdiction="IN"), document_paths=_pdfs(drawn, "U46201MH2016PTC990107"))

    case = await _apply(documents.run, case, make_deps(llm=llm))

    assert sorted(d.doc_type for d in case.documents) == ["certificate_of_incorporation", "gst_certificate", "pan_card", "shareholding_extract"]
    assert all(f.method is ExtractionMethod.TEXT for d in case.documents for f in d.fields)
    assert set(llm.tasks) == {ModelTask.EXTRACTION}  # text layers: the cheap model only
    pan_card = next(d for d in case.documents if d.doc_type == "pan_card")
    assert {(f.name, f.value) for f in pan_card.fields} >= {("pan", "AAPCS9901K")}
    assert f"document:{pan_card.document_id}:pan" in {e.evidence_id for e in case.evidence}
    assert case.unavailable == []


@pytest.mark.anyio
async def test_a_scan_goes_to_the_vision_model(make_deps: Callable[..., Deps], drawn: Path) -> None:
    scan = "U46201MH2016PTC990107_pan_card_scan.png"
    llm = FakeLLM(vision_reads=scan)

    case = await _apply(documents.run, CaseState(request=request("x", jurisdiction="IN"), document_paths=[str(drawn / scan)]), make_deps(llm=llm))

    [document] = case.documents
    assert llm.tasks == [ModelTask.VISION]
    assert {f.method for f in document.fields} == {ExtractionMethod.VISION}


@pytest.mark.anyio
async def test_without_a_vision_model_ocr_text_goes_to_the_extraction_model(make_deps: Callable[..., Deps], drawn: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scan = "U46201MH2016PTC990107_pan_card_scan.png"
    monkeypatch.setattr(ocr, "tesseract_text", lambda image: "INCOME TAX DEPARTMENT\nPermanent Account Number AAPCS9901K")
    llm = FakeLLM(vision_reads=None)

    case = await _apply(documents.run, CaseState(request=request("x", jurisdiction="IN"), document_paths=[str(drawn / scan)]), make_deps(llm=llm))

    [document] = case.documents
    assert llm.tasks == [ModelTask.VISION, ModelTask.EXTRACTION]
    assert {f.method for f in document.fields} == {ExtractionMethod.OCR}


@pytest.mark.anyio
async def test_a_document_nothing_can_read_is_reported_never_recorded_empty(make_deps: Callable[..., Deps], drawn: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr, "tesseract_text", lambda image: None)  # no OCR either
    garbage = tmp_path / "statement.docx"
    garbage.write_bytes(b"PK\x03\x04 a Word file")
    pdf = _pdfs(drawn, "U46201MH2016PTC990107")[0]
    paths = [str(drawn / "U46201MH2016PTC990107_pan_card_scan.png"), str(garbage), str(tmp_path / "gone.pdf"), pdf, pdf]

    case = await _apply(documents.run, CaseState(request=request("x", jurisdiction="IN"), document_paths=paths), make_deps(llm=FakeLLM()))

    assert len(case.documents) == 1  # the one PDF, read once
    notes = " | ".join(case.unavailable)
    assert "pan_card_scan.png: not read (no vision model answered" in notes
    assert "statement.docx: cannot be read (not a PDF, PNG or JPEG file)" in notes
    assert "gone.pdf: file not found" in notes
    assert "read once" in notes


# The registry verifier, on every Indian demo scenario


async def _verified(cin: str, make_deps: Callable[..., Deps], drawn: Path) -> CaseState:
    deps = make_deps()
    name = next(c["name"] for c in TRUTH["companies"] if c["number"] == cin)
    case = CaseState(request=request(name, cin, "IN"), document_paths=_pdfs(drawn, cin))
    case = await _apply(entity_resolver.run, case, deps)
    case = await _apply(documents.run, case, deps)
    return await _apply(registry_verifier.run, case, deps)


@pytest.mark.anyio
@pytest.mark.parametrize("company", [c for c in TRUTH["companies"] if c["jurisdiction"] == "IN"], ids=lambda c: c["name"])
async def test_document_issues_match_the_expected_outcome(company: dict[str, Any], make_deps: Callable[..., Deps], drawn: Path) -> None:
    case = await _verified(company["number"], make_deps, drawn)

    expected = {(issue["document"], issue["issue"]) for issue in company["expected"].get("document_issues", [])}
    assert {(issue.document, issue.issue) for issue in case.document_issues} == expected
    assert all(issue.detail[0].isupper() for issue in case.document_issues)  # each becomes a flag's title
    assert case.unresolved_citations() == []


@pytest.mark.anyio
async def test_a_shareholder_spelled_differently_on_the_document_still_matches(make_deps: Callable[..., Deps], drawn: Path) -> None:
    case = await _verified("U46201MH2016PTC990107", make_deps, drawn)

    check = next(c for c in case.field_checks if c.document_value == "Muhammad Yousuf Kureshi")
    assert (check.registry_value, check.matches) == ("Mohammed Yusuf Qureshi", True)


@pytest.mark.anyio
async def test_without_a_registry_record_the_documents_are_reported_unchecked(make_deps: Callable[..., Deps], drawn: Path) -> None:
    deps = make_deps()
    case = await _apply(documents.run, CaseState(request=request("x", jurisdiction="IN"), document_paths=_pdfs(drawn, "U46201MH2016PTC990107")[:1]), deps)

    case = await _apply(registry_verifier.run, case, deps)

    assert case.document_issues == []
    assert "document checks: no registry record to compare the documents with" in case.unavailable
