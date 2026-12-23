"""The ownership graph and the finance charts: each has a table beside it with the same data; a
missing figure is a gap (null), never a zero; the data cannot break out of its attribute."""

import html
import json
import re
from datetime import date
from decimal import Decimal

import pytest
from flask import Flask
from flask.testing import FlaskClient

from verikyb.finance.ratios import Ratios
from verikyb.graph.profile import Profile, profile
from verikyb.models import Figure, FinancialYear
from verikyb.settings import Settings
from verikyb.web.app import create_app
from verikyb.web.charts import figures_chart, ratios_charts

from .conftest import sign_in
from .test_customers import _case, _render

ATTRIBUTE = r"{name}='([^']*)'"


def _year(end: str, currency: str = "GBP", **figures: int | None) -> FinancialYear:
    return FinancialYear(period_end=date.fromisoformat(end), currency=currency, **{k: Figure(value=Decimal(v), source_element=f"uk-core:{k}", evidence_id=f"ch_accounts:1:{end}") for k, v in figures.items() if v is not None})


def _attribute(page: str, name: str) -> object:
    """The JSON in a single-quoted data attribute, as the browser reads it back."""
    found = re.search(ATTRIBUTE.format(name=name), page)
    assert found, f"no {name} attribute"
    return json.loads(html.unescape(found.group(1)))


@pytest.fixture(scope="module")
def app() -> Flask:
    return create_app(Settings())


# The chart data


def test_a_missing_figure_is_a_gap_never_a_zero_and_periods_run_oldest_first() -> None:
    years = [_year("2024-03-31", revenue=420, equity=110), _year("2023-03-31", revenue=None, equity=0), _year("2022-03-31", revenue=300, equity=90)]  # newest first, as the tab lists them

    chart = figures_chart(years)

    assert chart is not None
    assert chart["labels"] == ["2022-03-31", "2023-03-31", "2024-03-31"]
    series = {d["label"]: d["data"] for d in chart["datasets"]}
    assert series["Revenue"] == [300.0, None, 420.0]  # the missing year is a gap
    assert series["Equity"] == [90.0, 0.0, 110.0]  # a filed zero is a zero
    assert chart["not_filed"] == ["Operating profit", "Net income"]  # said, not drawn as empty series
    assert "Operating profit" not in series


def test_figures_in_another_currency_are_left_out_of_the_chart_and_named() -> None:
    chart = figures_chart([_year("2024-12-31", "USD", revenue=5), _year("2023-12-31", "GBP", revenue=4), _year("2022-12-31", "USD", revenue=3)])

    assert chart is not None
    assert (chart["currency"], chart["labels"]) == ("USD", ["2022-12-31", "2024-12-31"])
    assert chart["left_out"] == ["2023-12-31 (GBP)"]


def test_multiples_and_percentages_get_a_chart_each_and_keep_their_gaps() -> None:
    ratios = [
        Ratios(period_end=date(2024, 3, 31), current_ratio=Decimal("1.5"), debt_to_equity=None, operating_margin=Decimal("0.0644"), net_margin=None, revenue_growth=Decimal("0.4")),
        Ratios(period_end=date(2023, 3, 31), current_ratio=None, debt_to_equity=None, operating_margin=Decimal("-0.02"), net_margin=None, revenue_growth=None),
    ]

    drawn = ratios_charts(ratios)

    assert drawn is not None
    assert [chart["labels"] for chart in drawn["charts"]] == [["2023-03-31", "2024-03-31"]] * 2
    series = {chart["unit"]: {d["label"]: d["data"] for d in chart["datasets"]} for chart in drawn["charts"]}
    assert series == {"times": {"Current ratio": [None, 1.5]}, "%": {"Operating margin": [-2.0, 6.44], "Revenue growth": [None, 40.0]}}
    assert drawn["not_computed"] == ["Debt to equity", "Net margin"]


def test_a_chart_of_the_ratios_with_nothing_to_draw_is_left_out_and_its_series_named() -> None:
    drawn = ratios_charts([Ratios(period_end=date(2024, 3, 31), current_ratio=Decimal("1.5"), debt_to_equity=Decimal("0.4"), operating_margin=None, net_margin=None, revenue_growth=None)])

    assert drawn is not None
    assert [chart["unit"] for chart in drawn["charts"]] == ["times"]
    assert drawn["not_computed"] == ["Operating margin", "Net margin", "Revenue growth"]


def test_a_series_keeps_its_colour_whatever_is_drawn_beside_it() -> None:
    every = figures_chart([_year("2024-03-31", revenue=1, operating_profit=1, net_income=1, equity=1)])
    some = figures_chart([_year("2024-03-31", net_income=1)])
    ratios = ratios_charts([Ratios(period_end=date(2024, 3, 31), current_ratio=None, debt_to_equity=Decimal(1), operating_margin=None, net_margin=Decimal(1), revenue_growth=Decimal(1))])

    assert every is not None
    assert some is not None
    assert ratios is not None
    colours = {d["label"]: d["colour"] for d in every["datasets"]}
    assert sorted(colours.values()) == [0, 1, 2, 3]
    assert {d["label"]: d["colour"] for d in some["datasets"]} == {"Net income": colours["Net income"]}
    # The two ratio charts stand side by side, so no colour means one thing in one and another in the other.
    assert [d["colour"] for chart in ratios["charts"] for d in chart["datasets"]] == [1, 3, 4]


def test_nothing_to_draw_is_no_chart() -> None:
    nothing = Ratios(period_end=date(2024, 3, 31), current_ratio=None, debt_to_equity=None, operating_margin=None, net_margin=None, revenue_growth=None)

    assert (figures_chart([]), ratios_charts([]), ratios_charts([nothing])) == (None, None, None)


# On the page: each beside its table


def test_each_chart_carries_its_data_and_points_at_its_table(app: Flask) -> None:
    exported = _case("hollin_bay_model_report")  # with multiples and with percentages
    years = sorted(exported.detail.case.financials, key=lambda y: y.period_end, reverse=True)
    ratios = ratios_charts(sorted(exported.detail.case.ratios, key=lambda r: r.period_end, reverse=True))
    assert ratios is not None

    page = _render(app, exported, "finances")

    canvases = re.findall(r'<canvas [^>]*aria-describedby="([^"]+)"\s+data-kind="(\w+)"', page)
    assert canvases == [("figures-table", "figures"), ("ratios-table", "ratios"), ("ratios-table", "ratios")]
    assert all(f'id="{table}"' in page for table, _ in canvases)  # every chart has its table
    figures = _attribute(page.split('data-kind="figures"')[1], "data-chart")
    assert figures == json.loads(json.dumps(figures_chart(years)))
    assert [_attribute(part, "data-chart") for part in page.split('data-kind="ratios"')[1:]] == json.loads(json.dumps(ratios["charts"]))
    assert 'aria-label="Operating margin, Net margin, Revenue growth by period, oldest first. The table below has the same numbers."' in page


def test_what_the_charts_leave_out_is_said_under_them(app: Flask) -> None:
    exported = _case("calder_finch_submitted")
    years = [_year("2024-12-31", "USD", revenue=5), _year("2023-12-31", "GBP", revenue=4)]
    ratios = [Ratios(period_end=date(2024, 12, 31), current_ratio=Decimal("1.5"), debt_to_equity=None, operating_margin=None, net_margin=None, revenue_growth=None)]
    detail = exported.detail.model_copy(update={"case": exported.detail.case.model_copy(update={"financials": years, "ratios": ratios})})

    page = _render(app, exported.model_copy(update={"detail": detail}), "finances")

    assert "Not drawn, as no period gives it: Operating profit, Net income, Equity." in page
    assert "Not drawn, as filed in another currency than USD: 2023-12-31 (GBP)." in page
    assert "Not drawn, as no period's figures allow it: Debt to equity, Operating margin, Net margin, Revenue growth." in page


def test_the_graph_carries_the_profile_and_has_its_table(app: Flask) -> None:
    exported = _case("quillon_sent_back")

    page = _render(app, exported, "profile")

    assert Profile.model_validate(_attribute(page, "data-hierarchy")) == profile(exported.detail.case)
    assert 'id="hierarchy-table"' in page
    links = re.findall(r"<tr><td>", page.split('id="hierarchy-table"')[1].split("</table>")[0])
    assert len(links) == len(profile(exported.detail.case).links)  # the table has every link the graph draws


def test_a_hostile_name_stays_inside_the_graphs_attribute(app: Flask) -> None:
    exported = _case("quillon_sent_back")
    case = exported.detail.case
    assert case.ownership is not None
    hostile = "Evil' onmouseover='alert(1)' <script>alert(2)</script>"
    parties = [p.model_copy(update={"name": hostile}) if p.kind == "person" else p for p in case.ownership.parties]
    detail = exported.detail.model_copy(update={"case": case.model_copy(update={"ownership": case.ownership.model_copy(update={"parties": parties})})})

    page = _render(app, exported.model_copy(update={"detail": detail}), "profile")

    assert "<script>alert(2)</script>" not in page
    assert "onmouseover='alert" not in page
    assert any(node["label"] == hostile for node in _attribute(page, "data-hierarchy")["nodes"])  # type: ignore[index]


def test_a_company_without_figures_draws_no_chart(app: Flask) -> None:
    page = _render(app, _case("nonexistent_not_found"), "finances")

    assert "<canvas" not in page
    assert "No financial statements were found" in page


# The scripts


def test_pages_that_draw_nothing_load_no_library_and_the_script_is_served(web: FlaskClient) -> None:
    sign_in(web, "analyst-1")
    pages = web.get("/customers/").text + web.get("/due-diligence/").text

    assert "cytoscape" not in pages
    assert "chart.js" not in pages
    script = web.get("/static/customers.js")
    assert script.status_code == 200
    code = script.text
    assert "data: series.data" in code  # passed through: null stays null
    assert 'locale = "en-GB"' in code  # the axis writes its numbers as the table does, whatever the browser's own way
    assert 'notation: "standard", maximumSignificantDigits: 6' in code  # and a small part of a cent as an amount, not as 0
    assert "yAxisID" not in code  # one scale to a chart: on two, lines cross where nothing does
    assert ".innerHTML" not in code
    assert 'typeof cytoscape !== "undefined"' in code  # no library, no graph: the table stays


def test_the_workspace_loads_the_libraries_after_htmx(app: Flask) -> None:
    page = _render(app, _case("calder_finch_submitted"), "finances")
    head = page.split("</head>")[0]

    order = [head.index(name) for name in ("htmx.org@2.0.11", "cytoscape@3.34.3", "chart.js@4.5.1", "/static/customers.js")]
    assert order == sorted(order)  # deferred scripts run in order: htmx first, ours last
    assert head.count('integrity="sha384-') == 5  # Bootstrap, htmx, its SSE extension, Cytoscape, Chart.js
