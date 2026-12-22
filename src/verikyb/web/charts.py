"""The Finances tab's chart data, worked out here so the browser only draws it.

A missing figure or ratio is None, which Chart.js draws as a gap: never as zero, never joined
across. Periods run oldest first, as a chart reads left to right. Figures are charted in one
currency only, the newest period's: a period filed in another is left out of the chart, and named.
Ratios that are multiples (current ratio, debt to equity) and ratios that are percentages (margins,
growth) get a chart each: on two scales in one chart, lines cross where nothing does.
"""

from collections.abc import Callable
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
    drawn, not_filed = _series(FIGURE_SERIES, lambda name: [_figure(getattr(year, name)) for year in periods])
    return {
        "currency": currency,
        "labels": [year.period_end.isoformat() for year in periods],
        "datasets": drawn,
        "not_filed": not_filed,
        "left_out": [f"{year.period_end} ({year.currency})" for year in years if year.currency != currency],
    }


def ratios_charts(ratios: list[Ratios]) -> dict[str, Any] | None:
    """`ratios` newest first: a chart of the multiples and one of the percentages (0.0644 is 6.44)."""
    periods = list(reversed(ratios))
    multiples, no_multiple = _series(MULTIPLES, lambda name: [_number(getattr(r, name)) for r in periods])
    percentages, no_percentage = _series(PERCENTAGES, lambda name: [_number(getattr(r, name), 100) for r in periods], first_colour=len(MULTIPLES))
    labels = [r.period_end.isoformat() for r in periods]
    charts = [{"unit": unit, "labels": labels, "datasets": drawn} for unit, drawn in (("times", multiples), ("%", percentages)) if drawn]
    return {"charts": charts, "not_computed": no_multiple + no_percentage} if charts else None


def _series(names: dict[str, str], values: Callable[[str], list[float | None]], first_colour: int = 0) -> tuple[list[dict[str, Any]], list[str]]:
    """The series with a value in some period, each in its own colour whatever is drawn beside it; and the
    names of the rest, which are said, not drawn as empty series."""
    every: list[dict[str, Any]] = [{"label": label, "colour": colour, "data": values(name)} for colour, (name, label) in enumerate(names.items(), first_colour)]
    drawn = [series for series in every if any(value is not None for value in series["data"])]
    return drawn, [series["label"] for series in every if series not in drawn]


def _figure(figure: Figure | None) -> float | None:
    return None if figure is None else float(figure.value)


def _number(value: Decimal | None, scale: int = 1) -> float | None:
    return None if value is None else round(float(value * scale), 4)
