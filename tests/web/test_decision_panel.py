"""The decision panel and the PDF: each persona sees the right state and form at each step, the
actions reach the API and come back to the tab with what happened, a high-risk approval waits for
a second reviewer, and the PDF downloads through the UI."""

import re
from collections.abc import Iterator

import pytest
from flask import Flask, render_template
from flask.testing import FlaskClient
from flask_login import login_user
from pydantic import SecretStr
from werkzeug.test import TestResponse

from verikyb.agents.runner import NONE_OF_THESE
from verikyb.api.schemas import QuestionView
from verikyb.config import load_questionnaire
from verikyb.models import Persona, RiskLevel
from verikyb.reports.render import report_view
from verikyb.settings import Settings
from verikyb.web.api_client import ApiClient
from verikyb.web.app import create_app
from verikyb.web.blueprints.due_diligence import TABS
from verikyb.web.users import DEMO_USERS

from .conftest import finished
from .export_cases import CASES, ExportedCase

SETTINGS = Settings(web_secret_key=SecretStr("test-secret"), web_secure_cookies=False)
TOKEN = re.compile(r'name="csrf_token" value="([^"]+)"')
QUESTIONNAIRE = load_questionnaire(CASES.parents[2] / "config")
CALDER = ("Calder & Finch Payments Ltd", "GB", "99000105")  # runs to the reviewer's decision
ARDENT = ("Ardent Freight Services Ltd", "GB", "99000101")  # pauses for the analyst to pick the company


def _case(name: str) -> ExportedCase:
    return ExportedCase.model_validate_json((CASES / f"{name}.json").read_text(encoding="utf-8"))


def _panel(html: str) -> str:
    """The aside: the decision panel and the report card."""
    found = re.search(r'<aside class="col-lg-4" aria-label="Decision and report">(.*?)</aside>', html, re.DOTALL)
    assert found, "the workspace has no panel"
    return found.group(1)


def _forms(panel: str) -> list[str]:
    return re.findall(r'<form class="[^"]*" method="post" action="/due-diligence/KYB-01/([\w/-]+)"|<form method="post" action="/due-diligence/KYB-01/([\w/-]+)"', panel)


def _actions(panel: str) -> list[str]:
    return [a or b for a, b in _forms(panel)]


# The state for each persona and step, on the exported case files


@pytest.fixture(scope="module")
def app() -> Flask:
    return create_app(SETTINGS)


def _render(app: Flask, exported: ExportedCase, user_id: str, tab: str = "summary") -> str:
    detail = exported.detail
    with app.test_request_context(f"/due-diligence/{detail.case.request.request_id}/{tab}"):
        login_user(DEMO_USERS[user_id])
        context = {"audit": exported.audit, "questions": [QuestionView.of(q) for q in QUESTIONNAIRE.questions], "answers": {a.question_id: a for a in detail.case.answers}, "report": report_view(detail, QUESTIONNAIRE)}
        return _panel(render_template("due_diligence/workspace.html", detail=detail, tab=tab, tabs=TABS, **context))


def _first_reviewer() -> str:
    pause = _case("brookmere_second_review").detail.waiting_for
    assert pause is not None
    assert pause.kind == "second_review"
    return pause.first_reviewer


@pytest.mark.parametrize(
    ("name", "user_id", "actions", "shown"),
    [
        ("ardent_human_review", "reviewer-1", ["decision"], "Ready for review."),
        ("ardent_human_review", "analyst-1", [], "A reviewer decides."),
        ("ardent_human_review", "admin-1", [], "A reviewer decides."),
        ("ardent_confirm_entity", "analyst-1", ["entity"], "Which company is this?"),
        ("ardent_confirm_entity", "reviewer-1", [], "An analyst confirms the company"),
        ("brookmere_second_review", "analyst-1", [], "signs it off."),
        ("calder_finch_submitted", "reviewer-1", [], "<strong>Approve</strong>"),
        ("calder_finch_submitted", "analyst-1", [], "<strong>Approve</strong>"),
        ("larkfield_failed", "analyst-1", ["retry"], "The run stopped at adverse media agent"),
        ("larkfield_failed", "reviewer-1", [], "An analyst can run it again"),
        ("quillon_sent_back", "reviewer-1", ["decision"], "Sent back by reviewer-2: The circular ownership is not explained"),
    ],
)
def test_the_panel_shows_each_persona_the_right_state_and_form_at_each_step(app: Flask, name: str, user_id: str, actions: list[str], shown: str) -> None:
    exported = _case(name)
    panel = _render(app, exported, user_id)

    assert shown in panel
    assert [a for a in _actions(panel) if "/clear" not in a] == actions
    if user_id != "reviewer-1" or not actions:
        assert "/clear" not in panel  # clearing flags is offered only to a reviewer deciding


def test_a_reviewer_deciding_can_clear_each_open_flag_with_a_reason(app: Flask) -> None:
    exported = _case("ardent_human_review")
    open_flags = [f for f in exported.detail.case.flags if f.status == "open"]
    assert open_flags

    panel = _render(app, exported, "reviewer-1")

    assert [a for a in _actions(panel) if a.endswith("/clear")] == [f"flags/{f.flag_id}/clear" for f in open_flags]


def test_the_second_review_is_offered_only_to_a_different_reviewer(app: Flask) -> None:
    exported = _case("brookmere_second_review")
    first = _first_reviewer()
    other = next(user.id for user in DEMO_USERS.values() if user.persona is Persona.REVIEWER and user.id != first)

    own, theirs = _render(app, exported, first), _render(app, exported, other)

    assert _actions(own) == []
    assert "You made this decision, so a different reviewer must sign it off." in own
    assert _actions(theirs) == ["second-review", "second-review"]  # sign off, or send back
    assert '<input type="hidden" name="approve" value="yes">' in theirs
    assert re.search(r'name="approve" value="no">.*<textarea[^>]*name="reason"[^>]*required', theirs, re.DOTALL)


def test_the_decision_form_starts_at_the_suggested_level_and_says_what_needs_a_second_reviewer(app: Flask) -> None:
    exported = _case("ardent_human_review")
    pause = exported.detail.waiting_for
    assert pause is not None
    assert pause.kind == "human_review"

    panel = _render(app, exported, "reviewer-1", tab="report")

    assert f'<option value="{pause.suggested_risk_level}" selected>' in panel
    assert "Approving at high risk needs a second, different reviewer." in panel
    assert panel.count('<input type="hidden" name="tab" value="report">') == len(_forms(panel))  # every form comes back to this tab


def test_none_of_the_companies_is_its_own_choice(app: Flask) -> None:
    panel = _render(app, _case("ardent_confirm_entity"), "analyst-1")

    assert '<input class="form-check-input" type="radio" name="company_number" id="candidate-none" value="none" required>' in panel


def test_a_running_request_offers_no_form_and_the_pdf_only_once_written(app: Flask) -> None:
    exported = _case("ardent_confirm_entity")
    running = exported.model_copy(update={"detail": exported.detail.model_copy(update={"running": True, "waiting_for": None})})

    assert _actions(_render(app, running, "analyst-1")) == []
    assert "The agents are working; the decision opens when they finish." in _render(app, running, "analyst-1")
    assert "No PDF yet: the agents have not written the report." in _render(app, exported, "analyst-1")
    assert "download>Download the PDF (draft)</a>" in _render(app, _case("ardent_human_review"), "admin-1")
    assert "download>Download the PDF</a>" in _render(app, _case("calder_finch_submitted"), "admin-1")


# The actions, against the real API


@pytest.fixture
def web(api: ApiClient) -> Iterator[FlaskClient]:
    with create_app(SETTINGS, api_client=api).test_client() as client:
        yield client


@pytest.fixture
def waiting(api: ApiClient) -> ApiClient:
    """KYB-01, Calder & Finch, run by analyst-1 to the reviewer's decision."""
    analyst = api.acting_as("analyst-1", Persona.ANALYST)
    analyst.create_request(*CALDER)
    finished(analyst, "KYB-01")
    return api


def _token(web: FlaskClient) -> str:
    found = TOKEN.search(web.get("/login").text)
    assert found
    return found.group(1)


def _as(web: FlaskClient, user_id: str) -> FlaskClient:
    assert web.post("/login", data={"user_id": user_id, "csrf_token": _token(web)}).status_code == 302
    return web


def _post(web: FlaskClient, action: str, tab: str = "summary", **form: str) -> TestResponse:
    """Posts a panel form and follows it back: the response is the page with its message."""
    posted = web.post(f"/due-diligence/KYB-01/{action}", data={**form, "tab": tab, "csrf_token": _token(web)})
    assert posted.status_code == 302, posted.text
    assert posted.headers["Location"] == f"/due-diligence/KYB-01/{tab if tab in TABS else 'summary'}"
    return web.get(posted.headers["Location"])


def _suggested(api: ApiClient) -> RiskLevel:
    level = api.acting_as("reviewer-1", Persona.REVIEWER).request("KYB-01").case.request.risk_tier
    assert level is not None
    return level


def test_a_decision_is_submitted_and_the_page_comes_back_to_its_tab(web: FlaskClient, waiting: ApiClient) -> None:
    page = _post(_as(web, "reviewer-1"), "decision", tab="report", outcome="reject", risk_level=_suggested(waiting))

    assert "Decision submitted." in page.text
    assert "<strong>Reject</strong>" in _panel(page.text)
    assert "report-draft" not in page.text  # the report is final now
    assert 'download="KYB-01-due-diligence-v1.pdf"' in page.text


def test_a_high_risk_approval_asks_for_a_second_reviewer(web: FlaskClient, waiting: ApiClient) -> None:
    reason = {} if _suggested(waiting) is RiskLevel.HIGH else {"override_reason": "Owners abroad"}
    _as(web, "reviewer-1")

    approved = _post(web, "decision", outcome="approve", risk_level="high", **reason)

    assert "Approval at high risk recorded. It is not submitted yet: a second, different reviewer must sign it off." in approved.text
    assert "You made this decision" in _panel(approved.text)
    sent_back = _post(_as(web, "reviewer-2"), "second-review", approve="no", reason="The owners are not verified")
    assert "Sent back: the request waits for a new review." in sent_back.text
    assert "Sent back by reviewer-2: The owners are not verified" in _panel(sent_back.text)
    _post(_as(web, "reviewer-1"), "decision", outcome="approve", risk_level="high", **reason)
    signed = _post(_as(web, "reviewer-2"), "second-review", approve="yes")
    assert "Signed off: the decision is submitted." in signed.text
    assert "signed off by reviewer-2" in _panel(signed.text)


@pytest.mark.parametrize(
    ("form", "message"),
    [
        ({"outcome": "approve"}, "Not done: Choose an outcome and a risk level."),
        ({"outcome": "shrug", "risk_level": "low"}, "Not done: Choose an outcome and a risk level."),
    ],
)
def test_an_incomplete_decision_is_refused_before_the_api_is_asked(web: FlaskClient, waiting: ApiClient, form: dict[str, str], message: str) -> None:
    page = _post(_as(web, "reviewer-1"), "decision", **form)

    assert message in page.text
    assert "decision_submitted" not in {e.action for e in waiting.acting_as("reviewer-1", Persona.REVIEWER).audit("KYB-01")}


def test_the_apis_refusal_comes_back_as_the_message(web: FlaskClient, waiting: ApiClient) -> None:
    other = next(level for level in RiskLevel if level is not _suggested(waiting))
    _as(web, "reviewer-1")

    override = _post(web, "decision", outcome="reject", risk_level=other)
    retried = _post(_as(web, "analyst-1"), "retry")

    assert "Not done: overriding the suggested risk level needs a reason" in override.text
    assert "Not done: KYB-01 has not stopped: it is waiting for human_review" in retried.text
    assert "Ready for review." in _panel(retried.text)  # nothing changed


def test_the_tab_to_come_back_to_can_only_be_a_tab(web: FlaskClient, waiting: ApiClient) -> None:
    _as(web, "reviewer-1")

    posted = web.post("/due-diligence/KYB-01/retry", data={"tab": "https://evil.example/", "csrf_token": _token(web)})

    assert posted.headers["Location"] == "/due-diligence/KYB-01/summary"


def test_a_flag_is_cleared_with_its_reason(web: FlaskClient, waiting: ApiClient) -> None:
    reviewer = waiting.acting_as("reviewer-1", Persona.REVIEWER)
    flag = reviewer.request("KYB-01").case.flags[0]

    page = _post(_as(web, "reviewer-1"), f"flags/{flag.flag_id}/clear", reason="Explained by the customer")

    assert "Flag cleared, with its reason." in page.text
    assert next(f for f in reviewer.request("KYB-01").case.flags if f.flag_id == flag.flag_id).cleared_reason == "Explained by the customer"


def test_the_company_is_confirmed_or_none_of_them_but_never_by_a_missing_choice(web: FlaskClient, api: ApiClient) -> None:
    analyst = api.acting_as("analyst-1", Persona.ANALYST)
    analyst.create_request(*ARDENT)
    finished(analyst, "KYB-01")
    _as(web, "analyst-1")

    missing = _post(web, "entity")
    assert "Not done: Choose one of the companies, or none of them." in missing.text
    assert "Which company is this?" in _panel(missing.text)

    none = _post(web, "entity", company_number="none")
    assert "None of the companies confirmed; the agents carry on without a registry record." in none.text
    finished(analyst, "KYB-01")
    detail = analyst.request("KYB-01")
    assert detail.case.registry is None
    assert [e.new_value for e in analyst.audit("KYB-01") if e.action == "entity_confirmed"] == [NONE_OF_THESE]  # the API was sent null


# The PDF, through the UI


def test_the_pdf_downloads_through_the_ui_under_the_apis_name(web: FlaskClient, waiting: ApiClient) -> None:
    pdf = _as(web, "admin-1").get("/due-diligence/KYB-01/report.pdf")

    assert pdf.status_code == 200
    assert pdf.mimetype == "application/pdf"
    assert pdf.data.startswith(b"%PDF")
    assert pdf.headers["Content-Disposition"] == "attachment; filename=KYB-01-due-diligence-v1-draft.pdf"
    assert pdf.headers["Cache-Control"] == "no-store"
    assert 'href="/due-diligence/KYB-01/report.pdf" download="KYB-01-due-diligence-v1-draft.pdf"' in web.get("/due-diligence/KYB-01/report").text


def test_before_the_report_is_written_there_is_no_pdf_and_the_page_says_why(web: FlaskClient, api: ApiClient) -> None:
    analyst = api.acting_as("analyst-1", Persona.ANALYST)
    analyst.create_request(*ARDENT)
    finished(analyst, "KYB-01")

    pdf = _as(web, "analyst-1").get("/due-diligence/KYB-01/report.pdf")
    tab = web.get("/due-diligence/KYB-01/report").text

    assert pdf.status_code == 409
    assert "No report yet: the analyst first picks the company in the registry." in pdf.text  # the API's reason
    assert "report.pdf" not in tab
