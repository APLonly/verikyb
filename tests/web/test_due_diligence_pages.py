"""The due diligence pages against the real API in memory: the request list and its filters, the
new-request form with its documents, and the workspace, each tab at its own URL."""

import io
import re
from collections.abc import Iterator

import httpx
import pytest
from flask import Flask
from flask.testing import FlaskClient
from pydantic import SecretStr
from werkzeug.test import TestResponse

from verikyb.models import Persona, RequestStatus
from verikyb.settings import Settings
from verikyb.web.api_client import ApiClient
from verikyb.web.app import create_app
from verikyb.web.blueprints.due_diligence import MAX_DOCUMENTS

from .conftest import finished

SETTINGS = Settings(web_secret_key=SecretStr("test-secret"), web_secure_cookies=False)
TOKEN = re.compile(r'name="csrf_token" value="([^"]+)"')
LISTED = re.compile(r'<td><a href="/due-diligence/(KYB-\d+)/summary">')
PDF = b"%PDF-1.4\n% not a real document\n"
PNG = b"\x89PNG\r\n\x1a\n not a real image"
CALDER = ("Calder & Finch Payments Ltd", "GB", "99000105")  # runs to the reviewer's decision
ARDENT = ("Ardent Freight Services Ltd", "GB", "99000101")  # pauses for the analyst to pick the company


@pytest.fixture
def web(api: ApiClient) -> Iterator[FlaskClient]:
    with create_app(SETTINGS, api_client=api).test_client() as client:
        yield client


@pytest.fixture
def two_requests(api: ApiClient) -> ApiClient:
    """KYB-01 (Calder & Finch, by analyst-1) and KYB-02 (Ardent Freight, by analyst-2), both run."""
    for user_id, case in (("analyst-1", CALDER), ("analyst-2", ARDENT)):
        analyst = api.acting_as(user_id, Persona.ANALYST)
        request_id = analyst.create_request(*case).case.request.request_id
        finished(analyst, request_id)
    return api


def _token(web: FlaskClient) -> str:
    found = TOKEN.search(web.get("/login").text)  # a page with a form, signed in or not
    assert found, "the page has no CSRF token"
    return found.group(1)


def _sign_in(web: FlaskClient, user_id: str) -> FlaskClient:
    assert web.post("/login", data={"user_id": user_id, "csrf_token": _token(web)}).status_code == 302
    return web


def _listed(web: FlaskClient, query: str = "") -> list[str]:
    page = web.get(f"/due-diligence/{query}")
    assert page.status_code == 200, page.text
    return LISTED.findall(page.text)


def _create(web: FlaskClient, documents: list[tuple[bytes, str]] | None = None, **fields: str) -> TestResponse:
    """Posts the new-request form as a browser does: Calder & Finch, unless a field says otherwise."""
    form = {"customer_name": CALDER[0], "jurisdiction": CALDER[1], "company_number": CALDER[2]} | fields
    files = [(io.BytesIO(content), name) for content, name in documents or []]
    return web.post("/due-diligence/", data={**form, "csrf_token": _token(web), "documents": files}, content_type="multipart/form-data")


# The list and its filters


def test_the_list_shows_every_request_newest_first_and_offers_new_requests_to_analysts(web: FlaskClient, two_requests: ApiClient) -> None:
    _sign_in(web, "reviewer-1")
    assert _listed(web) == ["KYB-02", "KYB-01"]
    assert "New request" not in web.get("/due-diligence/").text

    _sign_in(web, "analyst-1")
    assert 'href="/due-diligence/new">New request</a>' in web.get("/due-diligence/").text


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("?q=calder", ["KYB-01"]),
        ("?q=99000101", ["KYB-02"]),  # the company number
        ("?q=kyb-01", ["KYB-01"]),  # the ID, in any case
        ("?assignee=analyst-2", ["KYB-02"]),
        ("?q=zzz", []),
    ],
)
def test_each_filter_narrows_the_list(web: FlaskClient, two_requests: ApiClient, query: str, expected: list[str]) -> None:
    assert _listed(_sign_in(web, "reviewer-1"), query) == expected


def test_the_status_and_risk_filters_list_what_the_api_lists(web: FlaskClient, two_requests: ApiClient) -> None:
    _sign_in(web, "reviewer-1")
    reviewer = two_requests.acting_as("reviewer-1", Persona.REVIEWER)
    calder = reviewer.request("KYB-01").case.request
    assert calder.risk_tier is not None
    ardent_status = reviewer.request("KYB-02").case.request.status
    assert calder.status != ardent_status  # so the status filter has something to tell apart

    assert _listed(web, f"?status={calder.status}") == ["KYB-01"]
    assert _listed(web, f"?risk_tier={calder.risk_tier}") == [r.request_id for r in reviewer.requests(risk_tier=calder.risk_tier)]
    assert _listed(web, f"?status={RequestStatus.SUBMITTED}") == []


def test_the_form_shows_the_filters_in_use(web: FlaskClient, two_requests: ApiClient) -> None:
    page = _sign_in(web, "reviewer-1").get("/due-diligence/?q=Calder&status=ready_for_review&assignee=analyst-1").text

    assert 'value="Calder"' in page
    assert '<option value="ready_for_review" selected>' in page
    assert '<option value="analyst-1" selected>' in page
    assert 'href="/due-diligence/">Clear</a>' in page
    assert "matching the filters" in page


def test_a_filter_the_list_does_not_know_is_not_applied_and_the_page_says_so(web: FlaskClient, two_requests: ApiClient) -> None:
    _sign_in(web, "reviewer-1")
    page = web.get("/due-diligence/?status=bogus&risk_tier=extreme&q=calder")

    assert page.status_code == 200
    assert "Not applied, because this list does not know it: status &#39;bogus&#39;, risk tier &#39;extreme&#39;." in page.text
    assert LISTED.findall(page.text) == ["KYB-01"]  # the filter it knows still applies
    assert re.findall(r'<option value="([^"]*)" selected>', page.text) == ["reviewer-1"]  # the drop-downs show "Any": only the header's user is selected


def test_an_assignee_outside_the_demo_users_stays_chosen(web: FlaskClient, two_requests: ApiClient) -> None:
    page = _sign_in(web, "reviewer-1").get("/due-diligence/?assignee=cli-user").text

    assert '<option value="cli-user" selected>cli-user</option>' in page
    assert LISTED.findall(page) == []
    assert "No requests match these filters." in page


def test_an_empty_list_says_there_are_no_requests_yet(web: FlaskClient) -> None:
    assert "No requests yet." in _sign_in(web, "analyst-1").get("/due-diligence/").text


# The new request form


def test_the_form_takes_documents_within_the_limits(web: FlaskClient) -> None:
    page = _sign_in(web, "analyst-1").get("/due-diligence/new").text

    assert 'enctype="multipart/form-data"' in page
    assert re.search(r'<input class="form-control" type="file" id="documents" name="documents" multiple accept="[^"]*\.pdf', page)
    assert f"Up to {MAX_DOCUMENTS} files: PDF, PNG or JPEG, up to 10 MB each." in page
    assert re.findall(r'<option value="([^"]*)"', page.split('id="jurisdiction"')[1].split("</select>")[0]) == ["", "GB", "IN"]
    assert '<option value="" selected>Choose a country</option>' in page  # never a silent default
    assert TOKEN.search(page.split("<main")[1])


def test_the_form_is_not_offered_to_a_reviewer(web: FlaskClient) -> None:
    page = _sign_in(web, "reviewer-1").get("/due-diligence/new").text

    assert "Only an analyst creates requests." in page
    assert 'id="customer_name"' not in page


def test_a_new_request_carries_its_documents_to_the_api(web: FlaskClient, api: ApiClient, api_settings: Settings) -> None:
    _sign_in(web, "analyst-1")

    created = _create(web, [(PDF, "certificate.pdf"), (PNG, "pan card.png")])

    assert created.status_code == 302
    assert created.headers["Location"] == "/due-diligence/KYB-01/summary"
    finished(api.acting_as("analyst-1", Persona.ANALYST), "KYB-01")
    uploads = api_settings.state_dir / "uploads" / "KYB-01"
    assert sorted(path.read_bytes() for path in uploads.iterdir()) == sorted([PDF, PNG])
    summary = web.get("/due-diligence/KYB-01/summary").text
    assert "KYB-01 created with 2 documents; the agents are working on it." in summary
    assert '<span class="fw-semibold">KYB-01</span>' in summary  # the header's request status


@pytest.mark.parametrize(
    ("user_id", "fields", "documents", "status", "message"),
    [
        ("reviewer-1", {}, [], 403, "a reviewer cannot do this; it needs: analyst"),
        ("analyst-1", {"customer_name": "   "}, [], 422, "customer_name: "),
        ("analyst-1", {"company_number": "99-000"}, [], 422, "company_number: "),
        ("analyst-1", {}, [(b"just text", "notes.pdf")], 415, "The documents were not kept: choose them again."),
    ],
)
def test_a_refused_request_comes_back_as_typed_with_the_apis_reason(web: FlaskClient, api: ApiClient, user_id: str, fields: dict[str, str], documents: list[tuple[bytes, str]], status: int, message: str) -> None:
    _sign_in(web, user_id)

    refused = _create(web, documents, **fields)

    assert refused.status_code == status
    assert message in refused.text
    assert api.acting_as("analyst-1", Persona.ANALYST).requests() == []  # nothing was created
    if user_id.startswith("analyst"):
        typed = fields.get("company_number", CALDER[2])
        assert f'value="{typed}"' in refused.text
        assert '<option value="GB" selected>United Kingdom</option>' in refused.text


def test_too_many_documents_are_refused_before_the_api_is_asked(web: FlaskClient, api: ApiClient) -> None:
    _sign_in(web, "analyst-1")

    refused = _create(web, [(PDF, f"page-{n}.pdf") for n in range(MAX_DOCUMENTS + 1)])

    assert refused.status_code == 422
    assert f"Up to {MAX_DOCUMENTS} documents per request; {MAX_DOCUMENTS + 1} were chosen." in refused.text
    assert api.acting_as("analyst-1", Persona.ANALYST).requests() == []


def test_an_upload_bigger_than_a_full_set_of_documents_is_refused_unread(api: ApiClient) -> None:
    app = create_app(SETTINGS.model_copy(update={"max_upload_mb": 0.1}), api_client=api)
    with app.test_client() as web:
        _sign_in(web, "analyst-1")

        refused = _create(web, [(PDF + b"0" * 2 * 1024 * 1024, "huge.pdf")])

    assert refused.status_code == 413
    assert f"Send up to {MAX_DOCUMENTS} documents of up to 0.1 MB each." in refused.text
    assert api.acting_as("analyst-1", Persona.ANALYST).requests() == []


# The workspace and its tabs


@pytest.mark.parametrize(
    ("tab", "shown"),
    [
        ("summary", ["Audit trail", "Request created"]),
        ("questionnaire", ["What is the customer&#39;s registered legal name?", "questions answered"]),
        ("report", ["<article"]),
    ],
)
def test_each_tab_has_its_own_url(web: FlaskClient, two_requests: ApiClient, tab: str, shown: list[str]) -> None:
    page = _sign_in(web, "reviewer-1").get(f"/due-diligence/KYB-01/{tab}")

    assert page.status_code == 200
    for text in shown:
        assert text in page.text
    tabs = re.findall(r'<a class="nav-link( active)?"( aria-current="page")?\s+href="/due-diligence/KYB-01/(\w+)"', page.text)
    assert tabs == [(" active", ' aria-current="page"', name) if name == tab else ("", "", name) for name in ("summary", "questionnaire", "report")]
    assert '<div id="request-status"' in page.text


def test_the_tabs_load_into_the_workspace_and_keep_the_address_bar_in_step(web: FlaskClient, two_requests: ApiClient) -> None:
    page = _sign_in(web, "reviewer-1").get("/due-diligence/KYB-01/summary").text

    assert 'hx-boost="true" hx-target="#workspace" hx-select="#workspace" hx-swap="outerHTML" hx-select-oob="#request-status"' in page
    assert page.count('id="workspace"') == 1
    assert page.index('aria-label="Request tabs"') > page.index('id="workspace"')  # the tab bar is replaced with its tab


def test_the_bare_request_url_goes_to_its_summary(web: FlaskClient, two_requests: ApiClient) -> None:
    moved = _sign_in(web, "reviewer-1").get("/due-diligence/KYB-02")

    assert (moved.status_code, moved.headers["Location"]) == (302, "/due-diligence/KYB-02/summary")


def test_a_request_the_api_does_not_have_is_a_404_with_its_reason(web: FlaskClient) -> None:
    page = _sign_in(web, "reviewer-1").get("/due-diligence/KYB-99/summary")

    assert page.status_code == 404
    assert "no request KYB-99" in page.text


def test_the_pages_need_a_signed_in_user(web: FlaskClient) -> None:
    sent = web.get("/due-diligence/KYB-01/report")

    assert sent.status_code == 302
    assert sent.headers["Location"] == "/login?next=%2Fdue-diligence%2FKYB-01%2Freport"


# Addresses that never reach the API, and an API that cannot be reached


@pytest.fixture
def recorded() -> tuple[Flask, list[str]]:
    """The app on an API that cannot be reached, recording each path it was asked for."""
    asked: list[str] = []

    def unreachable(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        raise httpx.ConnectError("connection refused", request=request)

    return create_app(SETTINGS, api_client=ApiClient(httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(unreachable)))), asked


@pytest.mark.parametrize("path", ["/due-diligence/KYB-1/summary", "/due-diligence/KYB-01/audit", "/due-diligence/..%2Fhealth/summary", "/due-diligence/KYB-01%2F..%2F/summary", "/due-diligence/kyb-01/summary"])
def test_an_address_that_is_not_a_request_tab_is_a_404_without_asking_the_api(recorded: tuple[Flask, list[str]], path: str) -> None:
    app, asked = recorded
    with app.test_client() as web:
        _sign_in(web, "reviewer-1")
        asked.clear()  # the home page's health check

        page = web.get(path)

    assert page.status_code == 404
    assert "Page not found" in page.text
    assert asked == []


@pytest.mark.parametrize("path", ["/due-diligence/", "/due-diligence/KYB-01/summary"])
def test_an_unreachable_api_gets_a_page_that_says_so(recorded: tuple[Flask, list[str]], path: str) -> None:
    app, _ = recorded
    with app.test_client() as web:
        page = _sign_in(web, "reviewer-1").get(path)

    assert page.status_code == 503
    assert "The workbench cannot reach the VeriKYB API service." in page.text
