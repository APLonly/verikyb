"""The due diligence journey, end to end, through the UI only, against the real API in memory:
an analyst creates a request with a document and follows the agents live, corrects an answer;
a reviewer approves at high risk, a second reviewer signs it off; the final PDF and the audit
trail show what each person did. Then the guards: who may not do what, and what the UI refuses.

Everything here goes through the pages a browser would use; nothing calls the API directly, so
the UI's wiring to it is what is tested."""

import html
import io
import re

import pymupdf
import pytest
from flask.testing import FlaskClient
from werkzeug.test import TestResponse

from verikyb.models import Persona
from verikyb.web.api_client import ApiClient

from .conftest import TOKEN, csrf_token, sign_in

PDF = b"%PDF-1.4\n% a certificate of incorporation\n"
COMPANY = {"customer_name": "Calder & Finch Payments Ltd", "jurisdiction": "GB", "company_number": "99000105"}  # synthetic: runs to the reviewer's decision


def _create(web: FlaskClient, documents: list[tuple[bytes, str]] | None = None, token: str | None = None) -> TestResponse:
    """The new-request form as a browser posts it; without a token unless one is given."""
    files = [(io.BytesIO(content), name) for content, name in documents or []]
    return web.post("/due-diligence/", data={**COMPANY, "documents": files} | ({"csrf_token": token} if token is not None else {}), content_type="multipart/form-data")


def _follow(web: FlaskClient) -> list[str]:
    """The live progress, as the page's stream gets it, to its done event: what the panel says the
    agents are doing, each time it changes."""
    stream = web.get("/due-diligence/KYB-01/events")
    assert stream.mimetype == "text/event-stream"
    said = re.findall(r'^data: <p class="run-now[^"]*" aria-live="polite">([^<]+?)\s*<', stream.text, re.MULTILINE)
    return [text for n, text in enumerate(said) if n == 0 or text != said[n - 1]]


def _post(web: FlaskClient, action: str, tab: str = "summary", **form: str) -> str:
    """A panel form, followed back to its tab: the page, with its message."""
    posted = web.post(f"/due-diligence/KYB-01/{action}", data={**form, "tab": tab, "csrf_token": csrf_token(web)})
    assert posted.status_code == 302, posted.text
    return web.get(posted.headers["Location"]).text


def _audit(page: str) -> list[list[str]]:
    """The summary tab's audit trail: each row's cells, as text."""
    table = page.split('id="audit-title"')[1].split("</table>")[0]
    rows = re.findall(r"<tr>(.*?)</tr>", table.split("<tbody>")[1], re.DOTALL)
    return [[" ".join(html.unescape(re.sub(r"<[^>]+>", " ", cell)).split()) for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)] for row in rows]


def _listed(web: FlaskClient, query: str = "") -> list[str]:
    return re.findall(r'<td><a href="/due-diligence/(KYB-\d+)/summary">', web.get(f"/due-diligence/{query}").text)


def test_from_a_new_request_to_a_submitted_decision(web: FlaskClient) -> None:
    # The analyst creates the request with its document, and follows the agents live.
    sign_in(web, "analyst-1")
    created = _create(web, [(PDF, "certificate.pdf")], csrf_token(web))
    assert created.status_code == 302
    assert created.headers["Location"] == "/due-diligence/KYB-01/summary"
    assert "KYB-01 created with 1 document; the agents are working on it." in web.get("/due-diligence/KYB-01/summary").text

    steps = _follow(web)
    assert len(steps) > 5
    assert steps[0] == "Accepting the request"
    assert steps[-1] == "Waiting for review"
    summary = web.get("/due-diligence/KYB-01/summary").text
    assert "sse-connect" not in summary  # the run is over: the page opens no stream
    assert "A reviewer decides." in summary

    # The analyst corrects an answer in its row, with the reason.
    row = web.put("/due-diligence/KYB-01/answers/nature_of_business", data={"value": "Payment services", "reason": "Per the FCA register"}, headers={"HX-Request": "true", "X-CSRFToken": csrf_token(web)})
    assert row.status_code == 200
    assert row.text.strip().startswith('<tr id="answer-nature_of_business">')
    assert "Saved." in row.text
    assert ">edited by analyst</span>" in row.text

    # A reviewer reads the draft report, and approves at high risk: it waits for a second reviewer.
    sign_in(web, "reviewer-1")
    assert "Awaiting a decision: this report is not final yet." in web.get("/due-diligence/KYB-01/report").text
    assert _listed(web, "?status=ready_for_review") == ["KYB-01"]
    panel = web.get("/due-diligence/KYB-01/summary").text
    suggested = re.search(r'<option value="(\w+)" selected>', panel.split('id="risk_level"')[1])
    assert suggested
    override = {} if suggested.group(1) == "high" else {"override_reason": "Owners abroad, not yet verified"}
    approved = _post(web, "decision", tab="report", outcome="approve", risk_level="high", **override)
    assert "It is not submitted yet: a second, different reviewer must sign it off." in approved
    assert "You made this decision" in approved
    assert _listed(web, "?status=submitted") == []

    # A second, different reviewer signs it off: the decision is submitted.
    sign_in(web, "reviewer-2")
    signed = _post(web, "second-review", tab="report", approve="yes")
    assert "Signed off: the decision is submitted." in signed
    assert "<strong>Approve</strong>" in signed
    assert "signed off by reviewer-2" in signed
    assert "Awaiting a decision" not in signed
    assert _listed(web, "?status=submitted") == ["KYB-01"]

    # The final PDF, through the UI.
    pdf = web.get("/due-diligence/KYB-01/report.pdf")
    assert pdf.mimetype == "application/pdf"
    assert pdf.headers["Content-Disposition"] == "attachment; filename=KYB-01-due-diligence-v1.pdf"
    with pymupdf.open(stream=pdf.data, filetype="pdf") as document:
        text = "".join(page.get_text() for page in document)
    assert "Calder & Finch Payments Ltd" in text
    assert "Awaiting a decision" not in text

    # The audit trail shows who did what, and why.
    trail = _audit(web.get("/due-diligence/KYB-01/summary").text)
    who_did_what = [(row[1].split()[0], row[2]) for row in trail]
    assert who_did_what == [
        ("analyst-1", "Request created"),
        ("analyst-1", "Status changed status"),
        ("analyst-1", "Status changed status"),
        ("agents", "Run usage"),  # the run to the review
        ("analyst-1", "Answer edited nature_of_business"),  # its re-pause is not a run to account for
        ("agents", "Run usage"),  # the run to the second review
        *([("reviewer-1", "Risk level overridden risk_level")] if override else []),  # recorded as the decision is submitted
        ("reviewer-2", "Second review approved decision"),
        ("reviewer-1", "Decision submitted status"),
        ("agents", "Run usage"),  # the run to the decision
    ]
    assert re.fullmatch(r"0 model calls, \d+ tool calls, [\d.]+ s", trail[3][3])  # in words, no model in this test
    edit = next(row for row in trail if row[2].startswith("Answer edited"))
    assert edit[3].endswith("\u2192 Payment services")
    assert edit[4] == "Per the FCA register"


# The guards


@pytest.mark.parametrize("path", ["/due-diligence/", "/due-diligence/new", "/due-diligence/KYB-01/summary", "/due-diligence/KYB-01/events", "/due-diligence/KYB-01/report.pdf"])
def test_every_page_needs_a_signed_in_user(web: FlaskClient, path: str) -> None:
    sent = web.get(path)

    assert sent.status_code == 302
    assert sent.headers["Location"].startswith("/login?next=")


def test_a_reviewer_cannot_create_a_request_even_by_posting_the_form_directly(web: FlaskClient) -> None:
    sign_in(web, "reviewer-1")
    assert "New request" not in web.get("/due-diligence/").text
    assert 'id="customer_name"' not in web.get("/due-diligence/new").text  # the form is not offered

    posted = _create(web, [(PDF, "certificate.pdf")], csrf_token(web))  # but the API is what refuses

    assert posted.status_code == 403
    assert "a reviewer cannot do this; it needs: analyst, admin" in posted.text
    assert _listed(web) == []


def test_an_admin_takes_a_request_from_its_creation_to_its_decision(web: FlaskClient, api: ApiClient) -> None:
    """An analyst's work and a reviewer's, in the audit trail under the admin's own name; but a
    high-risk approval still needs a second person."""
    sign_in(web, "admin-1")
    assert "New request" in web.get("/due-diligence/").text
    assert _create(web, token=csrf_token(web)).status_code == 302
    assert _follow(web)[-1] == "Waiting for review"

    answer = web.put("/due-diligence/KYB-01/answers/nature_of_business", data={"value": "Payment services", "reason": "Per the FCA register"}, headers={"HX-Request": "true", "X-CSRFToken": csrf_token(web)})
    assert "Saved." in answer.text
    flag = api.acting_as("admin-1", Persona.ADMIN).request("KYB-01").case.flags[0]
    assert "Flag cleared, with its reason." in _post(web, f"flags/{flag.flag_id}/clear", reason="Explained by the customer")
    approved = _post(web, "decision", outcome="approve", risk_level="high", override_reason="Owners abroad, not yet verified")
    assert "You made this decision, so a different reviewer must sign it off." in approved
    assert "Sign off as second reviewer" not in approved
    assert _listed(web, "?status=submitted") == []

    sign_in(web, "reviewer-1")
    assert "Signed off: the decision is submitted." in _post(web, "second-review", approve="yes")

    trail = [(row[1], " ".join(row[2].split()[:2])) for row in _audit(web.get("/due-diligence/KYB-01/summary").text) if not row[1].startswith("agents")]
    assert trail == [
        ("admin-1 (admin)", "Request created"),
        ("admin-1 (admin)", "Status changed"),
        ("admin-1 (admin)", "Status changed"),
        ("admin-1 (admin)", "Answer edited"),
        ("admin-1 (admin)", "Flag cleared"),
        ("admin-1 (admin)", "Risk level"),  # overridden
        ("reviewer-1 (reviewer)", "Second review"),
        ("admin-1 (admin)", "Decision submitted"),  # known for an admin's, though recorded at the reviewer's sign-off
    ]


def test_a_form_without_its_csrf_token_is_refused_and_nothing_is_created(web: FlaskClient) -> None:
    sign_in(web, "analyst-1")

    posted = _create(web, [(PDF, "certificate.pdf")])

    assert posted.status_code == 400
    assert "Form not accepted" in posted.text
    assert _listed(web) == []


def test_a_file_named_pdf_that_is_not_one_is_refused_with_the_apis_reason(web: FlaskClient) -> None:
    sign_in(web, "analyst-1")

    posted = _create(web, [(b"MZ\x90\x00 a program", "certificate.pdf")], csrf_token(web))

    assert posted.status_code == 415
    assert "certificate.pdf" in posted.text
    assert _listed(web) == []
    assert TOKEN.search(posted.text)  # the form is back, ready to send again
