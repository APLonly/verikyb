"""The critic's checks: claims must cite evidence in the case file, and an insight's numbers must
match what was computed for the period it names."""

from datetime import date
from decimal import Decimal

import pytest

from verikyb.guardrails.output_checks import Computed, insight_problem, supported
from verikyb.models import CitedFigure, Claim, Insight, InsightKind

KNOWN = {"companies_house:99000106:profile", "ch_accounts:2025"}
COMPUTED: Computed = {("revenue", "2025-03-31"): Decimal(4815200), ("net_margin", "2025-03-31"): Decimal("0.1015"), ("revenue_growth", "2024-03-31"): Decimal(0)}


@pytest.mark.parametrize(
    ("evidence_ids", "expected"),
    [
        (["companies_house:99000106:profile"], True),
        (["companies_house:99000106:profile", "ch_accounts:2025"], True),
        ([], False),  # cites nothing
        (["invented:id"], False),
        (["companies_house:99000106:profile", "invented:id"], False),  # one unknown ID is enough
    ],
)
def test_a_claim_is_supported_only_by_evidence_in_the_case(evidence_ids: list[str], expected: bool) -> None:
    assert supported(Claim(text="x", evidence_ids=evidence_ids), KNOWN) is expected


def _insight(*figures: tuple[str, str | None, str], evidence_ids: tuple[str, ...] = ("ch_accounts:2025",)) -> Insight:
    cited = [CitedFigure(name=name, period_end=date.fromisoformat(period) if period else None, value=Decimal(value)) for name, period, value in figures]
    return Insight(insight_id="INS-1", kind=InsightKind.REVENUE_TREND, text="x", figures=cited, evidence_ids=list(evidence_ids))


@pytest.mark.parametrize(
    "figures",
    [
        (),  # nothing quoted
        (("revenue", "2025-03-31", "4815200"),),
        (("revenue", "2025-03-31", "4800000"),),  # rounded in the text: within 0.5%
        (("net_margin", "2025-03-31", "0.1016"),),  # a ratio rounded to the last place
        (("revenue_growth", "2024-03-31", "0.0001"),),  # zero growth still allows the last place
    ],
)
def test_an_insight_quoting_computed_numbers_passes(figures: tuple[tuple[str, str | None, str], ...]) -> None:
    assert insight_problem(_insight(*figures), KNOWN, COMPUTED) is None


@pytest.mark.parametrize(
    ("figures", "problem"),
    [
        ((("revenue", "2025-03-31", "4700000"),), "differs from the computed 4815200"),  # 2.4% off
        ((("net_margin", "2025-03-31", "0.12"),), "differs from the computed 0.1015"),
        ((("revenue_growth", "2024-03-31", "0.05"),), "differs from the computed 0"),
        ((("revenue", "2024-03-31", "4815200"),), "no revenue was computed for 2024-03-31"),  # the wrong year
        ((("revenue", None, "4815200"),), "no revenue was computed for an unnamed period"),
        ((("ebitda", "2025-03-31", "1"),), "no ebitda was computed"),
        ((("revenue", "2025-03-31", "4815200"), ("net_margin", "2025-03-31", "0.5")), "net_margin"),  # every figure is checked
    ],
)
def test_an_insight_with_a_number_that_was_not_computed_is_refused(figures: tuple[tuple[str, str | None, str], ...], problem: str) -> None:
    found = insight_problem(_insight(*figures), KNOWN, COMPUTED)

    assert found is not None
    assert problem in found


def test_an_insight_citing_unknown_evidence_is_refused_and_named() -> None:
    found = insight_problem(_insight(evidence_ids=("ch_accounts:2025", "invented:id")), KNOWN, COMPUTED)

    assert found == "it cites evidence that is not in the case file (invented:id)"
