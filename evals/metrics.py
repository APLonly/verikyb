"""Evaluation metrics: plain functions over what runs produced and what was expected.

- Precision = true positives / all predicted; recall = true positives / all expected. Both pool
  every case (micro-averaging), so a case with more owners or matches weighs more.
- A rate is the share of cases that pass.
- Recall@k is the share of queries with a relevant item among the first k results; MRR is the mean
  of 1 / (rank of the first relevant result), counting 0 when none is ranked.
- Percentiles use the nearest-rank method: p95 is the value at or above 95% of the values.

Each returns None when there is nothing to measure, which the report shows as not measured, never
as 0 (or as a perfect 1).
"""

import math
from collections.abc import Iterable

Ranking = tuple[list[str], set[str]]  # results in rank order, and the relevant ones


def precision_recall(cases: Iterable[tuple[set[str], set[str]]]) -> tuple[float | None, float | None]:
    """(precision, recall) over (predicted, expected) pairs."""
    hits = predicted = expected = 0
    for found, wanted in cases:
        hits += len(found & wanted)
        predicted += len(found)
        expected += len(wanted)
    return (hits / predicted if predicted else None, hits / expected if expected else None)


def rate(outcomes: Iterable[bool]) -> float | None:
    values = list(outcomes)
    return sum(values) / len(values) if values else None


def recall_at_k(rankings: Iterable[Ranking], k: int) -> float | None:
    return rate(bool(set(results[:k]) & relevant) for results, relevant in rankings)


def mrr(rankings: Iterable[Ranking]) -> float | None:
    reciprocal = [next((1 / rank for rank, item in enumerate(results, 1) if item in relevant), 0.0) for results, relevant in rankings]
    return sum(reciprocal) / len(reciprocal) if reciprocal else None


def percentile(values: Iterable[float], q: float) -> float | None:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q / 100 * len(ordered)) - 1)] if ordered else None
