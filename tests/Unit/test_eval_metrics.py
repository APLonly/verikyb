"""The evaluation metrics against hand-computed values, and the gate: a metric below its minimum
(or above its `max_` limit) fails, an unmeasured one is not gated, and a threshold naming no
metric is an error rather than a check quietly switched off. Also the claims exported for the
LLM judge (evals/judge.py), each with the text of the evidence it cites."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from evals import metrics, run_evals
from evals.run_evals import Results, gate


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
