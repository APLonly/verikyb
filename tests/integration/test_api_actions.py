"""Everything a person does to a paused request, through the API: each action checked, audited,
and refused with 409 when the request is not waiting for it."""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from verikyb.agents.runner import Pipeline
from verikyb.api.worker import Worker
from verikyb.wording import WITHOUT_MODEL

ANALYST = {"X-User-Id": "analyst-1", "X-Persona": "analyst"}
REVIEWER = {"X-User-Id": "reviewer-1", "X-Persona": "reviewer"}
SECOND = {"X-User-Id": "reviewer-2", "X-Persona": "reviewer"}
ADMIN = {"X-User-Id": "admin-1", "X-Persona": "admin"}
CALDER = ("Calder & Finch Payments Ltd", "GB", "99000105", [], "analyst-1")


async def _finished(app: FastAPI, request_id: str = "KYB-01") -> None:
    worker: Worker = app.state.worker
    for _ in range(600):
        if not worker.is_running(request_id):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"the run of {request_id} did not finish")


async def _detail(http: httpx.AsyncClient, request_id: str = "KYB-01") -> dict[str, Any]:
    detail: dict[str, Any] = (await http.get(f"/requests/{request_id}", headers=ANALYST)).json()
    return detail


async def _actions(http: httpx.AsyncClient, request_id: str = "KYB-01") -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = (await http.get(f"/requests/{request_id}/audit", headers=REVIEWER)).json()
    return events


def _decision(suggested: str, **form: Any) -> dict[str, Any]:
    """Approve at high risk: an override, with its reason, unless high is what the rules suggest."""
    return {"outcome": "approve", "risk_level": "high"} | ({} if suggested == "high" else {"override_reason": "Raised for the owners abroad"}) | form


# Answer edits


@pytest.mark.anyio
async def test_an_answer_edit_needs_a_reason_and_is_audited(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        await client.app.state.pipeline.start(*CALDER)
        url = "/requests/KYB-01/answers/nature_of_business"
        before = next(a for a in (await _detail(http))["case"]["answers"] if a["question_id"] == "nature_of_business")

        no_reason = await http.put(url, json={"value": "Payment services"}, headers=ANALYST)
        blank_reason = await http.put(url, json={"value": "Payment services", "reason": "   "}, headers=ANALYST)
        edited = await http.put(url, json={"value": "  Payment services for small firms ", "reason": "Per the FCA register"}, headers=ANALYST)
        again = await http.put(url, json={"value": "Payment services for small firms", "reason": "Again"}, headers=ANALYST)
        trail = await _actions(http)

    assert (no_reason.status_code, blank_reason.status_code) == (422, 422)
    assert edited.status_code == 200
    answer = next(a for a in edited.json()["case"]["answers"] if a["question_id"] == "nature_of_business")
    assert (answer["value"], answer["status"], answer["source"], answer["evidence_ids"]) == ("Payment services for small firms", "edited_by_analyst", "analyst", [])
    assert edited.json()["waiting_for"]["kind"] == "human_review"  # still waiting for review
    assert again.status_code == 422
    assert again.json()["detail"] == "nature_of_business already says 'Payment services for small firms'"
    [event] = [e for e in trail if e["action"] == "answer_edited"]
    assert (event["user_id"], event["persona"], event["target"]) == ("analyst-1", "analyst", "nature_of_business")
    assert (event["old_value"], event["new_value"], event["reason"]) == (before["value"], "Payment services for small firms", "Per the FCA register")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("question", "value", "code", "saved"),
    [
        ("sanctions_exposure", "maybe", 422, None),
        ("sanctions_exposure", "yes: one director, cleared by compliance", 200, "Yes: one director, cleared by compliance"),
        ("sanctions_exposure", "NO, checked by hand", 200, "No, checked by hand"),
        ("sanctions_exposure", "Nothing found", 422, None),
        ("incorporation_date", "12/01/2020", 422, None),
        ("incorporation_date", "2020-01-12", 200, "2020-01-12"),
        ("no_such_question", "Anything", 404, None),
    ],
)
async def test_an_edit_must_fit_its_question(open_api: Callable[..., Any], question: str, value: str, code: int, saved: str | None) -> None:
    client = open_api()
    async with client as http:
        await client.app.state.pipeline.start(*CALDER)
        answered = await http.put(f"/requests/KYB-01/answers/{question}", json={"value": value, "reason": "Checked by hand"}, headers=ANALYST)

    assert answered.status_code == code, answered.text
    if saved:
        assert next(a["value"] for a in answered.json()["case"]["answers"] if a["question_id"] == question) == saved


@pytest.mark.anyio
async def test_a_question_the_agents_left_unanswered_can_be_answered(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        await client.app.state.pipeline.start("Unknown Holdings Ltd", "GB", None, [], "analyst-1")  # not in the registry: no answers
        assert (await _detail(http))["case"]["answers"] == []

        answered = await http.put("/requests/KYB-01/answers/registered_address", json={"value": "1 High Street, Leeds", "reason": "From the customer's letterhead"}, headers=ANALYST)
        trail = [e for e in await _actions(http) if e["action"] == "answer_edited"]

    assert answered.status_code == 200
    [answer] = answered.json()["case"]["answers"]
    assert (answer["question_id"], answer["value"]) == ("registered_address", "1 High Street, Leeds")

    assert [(e["old_value"], e["new_value"]) for e in trail] == [(None, "1 High Street, Leeds")]


# Decisions and the second review


@pytest.mark.anyio
async def test_the_decision_is_by_the_caller_and_checked_before_the_graph_resumes(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        await client.app.state.pipeline.start(*CALDER)
        suggested = (await _detail(http))["waiting_for"]["suggested_risk_level"]
        other = "low" if suggested != "low" else "medium"

        forged = await http.post("/requests/KYB-01/decision", json={"outcome": "reject", "risk_level": suggested, "decided_by": "someone-else"}, headers=REVIEWER)
        no_reason = await http.post("/requests/KYB-01/decision", json={"outcome": "reject", "risk_level": other}, headers=REVIEWER)
        still = await _detail(http)
        decided = await http.post("/requests/KYB-01/decision", json={"outcome": "reject", "risk_level": suggested}, headers=REVIEWER)

    assert forged.status_code == 422  # who decided is the caller, never a field
    assert no_reason.status_code == 422
    assert no_reason.json()["detail"] == "overriding the suggested risk level needs a reason"
    assert (still["waiting_for"]["kind"], still["waiting_for"].get("error")) == ("human_review", None)  # the graph was not resumed
    assert decided.status_code == 200
    case = decided.json()["case"]
    assert (case["request"]["status"], case["decision"]["decided_by"], decided.json()["waiting_for"]) == ("submitted", "reviewer-1", None)


@pytest.mark.anyio
async def test_a_high_risk_approval_needs_a_second_different_reviewer(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        await client.app.state.pipeline.start(*CALDER)
        suggested = (await _detail(http))["waiting_for"]["suggested_risk_level"]

        approved = await http.post("/requests/KYB-01/decision", json=_decision(suggested), headers=REVIEWER)
        same_person = await http.post("/requests/KYB-01/second-review", json={}, headers=REVIEWER)
        no_reason = await http.post("/requests/KYB-01/second-review", json={"approve": False}, headers=SECOND)
        sent_back = await http.post("/requests/KYB-01/second-review", json={"approve": False, "reason": "The owners are not verified"}, headers=SECOND)
        again = await http.post("/requests/KYB-01/decision", json=_decision(suggested), headers=REVIEWER)
        signed = await http.post("/requests/KYB-01/second-review", json={}, headers=SECOND)
        trail = [e["action"] for e in await _actions(http)]

    assert approved.status_code == 200
    assert approved.json()["waiting_for"] == {"kind": "second_review", "request_id": "KYB-01", "first_reviewer": "reviewer-1", "outcome": "approve", "risk_level": "high", "error": None}
    assert approved.json()["case"]["request"]["status"] == "ready_for_review"  # not in effect yet
    assert same_person.status_code == 409
    assert same_person.json()["detail"] == "the second reviewer must be a different person"
    assert no_reason.status_code == 422
    assert sent_back.status_code == 200
    pause = sent_back.json()["waiting_for"]
    assert (pause["kind"], pause["returned_by"], pause["returned_reason"]) == ("human_review", "reviewer-2", "The owners are not verified")
    assert again.json()["waiting_for"]["kind"] == "second_review"
    assert signed.status_code == 200
    decision = signed.json()["case"]["decision"]
    assert (decision["decided_by"], decision["second_reviewer"], signed.json()["case"]["request"]["status"]) == ("reviewer-1", "reviewer-2", "submitted")
    assert trail.count("second_review_returned") == trail.count("second_review_approved") == trail.count("decision_submitted") == 1


@pytest.mark.anyio
async def test_two_reviewers_deciding_at_once_get_one_decision(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        await client.app.state.pipeline.start(*CALDER)
        suggested = (await _detail(http))["waiting_for"]["suggested_risk_level"]
        both = await asyncio.gather(*(http.post("/requests/KYB-01/decision", json={"outcome": "reject", "risk_level": suggested}, headers=who) for who in (REVIEWER, SECOND)))
        trail = [e["action"] for e in await _actions(http)]

    assert sorted(r.status_code for r in both) == [200, 409]
    assert trail.count("decision_submitted") == 1


# An admin, who may do an analyst's and a reviewer's work


@pytest.mark.anyio
async def test_an_admin_takes_a_request_from_start_to_decision_and_the_audit_trail_says_it_was_an_admin(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        created = await http.post("/requests", data={"customer_name": "Calder & Finch Payments Ltd", "jurisdiction": "GB", "company_number": "99000105"}, headers=ADMIN)
        await _finished(client.app)
        paused = await _detail(http)
        flag_id = paused["case"]["flags"][0]["flag_id"]

        edited = await http.put("/requests/KYB-01/answers/nature_of_business", json={"value": "Payment services", "reason": "Per the FCA register"}, headers=ADMIN)
        cleared = await http.post(f"/requests/KYB-01/flags/{flag_id}/clear", json={"reason": "Explained by the customer"}, headers=ADMIN)
        decided = await http.post("/requests/KYB-01/decision", json={"outcome": "reject", "risk_level": paused["waiting_for"]["suggested_risk_level"]}, headers=ADMIN)
        saved = (await _detail(http))["case"]
        trail = [(e["action"], e["persona"]) for e in await _actions(http) if e["user_id"] == "admin-1"]

    assert [r.status_code for r in (created, edited, cleared, decided)] == [202, 200, 200, 200]
    assert (saved["request"]["created_by"], saved["request"]["created_as"], saved["request"]["status"]) == ("admin-1", "admin", "submitted")
    assert (saved["decision"]["decided_by"], saved["decision"]["decided_as"]) == ("admin-1", "admin")
    assert {"request_created", "answer_edited", "flag_cleared", "decision_submitted"} <= {action for action, _ in trail}
    assert {persona for _, persona in trail} == {"admin"}


@pytest.mark.anyio
async def test_an_admin_cannot_sign_off_their_own_high_risk_approval_but_a_reviewer_can(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        await client.app.state.pipeline.start(*CALDER)
        suggested = (await _detail(http))["waiting_for"]["suggested_risk_level"]

        approved = await http.post("/requests/KYB-01/decision", json=_decision(suggested), headers=ADMIN)
        own = await http.post("/requests/KYB-01/second-review", json={}, headers=ADMIN)
        still = await _detail(http)
        signed = await http.post("/requests/KYB-01/second-review", json={}, headers=REVIEWER)

    assert (approved.status_code, approved.json()["waiting_for"]["first_reviewer"]) == (200, "admin-1")
    assert (own.status_code, own.json()["detail"]) == (409, "the second reviewer must be a different person")
    assert (still["waiting_for"]["kind"], still["case"]["request"]["status"]) == ("second_review", "ready_for_review")  # not in effect
    decision = signed.json()["case"]["decision"]
    assert (decision["decided_by"], decision["decided_as"], decision["second_reviewer"], decision["signed_off_as"]) == ("admin-1", "admin", "reviewer-1", "reviewer")


@pytest.mark.anyio
async def test_an_admin_sends_back_or_signs_off_a_reviewers_high_risk_approval(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        await client.app.state.pipeline.start(*CALDER)
        suggested = (await _detail(http))["waiting_for"]["suggested_risk_level"]

        await http.post("/requests/KYB-01/decision", json=_decision(suggested), headers=REVIEWER)
        sent_back = await http.post("/requests/KYB-01/second-review", json={"approve": False, "reason": "The owners are not verified"}, headers=ADMIN)
        await http.post("/requests/KYB-01/decision", json=_decision(suggested), headers=REVIEWER)
        signed = await http.post("/requests/KYB-01/second-review", json={}, headers=ADMIN)
        trail = [(e["action"], e["persona"]) for e in await _actions(http) if e["user_id"] == "admin-1"]

    assert (sent_back.status_code, sent_back.json()["waiting_for"]["returned_by"]) == (200, "admin-1")
    decision = signed.json()["case"]["decision"]
    assert (decision["decided_by"], decision["decided_as"], decision["second_reviewer"], decision["signed_off_as"]) == ("reviewer-1", "reviewer", "admin-1", "admin")
    assert trail == [("second_review_returned", "admin"), ("second_review_approved", "admin")]


@pytest.mark.anyio
async def test_an_admin_confirms_the_company_and_starts_a_stopped_run_again(open_api: Callable[..., Any]) -> None:
    news = BrokenNews()
    client = open_api(news=news)
    async with client as http:
        await client.app.state.pipeline.start("Ardent Freight Services Ltd", "GB", "99000101", [], "analyst-1")  # Larkfield's number
        [offered] = [c["number"] for c in (await _detail(http))["waiting_for"]["candidates"]]
        confirmed = await http.post("/requests/KYB-01/entity", json={"company_number": offered}, headers=ADMIN)
        await _finished(client.app)
        failed = await _detail(http)
        news.broken = False
        retried = await http.post("/requests/KYB-01/retry", headers=ADMIN)
        await _finished(client.app)
        after = await _detail(http)
        trail = [(e["action"], e["persona"]) for e in await _actions(http) if e["user_id"] == "admin-1"]

    assert (confirmed.status_code, failed["failed"]["step"]) == (202, "adverse_media_agent")
    assert (retried.status_code, after["waiting_for"]["kind"]) == (202, "human_review")
    assert trail == [("entity_confirmed", "admin"), ("run_retried", "admin")]


# Flags, the company and stopped runs


@pytest.mark.anyio
async def test_a_reviewer_clears_a_flag_with_a_reason(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        await client.app.state.pipeline.start(*CALDER)
        flags = (await _detail(http))["case"]["flags"]
        assert flags, "Calder & Finch should raise at least one flag"
        flag_id = flags[0]["flag_id"]

        blank = await http.post(f"/requests/KYB-01/flags/{flag_id}/clear", json={"reason": " "}, headers=REVIEWER)
        unknown = await http.post("/requests/KYB-01/flags/no-such-flag/clear", json={"reason": "Explained"}, headers=REVIEWER)
        cleared = await http.post(f"/requests/KYB-01/flags/{flag_id}/clear", json={"reason": "Explained by the customer"}, headers=REVIEWER)
        twice = await http.post(f"/requests/KYB-01/flags/{flag_id}/clear", json={"reason": "Again"}, headers=REVIEWER)
        trail = [e for e in await _actions(http) if e["action"] == "flag_cleared"]

    assert (blank.status_code, unknown.status_code, cleared.status_code, twice.status_code) == (422, 404, 200, 404)
    flag = next(f for f in cleared.json()["case"]["flags"] if f["flag_id"] == flag_id)
    assert (flag["status"], flag["cleared_reason"]) == ("cleared", "Explained by the customer")
    assert cleared.json()["waiting_for"]["kind"] == "human_review"
    assert [(e["user_id"], e["target"], e["reason"]) for e in trail] == [("reviewer-1", flag_id, "Explained by the customer")]


@pytest.mark.anyio
async def test_the_analyst_confirms_only_a_company_that_was_offered(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        await client.app.state.pipeline.start("Ardent Freight Services Ltd", "GB", "99000101", [], "analyst-1")  # Larkfield's number
        pause = (await _detail(http))["waiting_for"]
        assert pause["kind"] == "confirm_entity"
        [offered] = [c["number"] for c in pause["candidates"]]

        typo = await http.post("/requests/KYB-01/entity", json={"company_number": "99000110"}, headers=ANALYST)
        confirmed = await http.post("/requests/KYB-01/entity", json={"company_number": offered}, headers=ANALYST)
        await _finished(client.app)
        after = await _detail(http)
        trail = [e for e in await _actions(http) if e["action"] == "entity_confirmed"]

    assert typo.status_code == 422
    assert typo.json()["detail"] == f"99000110 was not offered; choose one of {offered}, or none of them"
    assert (confirmed.status_code, confirmed.json()["running"]) == (202, True)
    assert after["waiting_for"]["kind"] == "human_review"
    assert after["case"]["registry"]["number"] == offered
    assert [(e["user_id"], e["new_value"]) for e in trail] == [("analyst-1", offered)]


class BrokenNews:
    """A news search that fails in a way no node expects, until it is mended."""

    def __init__(self) -> None:
        self.broken = True

    async def search(self, name: str) -> Any:
        if self.broken:
            raise RuntimeError("news service changed its format")
        return []


@pytest.mark.anyio
async def test_a_run_stopped_on_an_error_is_retried_from_the_step_that_failed(open_api: Callable[..., Any]) -> None:
    news = BrokenNews()
    client = open_api(news=news)
    async with client as http:
        await client.app.state.pipeline.start(*CALDER)
        failed = await _detail(http)
        news.broken = False

        retried = await http.post("/requests/KYB-01/retry", headers=ANALYST)
        await _finished(client.app)
        after = await _detail(http)
        twice = await http.post("/requests/KYB-01/retry", headers=ANALYST)
        trail = [e for e in await _actions(http) if e["action"] == "run_retried"]

    assert failed["failed"]["step"] == "adverse_media_agent"
    assert (retried.status_code, retried.json()["running"]) == (202, True)
    assert (after["failed"], after["waiting_for"]["kind"]) == (None, "human_review")
    assert twice.status_code == 409
    assert twice.json()["detail"] == "KYB-01 has not stopped: it is waiting for human_review"
    assert [(e["user_id"], e["target"]) for e in trail] == [("analyst-1", "adverse_media_agent")]


@pytest.mark.anyio
async def test_a_run_cut_off_by_a_shutdown_is_retried_after_the_restart(open_api: Callable[..., Any]) -> None:
    class Held:
        async def complete(self, *args: Any, **kwargs: Any) -> Any:
            await asyncio.Event().wait()  # until the API shuts down

    first = open_api(llm=Held())
    async with first as http:
        await http.post("/requests", data={"customer_name": "Calder & Finch Payments Ltd", "jurisdiction": "GB", "company_number": "99000105"}, headers=ANALYST)
        await asyncio.sleep(0.5)  # some steps done, then held
    second = open_api()
    async with second as http:
        stopped = [e async for e in _events(http)]
        retried = await http.post("/requests/KYB-01/retry", headers=ANALYST)
        await _finished(second.app)
        after = await _detail(http)

    assert stopped == ["done:stopped"]
    assert retried.status_code == 202
    assert after["waiting_for"]["kind"] == "human_review"


async def _events(http: httpx.AsyncClient) -> Any:
    body = (await http.get("/requests/KYB-01/events", headers=ANALYST)).text
    for block in filter(None, body.split("\n\n")):
        event = json.loads(block.split("\n")[1].removeprefix("data: "))
        yield event["step"] or f"done:{event['outcome']}"


# The wrong step


@pytest.mark.anyio
async def test_an_action_the_request_is_not_waiting_for_gets_409(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        await client.app.state.pipeline.start(*CALDER)
        suggested = (await _detail(http))["waiting_for"]["suggested_risk_level"]
        flag_id = (await _detail(http))["case"]["flags"][0]["flag_id"]
        reviewing = {
            "second review": await http.post("/requests/KYB-01/second-review", json={}, headers=SECOND),
            "entity": await http.post("/requests/KYB-01/entity", json={"company_number": None}, headers=ANALYST),
            "retry": await http.post("/requests/KYB-01/retry", headers=ANALYST),
        }
        await http.post("/requests/KYB-01/decision", json={"outcome": "reject", "risk_level": suggested}, headers=REVIEWER)
        decided = {
            "edit": await http.put("/requests/KYB-01/answers/nature_of_business", json={"value": "Payments", "reason": "Late"}, headers=ANALYST),
            "decision": await http.post("/requests/KYB-01/decision", json={"outcome": "approve", "risk_level": suggested}, headers=REVIEWER),
            "clear flag": await http.post(f"/requests/KYB-01/flags/{flag_id}/clear", json={"reason": "Late"}, headers=REVIEWER),
            "retry": await http.post("/requests/KYB-01/retry", headers=ANALYST),
        }

    assert {name: r.status_code for name, r in reviewing.items()} == dict.fromkeys(reviewing, 409)
    assert reviewing["second review"].json()["detail"] == "KYB-01 is not waiting for second_review; it is waiting for human_review"
    assert {name: r.status_code for name, r in decided.items()} == dict.fromkeys(decided, 409)
    assert decided["decision"].json()["detail"] == "KYB-01 is not waiting for human_review; it is waiting for nothing"
    assert decided["retry"].json()["detail"] == "KYB-01 has not stopped: it is decided"


@pytest.mark.anyio
async def test_nothing_is_changed_while_the_agents_are_running(open_api: Callable[..., Any]) -> None:
    class Held:
        def __init__(self) -> None:
            self.release = asyncio.Event()

        async def complete(self, *args: Any, **kwargs: Any) -> Any:
            await self.release.wait()
            raise RuntimeError("no model")

    model = Held()
    client = open_api(llm=model)
    async with client as http:
        await http.post("/requests", data={"customer_name": "Calder & Finch Payments Ltd", "jurisdiction": "GB", "company_number": "99000105"}, headers=ANALYST)
        await asyncio.sleep(0.2)
        edit = await http.put("/requests/KYB-01/answers/nature_of_business", json={"value": "Payments", "reason": "Early"}, headers=ANALYST)
        retry = await http.post("/requests/KYB-01/retry", headers=ANALYST)
        model.release.set()
        await _finished(client.app)

    assert (edit.status_code, retry.status_code) == (409, 409)
    assert edit.json()["detail"] == "the agents are working on KYB-01; wait for them to pause"


# The report


@pytest.mark.anyio
async def test_the_report_is_a_draft_pdf_until_the_decision_is_submitted(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        client.app.state.pipeline.create("Calder & Finch Payments Ltd", "GB", "99000105", "analyst-1")  # KYB-01, not run
        unwritten = (await http.get("/requests/KYB-01/report", headers=REVIEWER)).json()
        no_pdf = await http.get("/requests/KYB-01/report.pdf", headers=REVIEWER)

        await client.app.state.pipeline.start(*CALDER)  # KYB-02, to the reviewer's pause
        page = (await http.get("/requests/KYB-02/report", headers=ANALYST)).json()
        draft = await http.get("/requests/KYB-02/report.pdf", headers=ANALYST)
        suggested = (await _detail(http, "KYB-02"))["waiting_for"]["suggested_risk_level"]
        await http.post("/requests/KYB-02/decision", json={"outcome": "reject", "risk_level": suggested}, headers=REVIEWER)
        final = await http.get("/requests/KYB-02/report.pdf", headers=ANALYST)
        missing = await http.get("/requests/KYB-99/report.pdf", headers=ANALYST)

    assert (unwritten["written"], unwritten["not_written"]) == (False, "The agents have not written the report yet.")
    assert no_pdf.status_code == 409
    assert no_pdf.json() == {"detail": "The agents have not written the report yet."}
    assert (page["written"], page["is_draft"], page["version"]) == (True, True, 1)
    assert draft.status_code == 200
    assert draft.headers["content-type"] == "application/pdf"
    assert draft.content.startswith(b"%PDF")
    assert draft.headers["content-disposition"] == 'attachment; filename="KYB-02-due-diligence-v1-draft.pdf"'
    assert final.headers["content-disposition"] == 'attachment; filename="KYB-02-due-diligence-v1.pdf"'
    assert missing.status_code == 404


@pytest.mark.anyio
async def test_a_report_written_before_summaries_were_in_plain_words_is_read_in_plain_words(open_api: Callable[..., Any]) -> None:
    """Such a summary listed the raw errors; the case it was made from still has all it takes to say it properly."""
    raw = f"Calder & Finch Payments Ltd: the rules engine suggests a medium risk tier with 1 risk flag. Not available: news: gdelt answered 429. {WITHOUT_MODEL}"
    client = open_api()
    async with client as http:
        pipeline: Pipeline = client.app.state.pipeline
        new = (await pipeline.start(*CALDER)).case.report
        assert new is not None
        await pipeline.graph.aupdate_state({"configurable": {"thread_id": "KYB-01"}}, {"report": new.model_copy(update={"summary": raw})}, as_node="critic")
        stored = (await pipeline.graph.aget_state({"configurable": {"thread_id": "KYB-01"}})).values["report"]
        read = await pipeline.load("KYB-01", fresh=True)
        page = (await http.get("/requests/KYB-01/report", headers=ANALYST)).json()

    assert stored.summary == raw
    assert read.case.report is not None
    assert read.case.report.summary == page["summary"] == new.summary
    assert new.summary.startswith("Calder & Finch Payments Ltd (number 99000105) is a private limited company")
