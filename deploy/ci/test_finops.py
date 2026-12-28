import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("finops", Path(__file__).parents[1] / "finops/audit.py")
finops = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(finops)


def test_seven_day_cost_is_included_once_in_month_projection():
    report = {"currency": "INR", "monthToDateInr": "150", "plannedRemainingMonthInr": "200", "azureMonthForecastInr": "330", "reviewedAllInSevenDayInr": "180", "resources": []}
    result = finops.audit(report)
    assert result["conservativeMonthProjectionInr"] == "350.00"
    assert result["remainingAgainstBudgetInr"] == "150.00"
    assert result["withinBudgetProjection"] is True


def test_larger_forecast_and_idle_cost_flags():
    report = {"currency": "INR", "monthToDateInr": "100", "plannedRemainingMonthInr": "200", "azureMonthForecastInr": "510", "reviewedAllInSevenDayInr": "150", "resources": [{"name": "verikybacrps2026", "type": "Microsoft.ContainerRegistry/registries", "location": "Central India", "sku": "Basic"}]}
    result = finops.audit(report)
    assert result["withinBudgetProjection"] is False
    assert {"resource": "verikybacrps2026", "reason": "registry-recurring-idle-charge"} in result["inventoryReview"]


def test_seven_day_estimate_must_be_included():
    report = {"currency": "INR", "monthToDateInr": "100", "plannedRemainingMonthInr": "20", "azureMonthForecastInr": "200", "reviewedAllInSevenDayInr": "150", "resources": []}
    with pytest.raises(ValueError, match="included"):
        finops.audit(report)


def inventory():
    digests = ["sha256:" + c * 64 for c in "abcde"]
    return {"minimumAgeDays": 10, "protectedDigests": {"dev": [digests[0]], "qa": [digests[1]], "rollback": [digests[2]], "pending": []}, "manifests": [{"digest": d, "tags": ["held"] if i == 4 else [], "lastUpdatedUtc": "2026-12-01T00:00:00Z"} for i, d in enumerate(digests)]}


def test_only_old_untagged_unprotected_digest_is_candidate():
    result = finops.retention(inventory(), datetime(2026, 12, 23, tzinfo=UTC))
    assert result["untaggedCandidates"] == ["sha256:" + "d" * 64]


@pytest.mark.parametrize("case", ["missing-qa", "missing-protected", "duplicate"])
def test_retention_fails_closed(case):
    data = inventory()
    if case == "missing-qa":
        data["protectedDigests"]["qa"] = []
    elif case == "missing-protected":
        data["manifests"].pop(0)
    else:
        data["manifests"].append(data["manifests"][0])
    with pytest.raises(ValueError, match=r"Missing protected|Protected digest"):
        finops.retention(data, datetime(2026, 12, 23, tzinfo=UTC))
