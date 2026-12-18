"""The Finances tab's chart data, worked out here so the browser only draws it.

A missing figure or ratio is None, which Chart.js draws as a gap: never as zero, never joined
across. Periods run oldest first, as a chart reads left to right. Figures are charted in one
currency only, the newest period's: a period filed in another is left out of the chart, and named.
Ratios that are multiples (current ratio, debt to equity) and ratios that are percentages (margins,
growth) get an axis each, so neither flattens the other.
"""

from decimal import Decimal
from typing import Any

from verikyb.finance.ratios import Ratios
from verikyb.models import Figure, FinancialYear

FIGURE_SERIES = {"revenue": "Revenue", "operating_profit": "Operating profit", "net_income": "Net income", "equity": "Equity"}
MULTIPLES = {"current_ratio": "Current ratio", "debt_to_equity": "Debt to equity"}
PERCENTAGES = {"operating_margin": "Operating margin", "net_margin": "Net margin", "revenue_growth": "Revenue growth"}


def figures_chart(years: list[FinancialYear]) -> dict[str, Any] | None:
    """`years` newest first, as the tab lists them; None when there is nothing to draw."""
    if not years:
        return None
    currency = years[0].currency
    periods = [year for year in reversed(years) if year.currency == currency]
    datasets = [{"label": label, "data": [_figure(getattr(year, name)) for year in periods]} for name, label in FIGURE_SERIES.items()]
    return {
        "currency": currency,
        "labels": [year.period_end.isoformat() for year in periods],
        "datasets": [d for d in datasets if any(v is not None for v in d["data"])],
        "not_filed": [d["label"] for d in datasets if all(v is None for v in d["data"])],  # in no period: said, not drawn as an empty series
        "left_out": [f"{year.period_end} ({year.currency})" for year in years if year.currency != currency],
    }


def ratios_chart(ratios: list[Ratios]) -> dict[str, Any] | None:
    """`ratios` newest first; percentages as percent (0.0644 is 6.44)."""
    if not ratios:
        return None
    periods = list(reversed(ratios))
    datasets = [{"label": label, "axis": "times", "data": [_number(getattr(r, name)) for r in periods]} for name, label in MULTIPLES.items()]
    datasets += [{"label": label, "axis": "percent", "data": [_number(getattr(r, name), 100) for r in periods]} for name, label in PERCENTAGES.items()]
    drawn = [d for d in datasets if any(v is not None for v in d["data"])]
    if not drawn:
        return None
    return {"labels": [r.period_end.isoformat() for r in periods], "datasets": drawn, "not_computed": [d["label"] for d in datasets if d not in drawn]}


def _figure(figure: Figure | None) -> float | None:
    return None if figure is None else float(figure.value)


def _number(value: Decimal | None, scale: int = 1) -> float | None:
    return None if value is None else round(float(value * scale), 4)
