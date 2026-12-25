import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("slo", Path(__file__).parents[1] / "reliability/slo.py")
slo = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(slo)


def test_complete_window_and_error_budget():
    result = slo.evaluate(995, 5, 1000, "99.5")
    assert result["remainingBudgetSamples"] == 0
    assert result["burnRate"] == 1
    assert result["status"] == "within-budget"


def test_failure_exhausts_budget():
    result = slo.evaluate(990, 10, 1000, "99.5")
    assert result["status"] == "budget-exhausted"
    assert result["burnRate"] == 2


def test_missing_samples_do_not_improve_reliability():
    result = slo.evaluate(990, 0, 1000, "99.5")
    assert result["observedAvailabilityPercent"] == 100
    assert result["conservativeAvailabilityPercent"] == 99
    assert result["missingSamples"] == 10
    assert result["status"] == "insufficient-coverage"


def test_missing_samples_do_not_hide_an_exhausted_budget():
    assert slo.evaluate(900, 90, 1000, "99.5")["status"] == "budget-exhausted"


@pytest.mark.parametrize("values", [(10, 1, 10, "99"), (-1, 2, 10, "99"), (0, 0, 0, "99"), (1, 0, 2, "100"), (1, 0, 2, "NaN")])
def test_invalid_counts_and_objectives(values):
    with pytest.raises(ValueError, match=r"observation counts|objective"):
        slo.evaluate(*values)
