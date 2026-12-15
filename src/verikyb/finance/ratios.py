"""Financial ratios, computed in code from reported figures; the LLM never does arithmetic.

    current ratio     = current assets / current liabilities
    debt to equity    = total liabilities / equity
    operating margin  = operating profit / revenue
    net margin        = net income / revenue
    revenue growth    = (revenue this year - revenue last year) / revenue last year

A ratio is None when an input is missing or it would mean nothing: never estimated. That is a
denominator of zero; a margin or growth on revenue that is not positive; growth against a period
that is not the year before (a missing year, or a changed year end) or in another currency.
Debt to equity is kept when equity is negative: the negative ratio means negative equity, not low
debt.
"""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from verikyb.models import DomainModel, Figure, FinancialYear

PLACES = Decimal("0.0001")
YEAR_APART = range(335, 396)  # days between two period ends that are one year apart


class Ratios(DomainModel):
    """One period's ratios, as fractions: a net margin of 0.0644 is 6.44%."""

    period_end: date
    current_ratio: Decimal | None
    debt_to_equity: Decimal | None
    operating_margin: Decimal | None
    net_margin: Decimal | None
    revenue_growth: Decimal | None


def compute_ratios(years: list[FinancialYear]) -> list[Ratios]:
    """`years` newest first, as the providers return them; growth compares with the year after."""
    return [_ratios(year, years[number + 1] if number + 1 < len(years) else None) for number, year in enumerate(years)]


def _ratios(year: FinancialYear, previous: FinancialYear | None) -> Ratios:
    return Ratios(
        period_end=year.period_end,
        current_ratio=_divide(year.current_assets, year.current_liabilities, positive=True),
        debt_to_equity=_divide(year.total_liabilities, year.equity),
        operating_margin=_divide(year.operating_profit, year.revenue, positive=True),
        net_margin=_divide(year.net_income, year.revenue, positive=True),
        revenue_growth=_growth(year, previous),
    )


def _divide(numerator: Figure | None, denominator: Figure | None, *, positive: bool = False) -> Decimal | None:
    """`positive`: the denominator must be above zero to mean anything (revenue, liabilities)."""
    if numerator is None or denominator is None or denominator.value == 0:
        return None
    if positive and denominator.value < 0:
        return None
    return _rounded(numerator.value / denominator.value)


def _growth(year: FinancialYear, previous: FinancialYear | None) -> Decimal | None:
    if previous is None or previous.currency != year.currency:
        return None
    if (year.period_end - previous.period_end).days not in YEAR_APART:
        return None
    current, last = year.revenue, previous.revenue
    if current is None or last is None or last.value <= 0:
        return None
    return _rounded((current.value - last.value) / last.value)


def _rounded(value: Decimal) -> Decimal:
    return value.quantize(PLACES, rounding=ROUND_HALF_UP)
