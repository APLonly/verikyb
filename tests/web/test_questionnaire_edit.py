"""The questionnaire's inline edit against the real API: an analyst corrects a row in place, with
a reason, and gets back that row, saved or showing why not, with what was typed kept."""

import re
from collections.abc import Iterator

import pytest
from flask.testing import FlaskClient
from pydantic import SecretStr
from werkzeug.test import TestResponse

from verikyb.models import DecisionOutcome, Persona
from verikyb.settings import Settings
from verikyb.web.api_client import ApiClient
from verikyb.web.app import create_app

from .conftest import finished

SETTINGS = Settings(web_secret_key=SecretStr("test-secret"), web_secure_cookies=False)
TOKEN = re.compile(r'name="csrf_token" value="([^"]+)"')
CALDER = ("Calder & Finch Payments Ltd", "GB", "99000105")  # runs to the reviewer's decision
TAB = "/due-diligence/KYB-01/questionnaire"
_ID = {"yes_no": "sanctions_exposure", "date": "incorporation_date", "list": "trading_names", "text": "nature_of_business"}  # a question of each answer type


@pytest.fixture
def waiting(api: ApiClient) -> ApiClient:
    """KYB-01, run by analyst-1 to the reviewer's decision."""
    analyst = api.acting_as("analyst-1", Persona.ANALYST)
    analyst.create_request(*CALDER)
    finished(analyst, "KYB-01")
    return api


@pytest.fixture
def web(api: ApiClient) -> Iterator[FlaskClient]:
    with create_app(SETTINGS, api_client=api).test_client() as client:
        yield client


def _sign_in(web: FlaskClient, user_id: str) -> FlaskClient:
    assert web.post("/login", data={"user_id": user_id, "csrf_token": _token(web)}).status_code == 302
    return web


def _token(web: FlaskClient) -> str:
    found = TOKEN.search(web.get("/login").text)
    assert found
    return found.group(1)


def _edit(web: FlaskClient, question_id: str, value: str, reason: str = "Checked by hand") -> TestResponse:
    """As HTMX sends it: a PUT, the CSRF token in the header."""
    return web.put(f"/due-diligence/KYB-01/answers/{question_id}", data={"value": value, "reason": reason}, headers={"HX-Request": "true", "X-CSRFToken": _token(web)})


def _row(html: str, question_id: str) -> str:
    found = re.search(rf'<tr id="answer-{question_id}">.*?</tr>', html, re.DOTALL)
    assert found, f"no row for {question_id}"
    return found.group(0)


# The form, for whom and when


def test_an_analyst_is_offered_a_form_on_every_row_while_the_request_waits_for_review(web: FlaskClient, waiting: ApiClient) -> None:
    page = _sign_in(web, "analyst-1").get(TAB).text
    questions = waiting.acting_as("analyst-1", Persona.ANALYST).questionnaire()

    for question in questions:
        row = _row(page, question.id)
        action = f"/due-diligence/KYB-01/answers/{question.id}"
        assert f'<form class="mt-2" method="post" action="{action}" hx-put="{action}" hx-target="closest tr" hx-swap="outerHTML">' in row
        assert TOKEN.search(row)  # the form also works without JavaScript
    assert '<input class="form-control form-control-sm" type="date" id="value-incorporation_date" name="value"' in page
    assert "Start with Yes or No; details may follow." in _row(page, _ID["yes_no"])
    assert '<summary class="small">Answer</summary>' in _row(page, _ID["list"])  # one the agents left unanswered


def test_a_reviewer_is_offered_no_form_and_told_who_can_edit(web: FlaskClient, waiting: ApiClient) -> None:
    page = _sign_in(web, "reviewer-1").get(TAB).text

    assert "hx-put" not in page
    assert "An analyst can correct the answers while the request waits for review." in page


# Editing in place


def test_a_row_is_edited_in_place_with_a_reason(web: FlaskClient, waiting: ApiClient) -> None:
    _sign_in(web, "analyst-1")

    saved = _edit(web, _ID["text"], "Payment services", "Per the FCA register")

    assert saved.status_code == 200
    row = saved.text.strip()
    assert row.startswith(f'<tr id="answer-{_ID["text"]}">')
    assert row.endswith("</tr>")
    assert row.count("<tr") == 1  # only the row: HTMX swaps it for the old one
    assert "Payment services" in row
    assert "Saved. The change and its reason are in the audit trail." in row
    assert ">edited by analyst</span>" in row
    assert 'class="evidence-id"' not in row  # the agents' evidence backed the old value, not this one
    reviewer = waiting.acting_as("reviewer-1", Persona.REVIEWER)
    assert next(a.value for a in reviewer.request("KYB-01").case.answers if a.question_id == _ID["text"]) == "Payment services"
    edit = [e for e in reviewer.audit("KYB-01") if e.action == "answer_edited"]
    assert [(e.user_id, e.target, e.new_value, e.reason) for e in edit] == [("analyst-1", _ID["text"], "Payment services", "Per the FCA register")]


def test_a_question_the_agents_left_unanswered_can_be_answered(web: FlaskClient, waiting: ApiClient) -> None:
    saved = _edit(_sign_in(web, "analyst-1"), _ID["list"], "Calder Pay; C&F Payments")

    assert "Calder Pay; C&amp;F Payments" in saved.text
    assert "Not answered yet." not in saved.text


# An error shows in the row


@pytest.mark.parametrize(
    ("kind", "value", "reason", "message"),
    [
        ("yes_no", "Maybe", "Checked by hand", "a yes/no answer starts with Yes or No"),
        ("date", "16/12/2020", "Checked by hand", "a date is written YYYY-MM-DD"),
        ("text", "Payment services", "   ", "reason: "),
    ],
)
def test_a_refused_edit_shows_why_in_the_row_with_what_was_typed(web: FlaskClient, waiting: ApiClient, kind: str, value: str, reason: str, message: str) -> None:
    refused = _edit(_sign_in(web, "analyst-1"), _ID[kind], value, reason)

    assert refused.status_code == 200  # HTMX swaps no error response
    row = refused.text
    assert re.search(rf'<div class="small text-danger" role="alert">Not saved: [^<]*{re.escape(message)}', row)
    assert '<details class="mt-1" open>' in row
    assert f'value="{value}"' in row or f">{value}</textarea>" in row  # nothing to type again
    assert f'name="reason" value="{reason}"' in row
    assert not [e for e in waiting.acting_as("reviewer-1", Persona.REVIEWER).audit("KYB-01") if e.action == "answer_edited"]


def test_an_edit_that_changes_nothing_says_so(web: FlaskClient, waiting: ApiClient) -> None:
    _sign_in(web, "analyst-1")
    current = next(a.value for a in waiting.acting_as("analyst-1", Persona.ANALYST).request("KYB-01").case.answers if a.question_id == "legal_name")

    assert current is not None
    refused = _edit(web, "legal_name", current)

    assert "Not saved: legal_name already says" in refused.text


def test_a_reviewer_who_sends_an_edit_anyway_is_refused_by_the_api_in_the_row(web: FlaskClient, waiting: ApiClient) -> None:
    refused = _edit(_sign_in(web, "reviewer-1"), _ID["text"], "Payment services")

    assert "Not saved: a reviewer cannot do this; it needs: analyst" in refused.text
    assert "<form" not in refused.text


def test_a_request_that_has_moved_on_gets_a_row_without_the_form(web: FlaskClient, waiting: ApiClient) -> None:
    reviewer = waiting.acting_as("reviewer-1", Persona.REVIEWER)
    suggested = reviewer.request("KYB-01").case.request.risk_tier
    assert suggested is not None
    reviewer.decide("KYB-01", DecisionOutcome.REJECT, suggested)  # a page opened before this still shows the form

    refused = _edit(_sign_in(web, "analyst-1"), _ID["text"], "Payment services")

    assert re.search(r"Not saved: KYB-01 [^<]*", refused.text)
    assert "<form" not in refused.text


def test_an_unknown_question_is_a_404_before_the_api_is_asked(web: FlaskClient, waiting: ApiClient) -> None:
    missing = _edit(_sign_in(web, "analyst-1"), "favourite_colour", "Blue")

    assert missing.status_code == 404
    assert not [e for e in waiting.acting_as("reviewer-1", Persona.REVIEWER).audit("KYB-01") if e.action == "answer_edited"]


def test_an_edit_without_the_csrf_token_is_refused(web: FlaskClient, waiting: ApiClient) -> None:
    _sign_in(web, "analyst-1")

    refused = web.put(f"/due-diligence/KYB-01/answers/{_ID['text']}", data={"value": "Payment services", "reason": "Per the FCA"}, headers={"HX-Request": "true"})

    assert refused.status_code == 400


# Without JavaScript


@pytest.mark.parametrize(("value", "flashed"), [("Payment services", "Answer saved: "), ("", "Not saved: ")])
def test_without_javascript_the_form_posts_and_the_page_reloads_at_the_row(web: FlaskClient, waiting: ApiClient, value: str, flashed: str) -> None:
    _sign_in(web, "analyst-1")

    posted = web.post(f"/due-diligence/KYB-01/answers/{_ID['text']}", data={"value": value, "reason": "Per the FCA", "csrf_token": _token(web)})

    assert posted.status_code == 302
    assert posted.headers["Location"] == f"{TAB}#answer-{_ID['text']}"
    assert flashed in web.get(TAB).text


def test_the_page_says_so_when_an_htmx_request_swaps_nothing(web: FlaskClient) -> None:
    page = _sign_in(web, "analyst-1").get("/").text

    assert '<div id="htmx-error" class="alert alert-danger" role="alert" hidden></div>' in page
    for event in ("htmx:responseError", "htmx:sendError", "htmx:beforeRequest"):
        assert f'document.addEventListener("{event}"' in page
    assert "innerHTML" not in page.split("<script>")[-1].replace("never innerHTML", "")
