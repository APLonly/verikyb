from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from verikyb.finance.ratios import compute_ratios
from verikyb.models import Figure, FinancialYear

FIGURES = ("revenue", "operating_profit", "net_income", "total_liabilities", "current_assets", "current_liabilities", "equity")


def year(period_end: str, currency: str = "GBP", **values: str | None) -> FinancialYear:
    """A year with the given figures; a figure left out, or None, was not filed."""
    figures = {name: Figure(value=Decimal(value), source_element=f"uk-core:{name}", evidence_id=f"companies_house:01234567:{period_end}") for name, value in values.items() if value is not None}
    return FinancialYear(period_end=date.fromisoformat(period_end), currency=currency, **figures)


FULL = {
    "revenue": "1250000",
    "operating_profit": "100000",
    "net_income": "80500.50",
    "total_liabilities": "25600",
    "current_assets": "150000",
    "current_liabilities": "60000",
    "equity": "144400",
}


def test_ratios_are_exact_decimals_to_four_places() -> None:
    [ratios] = compute_ratios([year("2025-03-31", **FULL)])

    assert ratios.current_ratio == Decimal("2.5000")
    assert ratios.debt_to_equity == Decimal("0.1773")  # 25,600 / 144,400 = 0.177285...
    assert ratios.operating_margin == Decimal("0.0800")
    assert ratios.net_margin == Decimal("0.0644")  # 80,500.50 / 1,250,000 = 0.06440...
    assert all(isinstance(getattr(ratios, name), Decimal) for name in ("current_ratio", "debt_to_equity", "net_margin"))


def test_halves_round_up() -> None:
    [ratios] = compute_ratios([year("2025-03-31", revenue="20000", net_income="1")])  # 0.00005

    assert ratios.net_margin == Decimal("0.0001")


def test_revenue_growth_compares_each_year_with_the_one_before() -> None:
    years = [year("2025-03-31", revenue="1250000"), year("2024-03-31", revenue="1000000"), year("2023-03-31", revenue="1250000")]

    assert [r.revenue_growth for r in compute_ratios(years)] == [Decimal("0.2500"), Decimal("-0.2000"), None]


@pytest.mark.parametrize("missing", FIGURES)
def test_a_missing_input_gives_a_missing_ratio_never_zero(missing: str) -> None:
    [ratios] = compute_ratios([year("2025-03-31", **(FULL | {missing: None}))])

    expected_missing = {
        "revenue": {"operating_margin", "net_margin"},
        "operating_profit": {"operating_margin"},
        "net_income": {"net_margin"},
        "total_liabilities": {"debt_to_equity"},
        "current_assets": {"current_ratio"},
        "current_liabilities": {"current_ratio"},
        "equity": {"debt_to_equity"},
    }[missing]
    values = ratios.model_dump(exclude={"period_end", "revenue_growth"})
    assert {name for name, value in values.items() if value is None} == expected_missing


@pytest.mark.parametrize("zero", ["revenue", "current_liabilities", "equity"])
def test_a_zero_denominator_gives_a_missing_ratio(zero: str) -> None:
    [ratios] = compute_ratios([year("2025-03-31", **(FULL | {zero: "0"}))])

    assert None in ratios.model_dump(exclude={"period_end", "revenue_growth"}).values()


def test_negative_equity_keeps_its_sign_in_debt_to_equity() -> None:
    [ratios] = compute_ratios([year("2025-03-31", total_liabilities="200000", equity="-50000")])

    assert ratios.debt_to_equity == Decimal("-4.0000")  # negative equity, not low debt


def test_margins_on_revenue_that_is_not_positive_mean_nothing() -> None:
    [ratios] = compute_ratios([year("2025-03-31", revenue="-1000", net_income="500")])

    assert ratios.net_margin is None


@pytest.mark.parametrize(
    ("latest", "previous"),
    [
        (year("2025-03-31", revenue="100"), year("2023-03-31", revenue="80")),  # a year is missing
        (year("2025-03-31", revenue="100"), year("2024-09-30", revenue="80")),  # the year end moved
        (year("2025-03-31", revenue="100"), year("2024-03-31", "USD", revenue="80")),  # another currency
        (year("2025-03-31", revenue="100"), year("2024-03-31", revenue="0")),  # nothing to grow from
        (year("2025-03-31", revenue="100"), year("2024-03-31", revenue=None)),  # not filed
        (year("2025-03-31", revenue=None), year("2024-03-31", revenue="80")),
    ],
)
def test_growth_is_only_against_the_same_currency_one_year_earlier(latest: FinancialYear, previous: FinancialYear) -> None:
    assert compute_ratios([latest, previous])[0].revenue_growth is None


def test_a_year_end_that_falls_on_a_weekend_still_counts_as_a_year() -> None:
    """Some companies end their year on the last Saturday of a month: 364 or 371 days apart."""
    years = [year("2025-03-29", revenue="110"), year("2024-03-30", revenue="100")]

    assert compute_ratios(years)[0].revenue_growth == Decimal("0.1000")


def test_no_years_no_ratios() -> None:
    assert compute_ratios([]) == []


def test_ratios_never_ask_a_model() -> None:
    source = (Path(__file__).resolve().parents[2] / "src" / "verikyb" / "finance" / "ratios.py").read_text(encoding="utf-8")

    assert "verikyb.llm" not in source
