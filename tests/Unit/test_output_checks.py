"""The critic's checks: claims must cite evidence in the case file, and every number a claim states
must be backed by what it cites; an insight's numbers must match what was computed for the period
it names, in its figures and its words."""

import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from verikyb.case import CaseState
from verikyb.finance.ratios import Ratios
from verikyb.graph.ownership import Holding, OwnershipAnalysis, Party
from verikyb.guardrails.output_checks import Computed, backing, claim_problem, insight_problem, insight_text_problem, supported
from verikyb.models import CitedFigure, Claim, Evidence, Figure, FinancialYear, Insight, InsightKind, KYBRequest, OwnershipEdge, OwnershipKind, PartyKind, Source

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


# Numbers backed by what a claim cites

PROFILE, ACCOUNTS, OWNERS = "companies_house:99000106:profile", "companies_house:99000106:accounts", "companies_house:99000106:owners"
NEWS = ["news:search:hollin-bay", "news:search:ana-silva", "news:search:tomas-varga"]


def _case() -> CaseState:
    """Hollin Bay: a profile, two years of accounts with their ratios, and an owner at 50-75%."""

    def year(end: str, revenue: int, profit: int) -> FinancialYear:
        figure = lambda value: Figure(value=Decimal(value), source_element="uk-core:x", evidence_id=ACCOUNTS)  # noqa: E731
        return FinancialYear(period_end=date.fromisoformat(end), currency="GBP", revenue=figure(revenue), net_income=figure(profit))

    excerpts = {PROFILE: "Hollin Bay Money Ltd (99000106), active, incorporated 2018-11-27; accounts overdue: True, next due 2026-06-30", ACCOUNTS: "Filed accounts covering periods ending 2024-03-31, 2025-03-31", OWNERS: "Ana Silva holds 50-75% of Hollin Bay Money Ltd"} | dict.fromkeys(
        NEWS, "0 articles"
    )
    edge = OwnershipEdge(owner_id="as", owner_kind=PartyKind.PERSON, owned_id="c", kind=OwnershipKind.SHARES, min_pct=50, max_pct=75, evidence_ids=[OWNERS])
    holding = Holding(party_id="as", name="Ana Silva", kind=PartyKind.PERSON, min_pct=50, max_pct=75, exact=False, control_only=False, through_cycle=False, layers=1, status="ubo", paths=[["Ana Silva", "Hollin Bay Money Ltd"]])  # type: ignore[arg-type]
    return CaseState(
        request=KYBRequest(request_id="KYB-01", customer_name="Hollin Bay Money Ltd", jurisdiction="GB", created_by="analyst-1", created_at=datetime.now(UTC)),
        evidence=[Evidence(evidence_id=i, request_id="KYB-01", source=Source(i.split(":")[0]), locator=i, excerpt=text, retrieved_at=datetime.now(UTC)) for i, text in excerpts.items()],
        financials=[year("2025-03-31", 4815200, 488700), year("2024-03-31", 3902750, 312000)],
        ratios=[Ratios(period_end=date(2025, 3, 31), current_ratio=None, debt_to_equity=None, operating_margin=None, net_margin=Decimal("0.1015"), revenue_growth=Decimal("0.2338"))],
        ownership=OwnershipAnalysis(
            customer_id="c", threshold_pct=25, parties=[Party(party_id="c", name="Hollin Bay Money Ltd", kind=PartyKind.ENTITY), Party(party_id="as", name="Ana Silva", kind=PartyKind.PERSON)], edges=[edge], holdings=[holding], cycles=[], depth=1, shared_addresses=[], untraced=[]
        ),
    )


@pytest.mark.parametrize(
    ("text", "cited"),
    [
        ("Hollin Bay Money Ltd is registered under 99000106, incorporated 27 November 2018.", [PROFILE]),  # a date written another way
        ("Accounts are overdue; they were due on 30 June 2026.", [PROFILE]),
        ("Revenue was 4,815,200 GBP in the year to 31 March 2025.", [ACCOUNTS]),  # a filed figure, citing its record
        ("Revenue grew to £4.8 million.", [ACCOUNTS]),  # at the precision written
        ("Revenue grew to about £5m.", [ACCOUNTS]),
        ("Revenue was about 4,800,000 GBP.", [ACCOUNTS]),  # trailing zeros: a rounded amount
        ("The net margin was 10.2% and revenue grew 23%.", [ACCOUNTS]),  # that period's ratios, as percentages
        ("Ana Silva holds 50-75%.", [OWNERS]),
        ("No adverse news was found in 3 news searches.", NEWS),  # the count of what it cites
        ("The company is authorised and active.", [PROFILE]),  # no number to check
    ],
)
def test_a_number_backed_by_what_the_claim_cites_passes(text: str, cited: list[str]) -> None:
    assert claim_problem(Claim(text=text, evidence_ids=cited), backing(_case())) is None


@pytest.mark.parametrize(
    ("text", "cited", "problem"),
    [
        ("Revenue was 4,815,200 GBP in 2025.", [PROFILE], "its cited evidence does not give 4815200"),  # true, but citing the wrong record
        ("Revenue grew to £6 million.", [ACCOUNTS], "its cited evidence does not give 6 million"),
        ("Revenue was 5,100,000 GBP.", [ACCOUNTS], "its cited evidence does not give 5100000"),  # invented
        ("The net margin was 14%.", [ACCOUNTS], "does not give 14"),
        ("Ana Silva holds 80%.", [OWNERS], "does not give 80"),
        ("Ana Silva holds 50-75%.", [PROFILE], "does not give 50, 75"),  # the band, from a record that does not show it
        ("Incorporated in 2019.", [PROFILE], "does not give 2019"),
        ("Incorporated in 2020.", [PROFILE], "does not give 2020"),  # a year is exact, trailing zero or not
        ("Registered under 99000106.", ["invented:id"], "it cites evidence that is not in the case file (invented:id)"),
        ("Registered under 99000106.", [], "it cites no evidence"),
    ],
)
def test_a_claim_citing_missing_or_wrong_evidence_is_rejected(text: str, cited: list[str], problem: str) -> None:
    found = claim_problem(Claim(text=text, evidence_ids=cited), backing(_case()))

    assert found is not None
    assert problem in found


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("Revenue rose to 4.8m in the year to March 2025.", None),  # its figure, rounded
        ("Revenue rose 23% to 4.8m.", None),  # the growth ratio its evidence stands behind
        ("Revenue rose 40% to 4.8m.", "its text states 40"),
        ("Revenue rose to 9.1m.", "its text states 9.1m"),
    ],
)
def test_the_numbers_in_an_insights_words_are_backed_as_well_as_its_figures(text: str, problem: str | None) -> None:
    insight = Insight(insight_id="INS-1", kind=InsightKind.REVENUE_TREND, text=text, figures=[CitedFigure(name="revenue", period_end=date(2025, 3, 31), value=Decimal(4815200))], evidence_ids=[ACCOUNTS])

    found = insight_text_problem(insight, backing(_case()))

    assert found is None if problem is None else (found is not None and problem in found)


def test_every_claim_in_every_exported_case_is_backed_by_its_evidence() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "web"))
    try:
        from export_cases import CASES, ExportedCase  # type: ignore[import-not-found]
    finally:
        sys.path.pop(0)
    for path in sorted(CASES.glob("*.json")):
        case = ExportedCase.model_validate_json(path.read_text(encoding="utf-8")).detail.case
        backed = backing(case)
        for claim in (claim for section in (case.report.sections if case.report else []) for claim in section.claims):
            assert claim_problem(claim, backed) is None, (path.stem, claim.text, claim_problem(claim, backed))


@pytest.mark.anyio
async def test_the_critic_removes_a_claim_citing_the_wrong_record_and_an_insight_overstating_its_figure() -> None:
    from types import SimpleNamespace

    from verikyb.agents import critic
    from verikyb.models import Report, ReportSection

    true_claim = Claim(text="Revenue was 4,815,200 GBP in the year to 31 March 2025.", evidence_ids=[ACCOUNTS])
    wrong_record = Claim(text="Revenue was 4,815,200 GBP.", evidence_ids=[PROFILE])
    figure = CitedFigure(name="revenue", period_end=date(2025, 3, 31), value=Decimal(4815200))
    insights = [Insight(insight_id=f"INS-{n}", kind=InsightKind.REVENUE_TREND, text=text, figures=[figure], evidence_ids=[ACCOUNTS]) for n, text in ((1, "Revenue rose 23% to 4.8m."), (2, "Revenue doubled to 9.6m."))]
    case = _case().model_copy(update={"report": Report(request_id="KYB-01", version=1, generated_at=datetime.now(UTC), summary="s", sections=[ReportSection(title="Financials", claims=[true_claim, wrong_record])]), "insights": insights})

    checked = await critic.run(case, SimpleNamespace(audit=SimpleNamespace(record=lambda *args, **kwargs: None)))  # type: ignore[arg-type]

    assert [c.text for s in checked["report"].sections for c in s.claims] == [true_claim.text]
    assert [i.insight_id for i in checked["insights"]] == ["INS-1"]
    assert checked["critic_notes"] == [
        "Removed from 'Financials', as its cited evidence does not give 4815200: Revenue was 4,815,200 GBP.",
        "Removed insight 'Revenue doubled to 9.6m.': its text states 9.6m, which neither its figures nor its evidence give",
    ]
