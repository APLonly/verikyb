"""The API in front of the real pipeline, offline: creating a request with its documents, listing
and reading requests, and what every route documents at /docs."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from litellm.types.llms.openai import AllMessageValues

from verikyb import __version__
from verikyb.agents.graph import STEPS
from verikyb.api.worker import Worker
from verikyb.case import REGISTRY_SOURCES
from verikyb.config import load_questionnaire
from verikyb.llm.gateway import LLMResult, LLMUnavailableError, ModelTask
from verikyb.models import RequestStatus
from verikyb.settings import Settings

from .conftest import ROOT

ANALYST = {"X-User-Id": "analyst-1", "X-Persona": "analyst"}
REVIEWER = {"X-User-Id": "reviewer-1", "X-Persona": "reviewer"}
ADMIN = {"X-User-Id": "admin-1", "X-Persona": "admin"}
PDF = b"%PDF-1.4\n% not a real document, so the agents note it as unreadable\n"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(16)
CALDER = {"customer_name": "Calder & Finch Payments Ltd", "jurisdiction": "GB", "company_number": "99000105"}


async def _finished(app: FastAPI, request_id: str) -> None:
    worker: Worker = app.state.worker
    for _ in range(600):
        if not worker.is_running(request_id):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"the run of {request_id} did not finish")


def _create(http: httpx.AsyncClient, form: dict[str, str] | None = None, files: list[tuple[str, tuple[str, bytes]]] | None = None, headers: dict[str, str] = ANALYST) -> Awaitable[httpx.Response]:
    return http.post("/requests", data=form or CALDER, files=files or [], headers=headers)


@pytest.mark.anyio
async def test_health_reports_status_and_version(open_api: Callable[..., Any]) -> None:
    async with open_api() as http:
        response = await http.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


# Creating a request


@pytest.mark.anyio
async def test_a_request_is_created_at_once_and_runs_in_the_background(open_api: Callable[..., Any], settings: Settings) -> None:
    client = open_api()
    async with client as http:
        created = await _create(http, files=[("documents", ("certificate.pdf", PDF))])

        assert created.status_code == 202
        body = created.json()
        assert body["running"] is True
        request = body["case"]["request"]
        assert (request["request_id"], request["created_by"], request["assignee"]) == ("KYB-01", "analyst-1", "analyst-1")
        assert request["status"] == RequestStatus.DRAFT

        await _finished(client.app, "KYB-01")
        detail = (await http.get("/requests/KYB-01", headers=REVIEWER)).json()

    assert detail["running"] is False
    assert detail["waiting_for"]["kind"] == "human_review"
    assert detail["case"]["request"]["status"] == RequestStatus.READY_FOR_REVIEW
    saved = settings.state_dir / "uploads" / "KYB-01" / "certificate.pdf"
    assert saved.read_bytes() == PDF
    assert detail["case"]["document_paths"] == [str(saved)]


@pytest.mark.anyio
async def test_a_request_just_created_is_found_before_its_run_saves_anything(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        client.app.state.pipeline.create("Ardent Freight Services Ltd", "GB", None, "analyst-2")  # no run started

        detail = await http.get("/requests/KYB-01", headers=ANALYST)

    assert detail.status_code == 200
    assert detail.json()["case"]["request"]["customer_name"] == "Ardent Freight Services Ltd"
    assert (detail.json()["running"], detail.json()["waiting_for"], detail.json()["failed"]) == (False, None, None)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("statement.pdf", b"Hello, I am text pretending to be a PDF"),
        ("photo.png", PDF),  # a real PDF under the wrong extension
        ("statement.docx", b"PK\x03\x04"),
        ("statement", PDF),  # no extension
        ("empty.pdf", b""),
    ],
)
async def test_a_document_that_is_not_what_its_name_says_is_refused_and_nothing_is_created(open_api: Callable[..., Any], name: str, content: bytes) -> None:
    async with open_api() as http:
        refused = await _create(http, files=[("documents", ("ok.png", PNG)), ("documents", (name, content))])
        listed = await http.get("/requests", headers=ANALYST)

    assert refused.status_code == 415
    assert "only PDF, PNG and JPEG" in refused.json()["detail"]
    assert listed.json() == {"requests": []}


@pytest.mark.anyio
async def test_a_document_over_the_size_limit_is_refused(open_api: Callable[..., Any]) -> None:
    async with open_api(max_upload_mb=0.001) as http:  # 1048 bytes
        within = await _create(http, files=[("documents", ("small.pdf", PDF.ljust(1048, b" ")))])
        over = await _create(http, files=[("documents", ("large.pdf", PDF.ljust(1049, b" ")))])

    assert within.status_code == 202
    assert over.status_code == 413
    assert over.json()["detail"] == "large.pdf is larger than 0.001 MB"


@pytest.mark.anyio
async def test_document_names_cannot_leave_the_folder_or_overwrite_each_other(open_api: Callable[..., Any], settings: Settings) -> None:
    client = open_api()
    async with client as http:
        files = [("documents", ("../../outside.pdf", PDF)), ("documents", ("bank statement.pdf", PDF)), ("documents", ("bank_statement.PDF", PDF + b"2"))]
        created = await _create(http, files=files)
        await _finished(client.app, "KYB-01")

    folder = settings.state_dir / "uploads" / "KYB-01"
    assert created.status_code == 202
    assert sorted(p.name for p in folder.iterdir()) == ["bank_statement-2.PDF", "bank_statement.pdf", "outside.pdf"]
    assert (folder / "bank_statement-2.PDF").read_bytes() == PDF + b"2"
    assert not (settings.state_dir / "outside.pdf").exists()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change",
    [
        {"customer_name": "   "},  # only spaces
        {"customer_name": "x" * 201},
        {"jurisdiction": "FR"},
        {"jurisdiction": "gb"},
        {"company_number": "99/000105"},
        {"company_number": "9" * 31},
    ],
)
async def test_an_invalid_form_is_refused_with_422(open_api: Callable[..., Any], change: dict[str, str]) -> None:
    async with open_api() as http:
        refused = await _create(http, form=CALDER | change)
        listed = await http.get("/requests", headers=ANALYST)

    assert refused.status_code == 422
    assert listed.json() == {"requests": []}


@pytest.mark.anyio
async def test_spaces_around_the_name_and_a_blank_company_number_are_dropped(open_api: Callable[..., Any]) -> None:
    async with open_api() as http:
        created = await _create(http, form={"customer_name": "  Ardent Freight Services Ltd ", "jurisdiction": "GB", "company_number": " "})

    request = created.json()["case"]["request"]
    assert (request["customer_name"], request["company_number"]) == ("Ardent Freight Services Ltd", None)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("headers", "code"),
    [
        (REVIEWER, 403),
        ({}, 401),
        ({"X-Persona": "analyst"}, 401),
        ({"X-User-Id": "  ", "X-Persona": "analyst"}, 401),
        ({"X-User-Id": "analyst-1", "X-Persona": "auditor"}, 403),
    ],
)
async def test_only_a_signed_in_analyst_or_admin_can_create_a_request(open_api: Callable[..., Any], headers: dict[str, str], code: int) -> None:
    async with open_api() as http:
        refused = await _create(http, headers=headers)
        listed = await http.get("/requests", headers=ANALYST)

    assert refused.status_code == code
    assert listed.json() == {"requests": []}


@pytest.mark.anyio
async def test_an_admin_creates_a_request_as_an_analyst_does(open_api: Callable[..., Any]) -> None:
    async with open_api() as http:
        created = await _create(http, headers=ADMIN)

    request = created.json()["case"]["request"]
    assert (created.status_code, request["created_by"], request["assignee"]) == (202, "admin-1", "admin-1")


# Listing and reading requests


@pytest.mark.anyio
async def test_the_list_is_newest_first_and_every_filter_narrows_it(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        await _create(http)  # KYB-01, run to the reviewer's pause
        await _finished(client.app, "KYB-01")
        pipeline = client.app.state.pipeline
        pipeline.create("Ardent Freight Services Ltd", "GB", "99000103", "analyst-2")  # KYB-02, not run
        pipeline.create("Brightwater Logistics Ltd", "GB", None, "analyst-1")  # KYB-03, not run
        tier = (await http.get("/requests/KYB-01", headers=ANALYST)).json()["case"]["request"]["risk_tier"]

        async def ids(**filters: str) -> list[str]:
            listed = await http.get("/requests", params=filters, headers=REVIEWER)
            assert listed.status_code == 200
            return [r["request_id"] for r in listed.json()["requests"]]

        assert await ids() == ["KYB-03", "KYB-02", "KYB-01"]
        assert await ids(status="draft") == ["KYB-03", "KYB-02"]
        assert await ids(status="ready_for_review") == ["KYB-01"]
        assert tier is not None
        assert await ids(risk_tier=tier) == ["KYB-01"]  # an unrated request has no tier to match
        assert await ids(assignee="analyst-1") == ["KYB-03", "KYB-01"]
        assert await ids(q="ardent") == ["KYB-02"]
        assert await ids(q=" 99000105 ") == ["KYB-01"]
        assert await ids(q="kyb-03") == ["KYB-03"]
        assert await ids(q="ltd", assignee="analyst-1", status="draft") == ["KYB-03"]
        assert await ids(q="   ") == ["KYB-03", "KYB-02", "KYB-01"]
        assert await ids(q="none") == []  # a missing company number is not the text "None"
        assert (await http.get("/requests", params={"status": "closed"}, headers=ANALYST)).status_code == 422


@pytest.mark.anyio
async def test_an_unknown_request_is_404_with_a_reason(open_api: Callable[..., Any]) -> None:
    async with open_api() as http:
        missing = await http.get("/requests/KYB-99", headers=ANALYST)

    assert missing.status_code == 404
    assert missing.json() == {"detail": "no request KYB-99"}


@pytest.mark.anyio
async def test_the_questionnaire_lists_its_questions_without_the_agents_sources(open_api: Callable[..., Any]) -> None:
    async with open_api() as http:
        questions = (await http.get("/questionnaire", headers=REVIEWER)).json()

    expected = load_questionnaire(ROOT / "config").questions
    assert [q["id"] for q in questions] == [q.id for q in expected]
    assert set(questions[0]) == {"id", "section", "text", "answer_type", "customer_input"}


# Background runs and live events


class HeldModel:
    """No model answers, but not until the test lets the first call through: a run in progress."""

    def __init__(self) -> None:
        self.called, self.release = asyncio.Event(), asyncio.Event()

    async def complete(self, task: ModelTask, messages: list[AllMessageValues], **_: Any) -> LLMResult:
        self.called.set()
        await self.release.wait()
        raise LLMUnavailableError(f"no {task} model answered")


def _events(stream: httpx.Response) -> list[dict[str, Any]]:
    """The server-sent events: each `event:` name must match its data's kind."""
    events = []
    for block in stream.text.split("\n\n"):
        if block:
            name, data = block.split("\n")
            event = json.loads(data.removeprefix("data: "))
            assert name == f"event: {event['kind']}"
            events.append(event)
    return events


@pytest.mark.anyio
async def test_a_run_carries_on_after_the_call_that_started_it_returns(open_api: Callable[..., Any]) -> None:
    model = HeldModel()
    client = open_api(llm=model)
    async with client as http:
        created = await _create(http)
        await asyncio.wait_for(model.called.wait(), 30)  # the agents are mid-run

        assert created.status_code == 202
        during = (await http.get("/requests/KYB-01", headers=ANALYST)).json()
        assert during["running"] is True
        model.release.set()
        await _finished(client.app, "KYB-01")
        after = (await http.get("/requests/KYB-01", headers=ANALYST)).json()

    assert after["running"] is False
    assert after["waiting_for"]["kind"] == "human_review"


@pytest.mark.anyio
async def test_a_page_opened_mid_run_gets_the_steps_so_far_then_the_live_ones_then_done(open_api: Callable[..., Any]) -> None:
    model = HeldModel()
    async with open_api(llm=model) as http:
        await _create(http)
        await asyncio.wait_for(model.called.wait(), 30)
        listening = asyncio.create_task(http.get("/requests/KYB-01/events", headers=REVIEWER))
        await asyncio.sleep(0.1)  # connected, holding the steps already done
        model.release.set()
        stream = await listening

    assert stream.status_code == 200
    assert stream.headers["content-type"].startswith("text/event-stream")
    assert stream.headers["cache-control"] == "no-cache"
    events = _events(stream)
    steps = [event["step"] for event in events if event["kind"] == "step"]
    assert steps[:2] == ["intake", "entity_resolver"]  # done before the page opened
    assert "critic" in steps  # done after
    assert steps == [name for name, _ in STEPS if name in steps]  # in graph order, each once
    begun = [event["step"] for event in events if event["kind"] == "start"]
    assert [step for step in begun if step in steps] == steps  # each said to begin before it finished
    assert all(events.index(next(e for e in events if (e["kind"], e["step"]) == ("start", step))) < events.index(next(e for e in events if (e["kind"], e["step"]) == ("step", step))) for step in steps)
    assert "Searching the company register for 99000105" in [event["label"] for event in events if event["kind"] == "doing"]  # and what was done in between
    assert (events[-1]["kind"], events[-1]["outcome"], events[-1]["label"]) == ("done", "waiting", "Waiting for review")


@pytest.mark.anyio
async def test_with_no_run_going_the_stream_is_one_done_event(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        client.app.state.pipeline.create("Ardent Freight Services Ltd", "GB", None, "analyst-1")  # never run
        stream = await http.get("/requests/KYB-01/events", headers=ANALYST)
        missing = await http.get("/requests/KYB-99/events", headers=ANALYST)

    assert [(e["kind"], e["outcome"]) for e in _events(stream)] == [("done", "stopped")]
    assert missing.status_code == 404
    assert missing.json() == {"detail": "no request KYB-99"}


# The documentation


@pytest.mark.anyio
async def test_every_route_is_documented_with_its_persona_and_errors(open_api: Callable[..., Any]) -> None:
    client = open_api()
    async with client as http:
        schema = (await http.get("/openapi.json")).json()
        assert (await http.get("/docs")).status_code == 200

    paths = schema["paths"]
    assert set(paths) >= {"/health", "/questionnaire", "/requests", "/requests/{request_id}", "/requests/{request_id}/events"}
    for path, operations in paths.items():
        for operation in operations.values():
            assert operation["summary"], path
            if path == "/health" or path.startswith("/auth/"):  # nobody is signed in yet: see test_personas
                continue
            persona = next(p for p in operation["parameters"] if p["name"] == "x-persona")
            assert persona["description"].startswith("Allowed here: "), path
            assert {"401", "403"} <= set(operation["responses"]), path
            if "{request_id}" in path:
                assert "404" in operation["responses"], path
    create = schema["paths"]["/requests"]["post"]
    assert {"202", "413", "415", "422"} <= set(create["responses"])
    assert next(p for p in create["parameters"] if p["name"] == "x-persona")["description"] == "Allowed here: analyst, admin"
    form = schema["components"]["schemas"]["Body_create_request_requests_post"]["properties"]
    assert form["jurisdiction"]["enum"] == list(REGISTRY_SOURCES)  # the form offers every registry the agents search
