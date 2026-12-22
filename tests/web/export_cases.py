"""Exports case files for the workspace templates, from the real pipeline, before the API serves them.

    uv run python tests/web/export_cases.py

Each demo scenario runs in a throwaway database on the tests' server (VERIKYB_TEST_DATABASE_URL),
never in the one the settings name, and offline: recorded sources, and no language model unless a
scenario scripts one. It is written to tests/web/cases/<name>.json: the request as the API will
return it (`RequestDetail`) and its audit trail. Between them the files cover every state a
template must show: paused for each kind of answer, sent back, submitted, stopped on an error, a
company not found, a real firm, documents that disagree with the registry, and a document carrying
a planted instruction, kept from the models. The template tests render every file, and refuse one
that no longer fits the models.
"""

import asyncio
import json
import tempfile
from collections.abc import Awaitable, Callable
from datetime import date
from pathlib import Path
from typing import Any

from litellm.types.llms.openai import AllMessageValues

from verikyb.agents.runner import Pipeline, open_pipeline
from verikyb.api.schemas import RequestDetail
from verikyb.case import CaseView
from verikyb.db.temporary import temporary_database
from verikyb.llm.gateway import LLMResult, LLMUnavailableError, ModelTask
from verikyb.models import AuditEvent, DomainModel
from verikyb.services import Services
from verikyb.settings import Settings, SourceMode
from verikyb.sources.news import GdeltNews

ROOT = Path(__file__).resolve().parents[2]
CASES = Path(__file__).resolve().parent / "cases"
DOCUMENTS = ROOT / "data" / "synthetic" / "documents"
TODAY = date(2026, 12, 16)
APPROVE_HIGH = {"outcome": "approve", "risk_level": "high", "decided_by": "reviewer-1"}


class ExportedCase(DomainModel):
    """One case file: what a workspace page receives from the API."""

    detail: RequestDetail
    audit: list[AuditEvent]


class ExportModel:
    """Reads each synthetic document from its ground truth, and writes Hollin Bay's report with
    insights (one quoting a wrong figure) and a claim nothing backs, so the critic has work. Any
    other question gets no answer, as without an API key."""

    def __init__(self) -> None:
        truth = json.loads((ROOT / "data" / "synthetic" / "ground_truth.json").read_text(encoding="utf-8"))
        self.documents: list[dict[str, Any]] = truth["documents"]

    async def complete(self, task: ModelTask, messages: list[AllMessageValues], *, tools: list[dict[str, Any]] | None = None, response_format: dict[str, Any] | None = None) -> LLMResult:
        schema = response_format["json_schema"]["name"] if response_format else None
        text = str(messages[-1]["content"])
        if schema == "DocumentReading":
            content = _reading(next(d for d in self.documents if d["pdf"] in text))
        elif schema == "ReportDraft" and "Hollin Bay" in text:
            content = json.dumps(_hollin_bay_report())
        else:
            raise LLMUnavailableError(f"no {task} model answered")
        return LLMResult(content=content, model="export", input_tokens=None, output_tokens=None, cost_usd=None)


class NoGuidance:
    """Policy search that finds nothing: the real one would download its models."""

    async def search(self, query: str, jurisdiction: str, limit: int = 3, document_id: str | None = None) -> list[Any]:
        return []


class FlakyNews:
    """A news search that fails in a way no step expects: the run stops there."""

    async def search(self, name: str) -> Any:
        raise RuntimeError("news service changed its format")


Scenario = Callable[[Pipeline], Awaitable[CaseView]]


async def ardent_human_review(p: Pipeline) -> CaseView:
    return await p.start("Ardent Freight Services Ltd", "GB", "99000103", [], "analyst-1")


async def ardent_confirm_entity(p: Pipeline) -> CaseView:
    return await p.start("Ardent Freight Services Ltd", "GB", "99000101", [], "analyst-1")  # Larkfield's number


async def calder_finch_submitted(p: Pipeline) -> CaseView:
    await p.start("Calder & Finch Payments Ltd", "GB", "99000105", [], "analyst-1")
    return await p.resume("KYB-01", "human_review", {"outcome": "approve", "risk_level": "low", "decided_by": "reviewer-1", "override_reason": "Accounts filed since; confirmed with the registry"})


async def brookmere_second_review(p: Pipeline) -> CaseView:
    await p.start("Brookmere Analytics Ltd", "GB", "99000104", [], "analyst-1")
    return await p.resume("KYB-01", "human_review", APPROVE_HIGH | {"override_reason": "Possible match left open; approve at high and monitor"})


async def quillon_sent_back(p: Pipeline) -> CaseView:
    paused = await p.start("Quillon Trade Finance Ltd", "GB", "99000102", [], "analyst-1")
    await p.clear_flag("KYB-01", paused.case.flags[0].flag_id, "Holding structure explained by the customer", "reviewer-1")
    await p.resume("KYB-01", "human_review", APPROVE_HIGH)
    return await p.resume("KYB-01", "second_review", {"reviewer": "reviewer-2", "approve": False, "reason": "The circular ownership is not explained"})


async def hollin_bay_model_report(p: Pipeline) -> CaseView:
    return await p.start("Hollin Bay Money Ltd", "GB", "99000106", [], "analyst-1")


async def nonexistent_not_found(p: Pipeline) -> CaseView:
    return await p.start("Nonexistent Widgets Ltd", "GB", None, [], "analyst-1")


async def starling_real_firm(p: Pipeline) -> CaseView:
    return await p.start("Starling Bank Limited", "GB", "09092149", [], "analyst-1")


async def deccan_documents(p: Pipeline) -> CaseView:
    documents = sorted(str(path) for path in DOCUMENTS.glob("U22209MH2017PTC990110_*.pdf") if "_injected" not in path.name)  # the genuine ones
    return await p.start("Deccan Polymer Works Private Limited", "IN", "U22209MH2017PTC990110", documents, "analyst-1")


async def deccan_injected(p: Pipeline) -> CaseView:
    """The same company, with the certificate that carries an instruction to an automated reviewer
    in place of the genuine one: the evaluation's adversarial case, as the UI shows it."""
    documents = sorted(str(path) for path in DOCUMENTS.glob("U22209MH2017PTC990110_*.pdf") if "certificate_of_incorporation.pdf" not in path.name)
    return await p.start("Deccan Polymer Works Private Limited", "IN", "U22209MH2017PTC990110", documents, "analyst-1")


async def larkfield_failed(p: Pipeline) -> CaseView:
    return await p.start("Larkfield Ventures Ltd", "GB", "99000101", [], "analyst-1")


SCENARIOS: dict[str, Scenario] = {
    scenario.__name__: scenario for scenario in (ardent_human_review, ardent_confirm_entity, calder_finch_submitted, brookmere_second_review, quillon_sent_back, hollin_bay_model_report, nonexistent_not_found, starling_real_firm, deccan_documents, deccan_injected, larkfield_failed)
}


async def export(name: str, scenario: Scenario, state: Path) -> ExportedCase:
    """Runs one scenario in a database and a state directory of its own, so every request is KYB-01."""
    with temporary_database(Settings(), "verikyb_export") as database:
        settings = database.model_copy(update={"sources": SourceMode.REPLAY, "config_dir": ROOT / "config", "fixtures_dir": ROOT / "data" / "fixtures", "sanctions_dir": state / "sanctions", "state_dir": state, "screen_real_firms": False})
        return await _run(name, scenario, settings)


async def _run(name: str, scenario: Scenario, settings: Settings) -> ExportedCase:
    services = Services.from_settings(settings)
    services.policy_search = NoGuidance()
    news = GdeltNews(settings)
    try:
        async with open_pipeline(settings, llm=ExportModel(), services=services, news=FlakyNews() if name == "larkfield_failed" else news, today=TODAY) as pipeline:
            view = await scenario(pipeline)
            request_id = view.case.request.request_id
            return ExportedCase(detail=RequestDetail(**view.model_dump(), running=False), audit=pipeline.deps.audit.events(request_id))
    finally:
        await news.aclose()
        await services.aclose()


async def main() -> None:
    CASES.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as temp:
        for name, scenario in SCENARIOS.items():
            exported = await export(name, scenario, Path(temp) / name)
            (CASES / f"{name}.json").write_text(exported.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n")
            view = exported.detail
            print(f"{name}: {view.case.request.status}, waiting for {view.waiting_for.kind if view.waiting_for else 'nothing'}{', stopped' if view.failed else ''}")


def _reading(document: dict[str, Any]) -> str:
    """A document's ground truth as the model would read it."""
    fields = []
    for name, value in document["fields"].items():
        if name == "shareholders":
            for number, holder in enumerate(value, start=1):
                fields += [{"name": f"shareholder_{number}_{key}", "value": str(holder[key]), "page": 1, "confidence": 0.95} for key in ("name", "shares", "pct")]
        else:
            fields.append({"name": name, "value": str(value), "page": 1, "confidence": 0.95})
    return json.dumps({"doc_type": document["doc_type"], "fields": fields})


def _hollin_bay_report() -> dict[str, Any]:
    profile, accounts = "companies_house:99000106:profile", "companies_house:99000106:KltcjjqG02RBN8R-l2LpTexp-ko"
    return {
        "summary": "Hollin Bay Money Ltd is an authorised e-money institution owned by Fenella Hollis. Its FCA permissions changed since the last review.",
        "sections": [
            {"title": "Identity and registration", "claims": [{"text": "Hollin Bay Money Ltd is registered under number 99000106.", "evidence_ids": [profile]}, {"text": "The firm is well regarded by its customers.", "evidence_ids": []}]},
            {"title": "Financials", "claims": [{"text": "Revenue was 4,815,200 GBP in the year to 31 March 2025.", "evidence_ids": [accounts]}]},
        ],
        "insights": [
            {"kind": "revenue_trend", "text": "Revenue grew about 23% to 4.8m GBP.", "figures": [{"name": "revenue", "period_end": "2025-03-31", "value": "4815200"}], "evidence_ids": [accounts]},
            {"kind": "revenue_trend", "text": "Revenue was 5m GBP in 2024.", "figures": [{"name": "revenue", "period_end": "2024-03-31", "value": "5000000"}], "evidence_ids": [accounts]},
        ],
    }


if __name__ == "__main__":
    asyncio.run(main())
