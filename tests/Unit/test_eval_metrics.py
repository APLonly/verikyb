"""The evaluation metrics against hand-computed values, and the gate: a metric below its minimum
(or above its `max_` limit) fails, an unmeasured one is not gated, and a threshold naming no
metric is an error rather than a check quietly switched off. Also the claims exported for the
LLM judge (evals/judge.py), each with the text of the evidence it cites."""

import asyncio
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from evals import metrics, run_evals
from evals.run_evals import Results, gate

from verikyb.llm.gateway import LLMResult, LLMUnavailableError, ModelTask


def test_precision_and_recall_pool_every_case() -> None:
    cases = [({"A", "B"}, {"A"}), ({"C"}, {"C", "D"}), (set(), set())]

    assert metrics.precision_recall(cases) == (2 / 3, 2 / 3)  # 2 hits of 3 predicted, of 3 expected
    assert metrics.precision_recall([(set(), set())]) == (None, None)  # nothing to measure


def test_rankings_count_the_first_relevant_result() -> None:
    rankings = [(["POL-1.1", "POL-2.1"], {"POL-1.1"}), (["POL-9.9", "POL-3.2", "POL-3.3"], {"POL-3.3"}), (["POL-5.1"], {"POL-6.1"})]

    assert metrics.recall_at_k(rankings, 3) == 2 / 3
    assert metrics.recall_at_k(rankings, 1) == 1 / 3
    assert metrics.mrr(rankings) == pytest.approx((1 + 1 / 3 + 0) / 3)
    assert (metrics.recall_at_k([], 3), metrics.mrr([])) == (None, None)


def test_rates_and_nearest_rank_percentiles() -> None:
    assert metrics.rate([True, True, False, True]) == 0.75
    assert metrics.rate([]) is None
    seconds = [float(n) for n in range(1, 21)]  # 1..20
    assert (metrics.percentile(seconds, 50), metrics.percentile(seconds, 95), metrics.percentile(seconds, 100)) == (10.0, 19.0, 20.0)
    assert metrics.percentile([], 95) is None


def _results(**measured: float | None) -> Results:
    results = Results(mode="none", fast=False)
    results.metrics = dict(measured)
    return results


LIMITS = {"offline": {"ubo_recall": 1.0, "chat_answer_correctness": 0.68, "max_p95_seconds": 15.0}, "model": {}}


@pytest.mark.parametrize(
    ("measured", "broken"),
    [
        ({"ubo_recall": 1.0, "chat_answer_correctness": 0.7, "p95_seconds": 3.2}, []),
        ({"ubo_recall": 0.9, "chat_answer_correctness": 0.7, "p95_seconds": 3.2}, ["ubo_recall = 0.900, below 1.0"]),
        ({"ubo_recall": 1.0, "chat_answer_correctness": 0.7, "p95_seconds": 16.0}, ["p95_seconds = 16.000, above 15.0"]),
        ({"ubo_recall": 1.0, "chat_answer_correctness": None, "p95_seconds": 3.2}, []),  # not measured: not gated
        ({"ubo_recall": 1.0, "p95_seconds": 3.2}, ["chat_answer_correctness: no such metric in this run"]),  # a typo, or a check no run makes
    ],
)
def test_the_gate_fails_a_metric_past_its_threshold(measured: dict[str, float | None], broken: list[str]) -> None:
    assert gate(_results(**measured), LIMITS) == broken


@pytest.mark.parametrize(
    ("answer", "term"),
    [
        ("Incorporated on 2019-03-14.", "2019-03-14"),
        ("Incorporated on 14 March 2019.", "2019-03-14"),
        ("Incorporated on 4 Sep 2020.", "2020-09-04"),
        ("The accounts, to 04 Sep 2020:", "2020-09-04"),
        ("Incorporated on September 4, 2020.", "2020-09-04"),
        ("She holds 40 % of it.", "40%"),
        ("She holds 40 percent of it.", "40%"),
        ("He holds 50\u201375 % of it.", "50-75%"),
        ("He holds between 50% and 75% of it.", "50-75%"),
        ("eleanor  marsh owns it.", "Eleanor Marsh"),
    ],
)
def test_an_answer_says_a_term_however_a_person_would_write_it(answer: str, term: str) -> None:
    assert run_evals._says(answer, term)


@pytest.mark.parametrize(("answer", "term"), [("Incorporated on 14 September 2020.", "2020-09-04"), ("She holds 140% of it.", "40%"), ("He holds 25-50% of it.", "50-75%"), ("In 2020.", "2020-09-04")])
def test_another_date_or_share_is_not_the_term(answer: str, term: str) -> None:
    assert not run_evals._says(answer, term)


def test_a_run_with_a_model_is_gated_by_the_model_thresholds() -> None:
    results = _results(ubo_recall=0.5)
    results.mode = "gateway"

    assert gate(results, LIMITS) == []  # the model's thresholds are still to be set from its first run


def test_each_report_claim_is_exported_with_the_text_of_its_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_evals, "CLAIMS", tmp_path / "out" / "report_claims.json")
    evidence = [SimpleNamespace(evidence_id="EV-1", excerpt="Asha Rao holds 60% of the shares."), SimpleNamespace(evidence_id="EV-2", excerpt="Incorporated on 4 May 2011.")]
    claims = [SimpleNamespace(text="Asha Rao owns 60%.", evidence_ids=["EV-1", "EV-9"]), SimpleNamespace(text="Nothing is cited.", evidence_ids=[])]
    reported = SimpleNamespace(id="KYB-01", case=SimpleNamespace(evidence=evidence, report=SimpleNamespace(sections=[SimpleNamespace(title="Ownership", claims=claims)])))
    unreported = SimpleNamespace(id="KYB-02", case=SimpleNamespace(evidence=[], report=None))  # stopped before a report: nothing to judge

    run_evals._export_claims([reported, unreported])  # type: ignore[list-item]

    assert json.loads(run_evals.CLAIMS.read_text(encoding="utf-8")) == [
        {"request": "KYB-01", "section": "Ownership", "claim": "Asha Rao owns 60%.", "evidence": ["Asha Rao holds 60% of the shares."]},  # EV-9 is not in the case: dropped, not invented
        {"request": "KYB-01", "section": "Ownership", "claim": "Nothing is cited.", "evidence": []},  # kept, for the judge to find unsupported
    ]


README_BEFORE = "# Project\r\n\r\nIntro.\r\n\r\n<!-- evals:start -->\r\nNot run yet.\r\n<!-- evals:end -->\r\n\r\n## After\r\n"


@pytest.mark.parametrize("newline", ["\r\n", "\n"], ids=["crlf", "lf"])
def test_the_full_run_rewrites_only_the_readmes_results_table_and_keeps_its_line_endings(tmp_path: Path, newline: str) -> None:
    readme = tmp_path / "README.md"
    readme.write_bytes(README_BEFORE.replace("\r\n", newline).encode())
    results = _results(entity_resolution_accuracy=1.0, risk_tier_accuracy=0.9, cost_per_request_usd=None)
    results.mode = "gateway"

    assert run_evals.update_readme(results, [], date(2026, 12, 20), readme)

    written = readme.read_bytes().decode()
    assert written.count("\r\n") == (written.count("\n") if newline == "\r\n" else 0)  # every line as the file had it
    text = written.replace("\r\n", "\n")
    assert text.startswith("# Project\n\nIntro.\n\n<!-- evals:start -->\nFrom `make evals` on 2026-12-20, with the models in `config/models.yaml`. The regression gate passed.\n")
    assert text.endswith("<!-- evals:end -->\n\n## After\n")
    assert "| Entity resolution accuracy | 1.000 |" in text
    assert "| Risk tier accuracy | 0.900 |" in text
    assert "| Cost per request (USD) | not measured |" in text  # measured as nothing: never shown as 0
    assert "| Policy search recall@3 | not measured |" in text  # never produced by this run
    assert "Not run yet." not in text
    assert text.count("| --- | --- |") == 1


def test_a_run_that_failed_the_gate_says_so_beside_its_numbers(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text(README_BEFORE, encoding="utf-8")

    run_evals.update_readme(_results(ubo_recall=0.5), ["ubo_recall = 0.500, below 1.0", "p95_seconds = 20.000, above 15.0"], date(2026, 12, 20), readme)

    assert "with no model, so every model step fell back to code. The regression gate failed on 2 metrics: see the report." in readme.read_text(encoding="utf-8")


def test_running_again_replaces_the_table_rather_than_adding_one(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text(README_BEFORE, encoding="utf-8")
    run_evals.update_readme(_results(ubo_recall=0.5), [], date(2026, 12, 19), readme)
    run_evals.update_readme(_results(ubo_recall=1.0), [], date(2026, 12, 20), readme)

    text = readme.read_text(encoding="utf-8")
    assert text.count("From `make evals`") == 1
    assert "2026-12-20" in text
    assert "2026-12-19" not in text


@pytest.mark.parametrize(
    "broken",
    ["# Project\n\nNo table here.\n", "<!-- evals:start -->\nNo end.\n", "<!-- evals:end -->\n<!-- evals:start -->\n", "<!-- evals:start -->\n<!-- evals:end -->\n<!-- evals:start -->\n", "<!-- evals:end -->\n<!-- evals:start -->\n<!-- evals:end -->\n"],
    ids=["no markers", "no end", "end first", "two starts", "stray end"],
)
def test_a_readme_without_a_proper_results_table_is_left_alone(tmp_path: Path, broken: str) -> None:
    readme = tmp_path / "README.md"
    readme.write_text(broken, encoding="utf-8")

    assert not run_evals.update_readme(_results(ubo_recall=1.0), [], date(2026, 12, 20), readme)
    assert readme.read_text(encoding="utf-8") == broken


def test_the_projects_readme_has_its_results_table() -> None:
    text = run_evals.README.read_text(encoding="utf-8")
    start, end = run_evals.MARKERS
    assert text.count(start) == text.count(end) == 1
    assert text.index(start) < text.index(end)


class Models:
    """A gateway whose `silent` kinds of model fail as a suspended key does; the others answer."""

    def __init__(self, *silent: ModelTask) -> None:
        self.silent, self.asked = set(silent), list[ModelTask]()

    async def complete(self, task: ModelTask, messages: list[Any], **options: Any) -> LLMResult:
        self.asked.append(task)
        if task in self.silent:
            try:
                raise RuntimeError("litellm.APIError: OpenAIException - API key is suspended.\nLiteLLM Retried: 2 times")
            except RuntimeError as cause:
                raise LLMUnavailableError(f"no {task} model answered (APIError)") from cause
        return LLMResult(content="ok", model="m", input_tokens=5, output_tokens=1, cost_usd=0.0)


def test_every_kind_of_model_the_pipeline_uses_is_asked_once() -> None:
    models = Models()

    assert asyncio.run(run_evals.models_answer(models)) == []
    assert sorted(models.asked) == sorted(ModelTask)


def test_a_kind_of_model_that_does_not_answer_is_named_with_the_providers_reason() -> None:
    reasons = asyncio.run(run_evals.models_answer(Models(ModelTask.REASONING)))

    assert reasons == ["no reasoning model answered (APIError): litellm.APIError: OpenAIException - API key is suspended."]  # its first line: not LiteLLM's retry log


def test_with_models_that_do_not_answer_nothing_runs_and_nothing_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    readme = tmp_path / "README.md"
    readme.write_bytes(README_BEFORE.encode())
    monkeypatch.setattr(run_evals, "README", readme)
    monkeypatch.setattr(run_evals, "REPORT", tmp_path / "eval-report.md")
    monkeypatch.setattr(run_evals.LLMGateway, "from_file", lambda path: Models(*ModelTask))
    monkeypatch.setattr(run_evals, "evaluate", pytest.fail)  # never reached

    assert run_evals.main(["--model", "gateway", "--report", str(tmp_path / "eval-report.md")]) == 2

    assert not (tmp_path / "eval-report.md").exists()
    assert readme.read_bytes() == README_BEFORE.encode()
    error = capsys.readouterr().err
    assert "Not run: the models do not answer" in error
    assert error.count("API key is suspended") == len(ModelTask)


def test_without_a_model_nothing_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_evals.LLMGateway, "from_file", pytest.fail)  # --model none never builds the gateway
    monkeypatch.setattr(run_evals, "evaluate", lambda fast, model: (_ for _ in ()).throw(SystemExit(model)))

    with pytest.raises(SystemExit, match="none"):
        run_evals.main(["--model", "none"])
