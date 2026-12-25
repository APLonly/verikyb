"""Evaluate a synthetic availability SLI against an explicitly chosen SLO."""

import argparse
import json
from decimal import Decimal


def evaluate(good, bad, expected, objective):
    if not all(type(n) is int and n >= 0 for n in (good, bad, expected)) or expected <= 0 or good + bad > expected:
        raise ValueError("Invalid observation counts.")
    slo = Decimal(str(objective))
    if not slo.is_finite() or not Decimal(0) < slo < Decimal(100):
        raise ValueError("Availability objective must be between zero and 100 percent.")
    missing = expected - good - bad
    budget = Decimal(expected) * (Decimal(1) - slo / 100)
    consumed = Decimal(bad + missing)
    # Confirmed failures alone can use up the budget, even when samples are missing.
    if bad > budget:
        status = "budget-exhausted"
    elif missing:
        status = "insufficient-coverage"
    else:
        status = "within-budget"
    observed = Decimal(good) * 100 / Decimal(good + bad) if good + bad else None
    return {
        "objectivePercent": float(slo),
        "expectedSamples": expected,
        "successfulSamples": good,
        "failedSamples": bad,
        "missingSamples": missing,
        "observedAvailabilityPercent": float(observed) if observed is not None else None,
        "conservativeAvailabilityPercent": float(Decimal(good) * 100 / Decimal(expected)),
        "errorBudgetSamples": float(budget),
        "remainingBudgetSamples": float(budget - consumed),
        "burnRate": float(consumed / budget),
        "status": status,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--good", type=int, required=True)
    parser.add_argument("--bad", type=int, required=True)
    parser.add_argument("--expected", type=int, required=True)
    parser.add_argument("--objective", required=True, help="Reviewed availability percent, e.g. 99.5")
    args = parser.parse_args()
    try:
        print(json.dumps(evaluate(args.good, args.bad, args.expected, args.objective), indent=2))
    except ValueError, ArithmeticError:
        raise SystemExit("Invalid SLI observation or objective.") from None
