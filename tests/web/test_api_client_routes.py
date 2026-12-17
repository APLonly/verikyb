"""Every client method against the real API, in process, over the real pipeline offline: this
checks the contract between the two sides, route by route."""

import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from verikyb.api.app import create_app as create_api
from verikyb.models import DecisionOutcome, Persona, RequestStatus, RiskLevel
from verikyb.services import Services
from verikyb.settings import Settings, SourceMode
from verikyb.web.api_client import ApiClient, ApiRejectedError

from ..integration.conftest import ROOT, TODAY, NoGuidance, NoModel

PDF = b"%PDF-1.4\n% not a real document\n"
# Every API route, and the client method that calls it: a route the client lacks fails here.
ROUTES = {
    ("GET", "/health"): "health",
    ("GET", "/questionnaire"): "questionnaire",
    ("GET", "/requests"): "requests",
    ("POST", "/requests"): "create_request",
    ("GET", "/requests/{request_id}"): "request",
    ("GET", "/requests/{request_id}/events"): "events",
    ("PUT", "/requests/{request_id}/answers/{question_id}"): "edit_answer",
    ("POST", "/requests/{request_id}/decision"): "decide",
    ("POST", "/requests/{request_id}/second-review"): "second_review",
    ("POST", "/requests/{request_id}/flags/{flag_id}/clear"): "clear_flag",
    ("POST", "/requests/{request_id}/entity"): "confirm_entity",
    ("POST", "/requests/{request_id}/retry"): "retry",
    ("GET", "/requests/{request_id}/audit"): "audit",
    ("GET", "/requests/{request_id}/report"): "report",
    ("GET", "/requests/{request_id}/report.pdf"): "report_pdf",
}


@pytest.fixture
def api(tmp_path: Path) -> Iterator[ApiClient]:
    """The client, with no one acting, on the real API opened as uvicorn would open it."""
    settings = Settings(sources=SourceMode.REPLAY, config_dir=ROOT / "config", fixtures_dir=ROOT / "data" / "fixtures", sanctions_dir=tmp_path / "sanctions", state_dir=tmp_path / "state")
    services = Services.from_settings(settings)
    services.policy_search = NoGuidance()
    with TestClient(create_api(settings, llm=NoModel(), services=services, today=TODAY)) as http:
        yield ApiClient(http)
        http.portal.call(services.aclose)


def _finished(client: ApiClient, request_id: str) -> None:
    for _ in range(600):
        if not client.request(request_id).running:
            return
        time.sleep(0.05)
    raise AssertionError(f"the run of {request_id} did not finish")


def test_every_api_route_has_its_client_method(api: ApiClient) -> None:
    schema = api._call("GET", "/openapi.json").json()
    operations = {(method.upper(), path) for path, methods in schema["paths"].items() for method in methods}

    assert operations == set(ROUTES)
    assert all(callable(getattr(ApiClient, name, None)) for name in ROUTES.values())


def test_a_request_from_creation_to_a_signed_off_decision(api: ApiClient) -> None:
    analyst, reviewer, second = api.acting_as("analyst-1", Persona.ANALYST), api.acting_as("reviewer-1", Persona.REVIEWER), api.acting_as("reviewer-2", Persona.REVIEWER)

    assert api.health().status == "ok"
    assert [q.id for q in analyst.questionnaire()][:2] == ["legal_name", "trading_names"]
    created = analyst.create_request("Calder & Finch Payments Ltd", "GB", "99000105", [("certificate.pdf", PDF)])
    assert (created.case.request.request_id, created.running) == ("KYB-01", True)
    events = list(reviewer.events("KYB-01"))
    _finished(api.acting_as("analyst-1", Persona.ANALYST), "KYB-01")

    assert (events[0].step, events[-1].kind, events[-1].outcome) == ("intake", "done", "waiting")
    assert [r.request_id for r in reviewer.requests(status=RequestStatus.READY_FOR_REVIEW, q="calder")] == ["KYB-01"]
    assert reviewer.requests(status=RequestStatus.SUBMITTED) == []

    edited = analyst.edit_answer("KYB-01", "nature_of_business", "Payment services", "Per the FCA register")
    assert next(a.value for a in edited.case.answers if a.question_id == "nature_of_business") == "Payment services"
    flag = edited.case.flags[0]
    cleared = reviewer.clear_flag("KYB-01", flag.flag_id, "Explained by the customer")
    assert next(f.status for f in cleared.case.flags if f.flag_id == flag.flag_id) == "cleared"

    report = reviewer.report("KYB-01")
    pdf, filename = reviewer.report_pdf("KYB-01")
    assert (report.written, report.is_draft) == (True, True)
    assert (pdf[:4], filename) == (b"%PDF", "KYB-01-due-diligence-v1-draft.pdf")

    suggested = reviewer.request("KYB-01").case.request.risk_tier
    override = None if suggested is RiskLevel.HIGH else "Raised for the owners abroad"
    approved = reviewer.decide("KYB-01", DecisionOutcome.APPROVE, RiskLevel.HIGH, override)
    assert approved.waiting_for is not None
    assert approved.waiting_for.kind == "second_review"
    sent_back = second.second_review("KYB-01", approve=False, reason="The owners are not verified")
    assert sent_back.waiting_for is not None
    assert sent_back.waiting_for.kind == "human_review"
    reviewer.decide("KYB-01", DecisionOutcome.APPROVE, RiskLevel.HIGH, override)
    signed = second.second_review("KYB-01")

    assert signed.case.request.status is RequestStatus.SUBMITTED
    assert signed.case.decision is not None
    assert signed.case.decision.second_reviewer == "reviewer-2"
    assert reviewer.report_pdf("KYB-01")[1] == "KYB-01-due-diligence-v1.pdf"
    actions = [event.action for event in reviewer.audit("KYB-01")]
    assert {"request_created", "answer_edited", "flag_cleared", "second_review_returned", "decision_submitted"} <= set(actions)


def test_confirming_the_company_and_retrying_reach_their_routes(api: ApiClient) -> None:
    analyst = api.acting_as("analyst-1", Persona.ANALYST)
    analyst.create_request("Ardent Freight Services Ltd", "GB", "99000101")  # Larkfield's number
    _finished(analyst, "KYB-01")
    pause = analyst.request("KYB-01").waiting_for
    assert pause is not None
    assert pause.kind == "confirm_entity"

    with pytest.raises(ApiRejectedError) as not_stopped:
        analyst.retry("KYB-01")
    confirmed = analyst.confirm_entity("KYB-01", pause.candidates[0].number)
    _finished(analyst, "KYB-01")

    assert (not_stopped.value.status_code, not_stopped.value.reason) == (409, "KYB-01 has not stopped: it is waiting for confirm_entity")
    assert confirmed.running
    assert [e.kind for e in analyst.events("KYB-01")][-1] == "done"


@pytest.mark.parametrize(
    ("acting", "status", "reason"),
    [
        (("reviewer-1", Persona.REVIEWER), 403, "a reviewer cannot do this; it needs: analyst"),
        (None, 401, "the X-User-Id and X-Persona headers are needed"),
    ],
)
def test_the_api_decides_who_may_act_and_says_why(api: ApiClient, acting: tuple[str, Persona] | None, status: int, reason: str) -> None:
    client = api.acting_as(*acting) if acting else api

    with pytest.raises(ApiRejectedError) as raised:
        client.create_request("Calder & Finch Payments Ltd", "GB")

    assert (raised.value.status_code, raised.value.reason) == (status, reason)


def test_invalid_input_comes_back_naming_the_field(api: ApiClient) -> None:
    with pytest.raises(ApiRejectedError) as raised:
        api.acting_as("analyst-1", Persona.ANALYST).create_request("   ", "GB")

    assert raised.value.status_code == 422
    assert raised.value.reason.startswith("customer_name: ")


def test_a_missing_request_is_rejected_with_the_apis_reason(api: ApiClient) -> None:
    with pytest.raises(ApiRejectedError) as raised:
        list(api.acting_as("analyst-1", Persona.ANALYST).events("KYB-99"))

    assert (raised.value.status_code, raised.value.reason) == (404, "no request KYB-99")
