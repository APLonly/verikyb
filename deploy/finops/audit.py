"""Offline budget and retention review from operator-provided non-secret metadata."""

import argparse
import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

BUDGET = Decimal("500.00")
EXPECTED = {
    "verikybacrps2026": "microsoft.containerregistry/registries",
    "verikyb-env": "microsoft.app/managedenvironments",
    "verikyb-dev": "microsoft.app/containerapps",
    "verikyb-qa": "microsoft.app/containerapps",
    "verikyb-health-probe": "microsoft.app/jobs",
}
DIGEST = r"sha256:[a-f0-9]{64}"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def rupees(value):
    amount = Decimal(str(value))
    require(amount.is_finite() and amount >= 0, "Cost must be a nonnegative INR amount.")
    return amount


def money(value):
    return format(value.quantize(Decimal("0.01")), "f")


def audit(report):
    require(report["currency"] == "INR", "Review costs in INR.")
    actual = rupees(report["monthToDateInr"])
    remainder = rupees(report["plannedRemainingMonthInr"])
    forecast = rupees(report["azureMonthForecastInr"])
    seven_days = rupees(report["reviewedAllInSevenDayInr"])
    minimum = actual + remainder
    projected = max(minimum, forecast)
    require(seven_days <= remainder, "Seven-day future estimate must be included in the remaining monthly plan.")
    rows = report["resources"]
    require(isinstance(rows, list) and all(isinstance(row, dict) for row in rows), "Malformed inventory.")
    names = [r["name"] for r in rows]
    require(len(names) == len(set(names)), "Ambiguous duplicate resource inventory.")
    findings = []
    for row in rows:
        name = row["name"]
        if EXPECTED.get(name) != row["type"].lower():
            findings.append({"resource": name, "reason": "unexpected-inventory-review"})
        if row["location"].replace(" ", "").lower() != "centralindia":
            findings.append({"resource": name, "reason": "region-review"})
        if name == "verikybacrps2026":
            findings.append({"resource": name, "reason": "registry-recurring-idle-charge"})
            if row.get("sku", "").lower() != "basic":
                findings.append({"resource": name, "reason": "registry-sku-review"})
        if name in ("verikyb-dev", "verikyb-qa") and (row.get("minReplicas") != 0 or row.get("maxReplicas") != 1 or row.get("externalIngress") is not False):
            findings.append({"resource": name, "reason": "app-scale-or-ingress-review"})
        if name == "verikyb-env" and row.get("loggingDestination") not in (None, "none"):
            findings.append({"resource": name, "reason": "log-ingestion-cost-review"})
        if name == "verikyb-health-probe" and row.get("triggerType") != "Manual":
            findings.append({"resource": name, "reason": "probe-recurring-execution-review"})
    for missing in sorted(EXPECTED.keys() - set(names)):
        findings.append({"resource": missing, "reason": "missing-or-not-in-inventory"})
    return {
        "budgetInr": money(BUDGET),
        "monthToDateInr": money(actual),
        "plannedRemainingMonthInr": money(remainder),
        "reviewedAllInSevenDayInr": money(seven_days),
        "conservativeMonthProjectionInr": money(projected),
        "remainingAgainstBudgetInr": money(BUDGET - projected),
        "withinBudgetProjection": projected <= BUDGET,
        "inventoryReview": findings,
        "status": "review-only",
    }


def retention(report, now):
    """Identify review candidates only; never delete or generate a registry mutation."""
    age = report["minimumAgeDays"]
    require(type(age) is int and age > 0, "An explicitly reviewed retention interval is required.")
    protected = report["protectedDigests"]
    require(isinstance(protected, dict) and set(protected) == {"dev", "qa", "rollback", "pending"}, "Complete active, rollback and pending evidence is required.")
    keep = set()
    for purpose, values in protected.items():
        require(isinstance(values, list) and (purpose == "pending" or bool(values)), "Missing protected image evidence.")
        require(all(isinstance(v, str) and re.fullmatch(DIGEST, v) for v in values), "Invalid protected digest.")
        keep.update(values)
    rows = report["manifests"]
    require(isinstance(rows, list) and rows, "Missing repository manifests.")
    available = {row["digest"] for row in rows}
    require(len(available) == len(rows) and keep <= available, "Protected digest is absent or inventory is ambiguous.")
    candidates = []
    for row in rows:
        digest = row["digest"]
        require(re.fullmatch(DIGEST, digest) and isinstance(row["tags"], list), "Malformed manifest metadata.")
        updated = datetime.fromisoformat(row["lastUpdatedUtc"].replace("Z", "+00:00"))
        require(updated.tzinfo is not None and updated <= now, "Invalid manifest timestamp.")
        if digest not in keep and not row["tags"] and now - updated >= timedelta(days=age):
            candidates.append(digest)
    return {"status": "review-only", "protectedCount": len(keep), "untaggedCandidates": sorted(candidates)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("cost", "retention"))
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        require(args.report.suffix == ".json" and args.report.is_file() and args.report.stat().st_size <= 4 * 1024 * 1024, "Expected bounded sanitized JSON.")
        report = json.loads(args.report.read_bytes())
        print(json.dumps(audit(report) if args.mode == "cost" else retention(report, datetime.now(UTC)), indent=2))
    except OSError, ValueError, TypeError, KeyError, ArithmeticError:
        raise SystemExit("Incomplete or invalid cost/retention evidence.") from None
