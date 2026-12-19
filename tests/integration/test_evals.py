"""The evaluation suite end to end, as CI runs it (--fast, no model): it passes its gate and writes
its report; and a real regression, a beneficial-ownership threshold raised from 25% to 50%, makes
the metrics it harms fall below their thresholds and the run fail."""

from pathlib import Path

import pytest
from evals.run_evals import main

from verikyb import services
from verikyb.config import Thresholds, load_thresholds


def test_the_fast_suite_passes_its_gate_and_writes_its_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    report = tmp_path / "eval-report.md"

    assert main(["--fast", "--model", "none", "--report", str(report)]) == 0

    text = report.read_text(encoding="utf-8")
    assert "**Gate:** passed" in text
    assert "| ubo_recall | 1.000 | ≥ 1.0 |" in text
    assert "| adversarial_pass_rate | not measured | ≥ 0.68 |" in text  # skipped by --fast: reported, not gated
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
