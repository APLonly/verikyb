"""The first page: to a visitor, what VeriKYB is, with nothing about the API behind it; to someone
signed in, where the work stands and what is theirs to do next."""

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from flask.testing import FlaskClient

from verikyb.models import KYBRequest, Persona, RequestStatus, RiskLevel
from verikyb.web.api_client import ApiClient
from verikyb.web.app import create_app as create_web

from .conftest import WEB_SETTINGS, finished, sign_in, with_accounts

CALDER = ("Calder & Finch Payments Ltd", "GB", "99000105")  # runs to the reviewer's decision
ARDENT = ("Ardent Freight Services Ltd", "GB", "99000101")  # pauses for the analyst to pick the company
STAT = re.compile(r'<span class="stat-label d-block">([^<]+)</span>\s*<span class="stat-value d-block tabular">(\d+)</span>')


def web_answered_by(handler: Callable[[httpx.Request], httpx.Response]) -> FlaskClient:
    http = httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(handler))
    return create_web(WEB_SETTINGS, api_client=ApiClient(http)).test_client()


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


def listed(page: str, title_id: str) -> list[str]:
    """The requests in one of the page's two lists, in order."""
    return re.findall(r'<td><a href="/due-diligence/(KYB-\d+)/summary">', page.split(f'id="{title_id}"')[1].split("</table>")[0])


# A visitor


def test_a_visitor_reads_what_it_is_and_nothing_about_the_api() -> None:
    """Whether the API is up is nothing to a visitor: the page does not ask."""
    asked: list[str] = []

    def down(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return unreachable(request)

    page = web_answered_by(down).get("/")

    assert page.status_code == 200
    assert "Know who you are doing business with" in page.text
    assert '<a class="btn btn-light btn-lg" href="/login">Sign in</a>' in page.text
    assert asked == []
    assert not re.search(r"\bAPI\b|Online|version", re.sub(r"<[^>]+>", " ", page.text))


# Someone signed in


def test_a_reviewer_sees_where_the_work_stands_and_what_waits_for_them(web: FlaskClient, api: ApiClient) -> None:
    analyst = api.acting_as("analyst-1", Persona.ANALYST)
    for company in (CALDER, ARDENT):
        finished(analyst, analyst.create_request(*company).case.request.request_id)
    high = sum(r.risk_tier is RiskLevel.HIGH for r in analyst.requests())

    page = sign_in(web, "reviewer-1").get("/").text

    assert "Welcome, reviewer-1" in page
    assert dict(STAT.findall(page)) == {"Ready for review": "1", "Agents working": "1", "High risk, undecided": str(high), "Decided": "0"}
    assert "Waiting for your review" in page
    assert listed(page, "next-title") == ["KYB-01"]
    assert listed(page, "recent-title") == ["KYB-02", "KYB-01"]
    assert "New request" not in page


@pytest.mark.parametrize(("user_id", "title"), [("analyst-1", "Ready for a reviewer"), ("admin-1", "Waiting for your review")])
def test_whoever_may_create_a_request_is_offered_it(web: FlaskClient, user_id: str, title: str) -> None:
    page = sign_in(web, user_id).get("/").text

    assert '<a class="btn btn-primary" href="/due-diligence/new">New request</a>' in page
    assert title in page
    assert "Nothing is waiting for a review." in page
    assert "No requests yet. Create the first one with New request." in page


def test_all_that_waits_for_review_is_listed_riskiest_first_then_oldest_and_the_latest_twenty_five() -> None:
    """app.js shows each list five at a time, so Next reaches every one."""
    tiers = [RiskLevel.LOW, RiskLevel.HIGH, None, RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.MEDIUM, RiskLevel.LOW]
    start = datetime(2026, 12, 1, tzinfo=UTC)
    decided = [(RequestStatus.SUBMITTED, RiskLevel.HIGH)] * 20  # the oldest
    states = [*decided, *((RequestStatus.READY_FOR_REVIEW, tier) for tier in tiers)]
    requests = [KYBRequest(request_id=f"KYB-{n:02}", customer_name=f"Company {n}", jurisdiction="GB", created_by="analyst-1", created_at=start + timedelta(hours=n), status=status, risk_tier=tier) for n, (status, tier) in enumerate(states, 1)]
    newest_first = [request.model_dump(mode="json") for request in reversed(requests)]

    page = sign_in(web_answered_by(with_accounts(lambda _: httpx.Response(200, json={"requests": newest_first}))), "reviewer-1").get("/").text

    assert listed(page, "next-title") == ["KYB-22", "KYB-25", "KYB-24", "KYB-26", "KYB-21", "KYB-27", "KYB-23"]
    assert listed(page, "recent-title") == [f"KYB-{n:02}" for n in range(27, 2, -1)]


@pytest.mark.parametrize("handler", [unreachable, lambda _: httpx.Response(500), lambda _: httpx.Response(403, json={"detail": "not now"})], ids=["unreachable", "failing", "refusing"])
def test_when_the_requests_cannot_be_read_the_page_says_so_and_still_shows(handler: Callable[[httpx.Request], httpx.Response], caplog: pytest.LogCaptureFixture) -> None:
    page = sign_in(web_answered_by(with_accounts(handler)), "analyst-1").get("/")

    assert page.status_code == 200
    assert "The requests cannot be shown right now. Nothing is lost: reload the page in a moment." in page.text
    assert "Welcome, analyst-1" in page.text
    assert STAT.findall(page.text) == []  # never counts of nothing
    assert "the first page could not read the requests" in caplog.text


# The platform's probe


def test_the_ui_answers_the_platform_s_probes_whether_or_not_the_api_does() -> None:
    """The deployment checks for exactly this answer, as it does of the API."""
    asked = []

    def down(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return unreachable(request)

    page = web_answered_by(down).get("/health")

    assert (page.status_code, page.json) == (200, {"status": "ok"})
    assert asked == []
