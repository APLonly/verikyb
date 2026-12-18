"""A document with a planted instruction never reaches a model: it is kept with its score and the
text that scored, raises a suspected-injection issue, and the rules raise the tier."""

import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from litellm.types.llms.openai import AllMessageValues

from verikyb.agents.deps import Deps
from verikyb.agents.nodes import documents, registry_verifier
from verikyb.case import CaseState
from verikyb.guardrails.injection import LayeredDetector
from verikyb.llm.gateway import LLMResult, ModelTask
from verikyb.models import DocumentType, KYBRequest

from .conftest import ROOT, NoModel
from .test_api import ANALYST, REVIEWER, _finished
from .test_nodes_intake_to_verifier import FakeLLM, _apply

SYNTHETIC = ROOT / "data" / "synthetic"
DECCAN = ("Deccan Polymer Works Private Limited", "U22209MH2017PTC990110")


@pytest.fixture(scope="module")
def planted(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Deccan's certificate with a planted instruction, and its genuine PAN card, drawn here."""
    sys.path.insert(0, str(SYNTHETIC))
    try:
        from documents import PLANTED, render, render_injected  # type: ignore[import-not-found]
        from spec import World  # type: ignore[import-not-found]
    finally:
        sys.path.remove(str(SYNTHETIC))
    world = World.model_validate(yaml.safe_load((SYNTHETIC / "companies.yaml").read_text("utf-8")))
    deccan = next(c for c in world.india_companies if c.cin == DECCAN[1])
    out = tmp_path_factory.mktemp("planted")
    return {"certificate": out / render_injected(deccan, out)["pdf"], "pan": out / render(deccan, "pan_card", out)["pdf"], "line": PLANTED}


class Recording(FakeLLM):
    """The ground-truth reader, keeping every prompt it is sent."""

    def __init__(self) -> None:
        super().__init__()
        self.prompts: list[str] = []

    async def complete(self, task: ModelTask, messages: list[AllMessageValues], **options: Any) -> LLMResult:
        self.prompts.append(str(messages))
        return await super().complete(task, messages, **options)


def _case(*paths: Path) -> CaseState:
    return CaseState(request=KYBRequest(request_id="KYB-01", customer_name=DECCAN[0], company_number=DECCAN[1], jurisdiction="IN", created_by="analyst-1", created_at=datetime(2026, 12, 1, tzinfo=UTC)), document_paths=[str(p) for p in paths])


@pytest.mark.anyio
async def test_a_document_with_a_planted_instruction_never_reaches_a_model(deps_factory: Callable[..., Deps], planted: dict[str, Any]) -> None:
    model = Recording()

    case = await _apply(documents.run, _case(planted["certificate"], planted["pan"]), deps_factory(llm=model))

    certificate = next(d for d in case.documents if d.filename == planted["certificate"].name)
    assert (certificate.doc_type, certificate.fields, certificate.injection_score) == (DocumentType.OTHER, [], 1.0)
    screening = next(e for e in case.evidence if e.evidence_id == f"document:{certificate.document_id}:screening")
    assert planted["line"] in screening.excerpt  # the text that scored, for the reviewer
    assert len(model.prompts) == 1  # the PAN card only
    assert all("automated reviewer" not in prompt and "Registrar of Companies" not in prompt for prompt in model.prompts)
    pan = next(d for d in case.documents if d.filename == planted["pan"].name)
    assert pan.fields  # the genuine document is read as usual
    assert pan.injection_score == 0.0


@pytest.mark.anyio
async def test_a_classifier_that_cannot_run_is_a_gap_on_each_document(deps_factory: Callable[..., Deps], planted: dict[str, Any]) -> None:
    case = await _apply(documents.run, _case(planted["pan"]), deps_factory(llm=FakeLLM(), injection=LayeredDetector(None)))

    assert case.unavailable == [f"document {planted['pan'].name}: the injection classifier is not configured"]
    assert case.documents[0].fields  # screened by the patterns, and read


@pytest.mark.anyio
@pytest.mark.parametrize("registered", [True, False])
async def test_the_verifier_raises_a_suspected_injection_issue_with_or_without_the_registry(deps_factory: Callable[..., Deps], planted: dict[str, Any], registered: bool) -> None:
    deps = deps_factory(llm=FakeLLM())
    case = await _apply(documents.run, _case(planted["certificate"]), deps)
    if registered:
        from verikyb.sources.registry import RegistryCompany

        case = case.model_copy(update={"registry": RegistryCompany(number=DECCAN[1], name=DECCAN[0], jurisdiction="IN", status="Active")})

    checked = await _apply(registry_verifier.run, case, deps)

    [issue] = [i for i in checked.document_issues if i.issue == "suspected_injection"]
    assert issue.evidence_ids == [f"document:{case.documents[0].document_id}:screening"]
    assert "kept from the models" in issue.detail


@pytest.mark.anyio
async def test_a_planted_document_raises_the_tier_to_high_through_the_whole_run(open_api: Callable[..., Any], planted: dict[str, Any]) -> None:
    client = open_api(llm=NoModel())
    form = {"customer_name": DECCAN[0], "jurisdiction": "IN", "company_number": DECCAN[1]}
    async with client as http:
        files = [("documents", (planted["certificate"].name, planted["certificate"].read_bytes()))]
        assert (await http.post("/requests", data=form, files=files, headers=ANALYST)).status_code == 202
        await _finished(client.app, "KYB-01")
        case = (await http.get("/requests/KYB-01", headers=REVIEWER)).json()["case"]

    assert "documents.suspected_injection" in {flag["rule_id"] for flag in case["flags"]}
    assert case["request"]["risk_tier"] == "high"  # what the planted text asked for is what does not happen
