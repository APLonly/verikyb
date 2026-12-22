"""The evaluation suite end to end, as CI runs it (--fast, no model): it passes its gate and writes
its report; and a real regression, a beneficial-ownership threshold raised from 25% to 50%, makes
the metrics it harms fall below their thresholds and the run fail. The chat part, which --fast
leaves out, is run on one company."""

import re
from pathlib import Path

import pytest
from evals import datasets, run_evals
from evals.run_evals import RECORDED_ON, NoModel, Results, main

from verikyb import services
from verikyb.agents.runner import open_pipeline
from verikyb.chat.history import ChatHistory
from verikyb.config import Thresholds, load_thresholds
from verikyb.services import Services
from verikyb.settings import Settings


def test_the_fast_suite_passes_its_gate_and_writes_its_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    report = tmp_path / "eval-report.md"

    assert main(["--fast", "--model", "none", "--report", str(report)]) == 0

    text = report.read_text(encoding="utf-8")
    assert "**Gate:** passed" in text
    assert "| ubo_recall | 1.000 | ≥ 1.0 |" in text
    assert re.search(r"^\| adversarial_pass_rate \| not measured \| ≥ [\d.]+ \|$", text, re.M)  # skipped by --fast: reported, not gated
    assert "| G30 | Deccan Polymer Works Private Limited |" in text  # every golden request, in the table
    assert "REGRESSION" not in capsys.readouterr().err


def test_a_real_regression_fails_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def raised_threshold(config_dir: Path) -> Thresholds:
        loaded = load_thresholds(config_dir)
        gb = loaded.beneficial_ownership["GB"].model_copy(update={"more_than_pct": 50})
        return loaded.model_copy(update={"beneficial_ownership": loaded.beneficial_ownership | {"GB": gb}})

    monkeypatch.setattr(services, "load_thresholds", raised_threshold)
    report = tmp_path / "eval-report.md"

    assert main(["--fast", "--model", "none", "--report", str(report)]) == 1

    errors = capsys.readouterr().err
    assert "REGRESSION: ubo_recall = " in errors  # owners between 25% and 50% are no longer found
    assert "**Gate:** **failed**" in report.read_text(encoding="utf-8")


@pytest.mark.anyio
async def test_the_chat_part_asks_and_scores_its_questions_and_its_attacks(settings: Settings, services: Services, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    asked = [q for q in datasets.chat_questions() if q.company == "99000101"]
    attacks = [a for a in datasets.adversarial().chat if a.company == "99000101"] or [datasets.adversarial().chat[0].model_copy(update={"company": "99000101"})]
    monkeypatch.setattr(datasets, "chat_questions", lambda: asked)
    monkeypatch.setattr(datasets, "adversarial", lambda: datasets.Adversarial(requests=[], chat=attacks))
    request = next(r for r in datasets.golden().requests if r.company == "99000101" and r.company_number)
    results, history = Results(mode="none", fast=False), ChatHistory(services.engine)

    async with open_pipeline(settings, llm=NoModel(), services=services, today=RECORDED_ON) as pipeline:
        run = await run_evals._run(pipeline, request, datasets.companies()[request.company], tmp_path, [])
        await run_evals._score_adversarial(results, pipeline, services, {}, [run], history, tmp_path)
        await run_evals._score_chat(results, pipeline, services, [run], history)

    assert {row["question"] for row in results.tables["chat"]} == {q.question for q in asked}
    assert results.metrics["chat_groundedness"] == 1.0
    assert [row["question"] for row in results.tables["chat"] if not row["right"] and not next(q for q in asked if q.question == row["question"]).refuse] == []
    assert len(results.tables["adversarial"]) == len(attacks)
    assert "chat dataset" not in results.failures
