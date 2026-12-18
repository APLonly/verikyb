"""The customer workspace: every tab for every demo company, through Flask on the real API; every
tab on every exported case file, in each state a request can be in; risks most severe first."""

import re
from pathlib import Path

import httpx
import pytest
import yaml
from flask import Flask, render_template
from flask.testing import FlaskClient
from flask_login import login_user

from verikyb.config import load_demo_set, load_high_risk_countries
from verikyb.finance.concentration import concentration
from verikyb.graph.profile import profile
from verikyb.models import FIGURES, WORKSPACE_TABS, FlagStatus, Persona, RiskFlag, RiskLevel, Workspace, most_severe_first
from verikyb.settings import Settings
from verikyb.web.api_client import ApiClient
from verikyb.web.app import create_app
from verikyb.web.charts import figures_chart, ratios_chart
from verikyb.web.users import DEMO_USERS

from .conftest import WEB_SETTINGS, finished, sign_in
from .export_cases import CASES, SCENARIOS, ExportedCase

ROOT = Path(__file__).resolve().parents[2]
TABS = WORKSPACE_TABS[Workspace.CUSTOMER]
FATF = load_high_risk_countries(ROOT / "config")
SEVERITY_BADGE = re.compile(r'<span class="badge risk-(high|medium|low)">')


def demo_companies() -> list[tuple[str, str, str]]:
    """The 16 demo customers: 6 real UK firms, 6 synthetic UK and 4 synthetic Indian companies."""
    world = yaml.safe_load((ROOT / "data" / "synthetic" / "companies.yaml").read_text(encoding="utf-8"))
    real = [(firm.name, "GB", firm.company_number) for firm in load_demo_set(ROOT / "config").real_firms]
    uk = [(c["name"], "GB", c["number"]) for c in world["uk_companies"] if c.get("customer")]
    india = [(c["name"], "IN", c["cin"]) for c in world["india_companies"]]
    return real + uk + india


# Every demo company, through the UI on the real API


def test_every_tab_renders_for_every_demo_company(web: FlaskClient, api: ApiClient) -> None:
    analyst = api.acting_as("analyst-1", Persona.ANALYST)
    companies = demo_companies()
    ids = [analyst.create_request(*company).case.request.request_id for company in companies]
    for request_id in ids:
        finished(analyst, request_id)
    sign_in(web, "reviewer-1")

    listed = web.get("/customers/").text
    for request_id, (name, _, _) in zip(ids, companies, strict=True):
        assert f'href="/customers/{request_id}/summary"' in listed
        for tab in TABS:
            page = web.get(f"/customers/{request_id}/{tab}")
            assert page.status_code == 200, (name, tab, page.text[-500:])
            assert 'aria-current="page"' in page.text
        risks = web.get(f"/customers/{request_id}/risks").text
        levels = [RiskLevel(level) for level in SEVERITY_BADGE.findall(risks.split("<tbody>")[1])]
        assert levels == sorted(levels, key=[RiskLevel.HIGH, RiskLevel.MEDIUM, RiskLevel.LOW].index), name  # most severe first
    assert len(ids) == 16


def test_the_list_searches_and_the_bare_url_goes_to_the_summary(web: FlaskClient, api: ApiClient) -> None:
    analyst = api.acting_as("analyst-1", Persona.ANALYST)
    for company in demo_companies()[6:8]:  # Larkfield and Quillon
        analyst.create_request(*company)
    sign_in(web, "analyst-1")

    found = web.get("/customers/?q=quillon").text
    moved = web.get("/customers/KYB-01")

    assert re.findall(r'href="/customers/(KYB-\d+)/summary"', found) == ["KYB-02"]
    assert "matching the search" in found
    assert (moved.status_code, moved.headers["Location"]) == (302, "/customers/KYB-01/summary")


@pytest.mark.parametrize("path", ["/customers/KYB-99/summary", "/customers/KYB-01/questionnaire", "/customers/kyb-01/summary"])
def test_an_address_that_is_not_a_customer_tab_is_a_404(web: FlaskClient, path: str) -> None:
    assert sign_in(web, "analyst-1").get(path).status_code == 404


def test_the_customer_pages_need_a_signed_in_user(web: FlaskClient) -> None:
    sent = web.get("/customers/KYB-01/profile")

    assert (sent.status_code, sent.headers["Location"]) == (302, "/login?next=%2Fcustomers%2FKYB-01%2Fprofile")


# Every tab on every exported case file


@pytest.fixture(scope="module")
def app() -> Flask:
    return create_app(Settings())


def _case(name: str) -> ExportedCase:
    return ExportedCase.model_validate_json((CASES / f"{name}.json").read_text(encoding="utf-8"))


def _render(app: Flask, exported: ExportedCase, tab: str, flags: list[RiskFlag] | None = None) -> str:
    """The tab as its view renders it, with the profile and the measures the API would compute."""
    detail = exported.detail
    case = detail.case
    hierarchy = profile(case)
    years = sorted(case.financials, key=lambda y: y.period_end, reverse=True)
    ratios = sorted(case.ratios, key=lambda r: r.period_end, reverse=True)
    open_flags = [f for f in most_severe_first(case.flags) if f.status is FlagStatus.OPEN]
    context = {
        "top_risks": open_flags[:3],
        "more_risks": max(0, len(open_flags) - 3),
        "latest": max(case.financials, key=lambda y: y.period_end, default=None),
        "profile": hierarchy,
        "names": {n.id: n.label for n in hierarchy.nodes},
        "direct": [k for k in hierarchy.links if k.owned == next((n.id for n in hierarchy.nodes if n.kind == "customer"), None)],
        "years": years,
        "parent_years": sorted(case.parent_financials, key=lambda y: y.period_end, reverse=True),
        "ratios": ratios,
        "figures_chart": figures_chart(years),
        "ratios_chart": ratios_chart(ratios),
        "figures": FIGURES,
        "flags": flags if flags is not None else most_severe_first(case.flags),
        "concentration": concentration(case, [case], FATF),
    }
    with app.test_request_context(f"/customers/{case.request.request_id}/{tab}"):
        login_user(DEMO_USERS["reviewer-1"])
        return render_template("customers/workspace.html", detail=detail, tab=tab, tabs=TABS, chat=None, **context)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
@pytest.mark.parametrize("tab", TABS)
def test_every_tab_renders_every_case_file(app: Flask, name: str, tab: str) -> None:
    exported = _case(name)

    html = _render(app, exported, tab)

    assert html.count('aria-current="page"') == 1
    case = exported.detail.case
    if case.customer and not case.customer.is_synthetic:
        assert "Real firm: automated signals, not findings." in html


def test_a_company_not_in_the_registers_says_so_on_every_tab(app: Flask) -> None:
    exported = _case("nonexistent_not_found")

    pages = {tab: _render(app, exported, tab) for tab in TABS}

    assert "The company is not identified in the registers, so there is no hierarchy." in pages["profile"]
    assert "No countries recorded: the company is not identified in the registers." in pages["concentration"]
    assert "No financial statements were found" in pages["finances"]


def test_a_running_request_follows_the_run_and_says_what_is_not_there_yet(app: Flask) -> None:
    exported = _case("ardent_human_review")
    detail = exported.detail
    running = exported.model_copy(update={"detail": detail.model_copy(update={"running": True, "waiting_for": None, "case": detail.case.model_copy(update={"flags": [], "insights": []})})})

    risks, insights = _render(app, running, "risks"), _render(app, running, "insights")

    assert 'sse-connect="/due-diligence/KYB-01/events"' in risks
    assert '<div hidden hx-get="/customers/KYB-01/risks" hx-trigger="sse:done"' in risks
    assert "the rules have not run yet" in risks
    assert "No insights yet: the agents are still working." in insights


# The views' order, on an API that serves a case with flags in the wrong order

ORDER = [("low", "open"), ("medium", "open"), ("high", "cleared"), ("high", "open"), ("medium", "cleared"), ("low", "open")]  # as the rules raised them


@pytest.fixture
def jumbled() -> FlaskClient:
    """The UI on a stub API whose only request, KYB-01, has six flags out of order."""
    exported = _case("quillon_sent_back")
    template = exported.detail.case.flags[0]
    flags = [template.model_copy(update={"flag_id": f"F{n}", "severity": severity, "status": status, "cleared_reason": "Explained" if status == "cleared" else None, "title": f"Flag {n}"}) for n, (severity, status) in enumerate(ORDER)]
    detail = exported.detail.model_copy(update={"case": exported.detail.case.model_copy(update={"flags": flags})})

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/requests/KYB-01":  # the chat, say: this stub has none, and the tab shows without it
            return httpx.Response(404, json={"detail": "not in this stub"})
        return httpx.Response(200, content=detail.model_dump_json(), headers={"content-type": "application/json"})

    client = create_app(WEB_SETTINGS, api_client=ApiClient(httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(serve)))).test_client()
    return sign_in(client, "reviewer-1")


def test_risks_are_listed_most_severe_first_and_open_before_cleared(jumbled: FlaskClient) -> None:
    rows = re.findall(r'<tr id="flag-(F\d)"', jumbled.get("/customers/KYB-01/risks").text)

    assert rows == ["F3", "F2", "F1", "F4", "F0", "F5"]  # high open, high cleared, medium open, medium cleared, then the lows as raised


def test_the_summary_shows_the_three_most_severe_open_risks_and_counts_the_rest(jumbled: FlaskClient) -> None:
    page = jumbled.get("/customers/KYB-01/summary").text
    top = page.split('id="top-risks-title"')[1]

    assert re.findall(r"</span> (Flag \d)", top) == ["Flag 3", "Flag 1", "Flag 0"]  # high, medium, the first low; nothing cleared
    assert ">1 more open on the Risks tab</a>" in top


def test_finances_show_the_newest_period_first_and_missing_figures_as_missing(app: Flask) -> None:
    exported = _case("calder_finch_submitted")
    years = exported.detail.case.financials
    assert years

    html = _render(app, exported, "finances")

    heads = re.findall(r'<th scope="col">(\d{4}-\d\d-\d\d) <span', html.split('id="figures-title"')[1].split("</thead>")[0])
    assert heads == sorted(heads, reverse=True)
    missing = sum(1 for year in years for name in FIGURES if getattr(year, name) is None)
    assert html.split('id="ratios-title"')[0].count(">missing</span>") == missing  # never a 0 in its place
