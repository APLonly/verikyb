"""Live progress: each step the agents finish reaches the page as a server-sent event of HTML, and
every stream ends with one done event, on which the page closes it and refreshes once, also
when the API refuses or breaks off."""

import logging
import re
from collections.abc import Iterator

import httpx
import pytest
from flask import Flask
from flask.testing import FlaskClient
from pydantic import SecretStr

from verikyb.api.worker import STEP_LABELS
from verikyb.models import Persona
from verikyb.settings import Settings
from verikyb.web.api_client import ApiClient
from verikyb.web.app import create_app
from verikyb.web.sse import sse

from .conftest import finished

SETTINGS = Settings(web_secret_key=SecretStr("test-secret"), web_secure_cookies=False)
TOKEN = re.compile(r'name="csrf_token" value="([^"]+)"')
CALDER = ("Calder & Finch Payments Ltd", "GB", "99000105")  # runs to the reviewer's decision
STEP = 'event: step\ndata: {"kind":"step","label":"Request accepted","at":"2026-12-16T09:00:00Z","step":"intake"}\n\n'


def _events(body: str) -> list[tuple[str, str]]:
    """(event, data) pairs, as a browser reads the stream."""
    parsed = []
    for block in body.split("\n\n"):
        if block:
            lines = block.split("\n")
            assert lines[0].startswith("event: "), block
            assert all(line.startswith("data: ") for line in lines[1:]), block
            parsed.append((lines[0].removeprefix("event: "), "\n".join(line.removeprefix("data: ") for line in lines[1:])))
    return parsed


def _sign_in(web: FlaskClient, user_id: str = "reviewer-1") -> FlaskClient:
    found = TOKEN.search(web.get("/login").text)
    assert found
    assert web.post("/login", data={"user_id": user_id, "csrf_token": found.group(1)}).status_code == 302
    return web


def _on(transport: httpx.MockTransport) -> Flask:
    return create_app(SETTINGS, api_client=ApiClient(httpx.Client(base_url="http://api.test", transport=transport)))


def _follow(app: Flask, request_id: str = "KYB-01") -> list[tuple[str, str]]:
    with app.test_client() as web:
        answer = _sign_in(web).get(f"/due-diligence/{request_id}/events")
    assert answer.status_code == 200
    assert answer.mimetype == "text/event-stream"
    assert answer.headers["Cache-Control"] == "no-cache"
    return _events(answer.text)


# The event format


def test_an_event_is_its_name_its_data_and_a_blank_line() -> None:
    assert sse("step", "<li>Documents read</li>") == "event: step\ndata: <li>Documents read</li>\n\n"


@pytest.mark.parametrize("html", ["<li>\none</li>", "<li>\r\none</li>", "<li>\rone</li>", "<li>\n\none</li>"])
def test_every_line_ending_gets_its_own_data_line_so_the_html_cannot_end_the_event(html: str) -> None:
    event = sse("done", html)

    assert "\r" not in event
    assert event.endswith("\n\n")
    assert _events(event) == [("done", re.sub(r"\r\n|\r", "\n", html))]


@pytest.mark.parametrize("name", ["", "step\ndata: <script>", "done\r"])
def test_an_event_name_is_one_line(name: str) -> None:
    with pytest.raises(ValueError, match="an event name is one line"):
        sse(name, "<li></li>")


# Against the real API


@pytest.fixture
def web(api: ApiClient) -> Iterator[FlaskClient]:
    with create_app(SETTINGS, api_client=api).test_client() as client:
        yield _sign_in(client)


def test_each_step_reaches_the_page_as_it_finishes_and_the_stream_ends_with_done(web: FlaskClient, api: ApiClient) -> None:
    api.acting_as("analyst-1", Persona.ANALYST).create_request(*CALDER)

    events = _events(web.get("/due-diligence/KYB-01/events").text)  # followed live, from the start of the run

    names = [name for name, _ in events]
    assert names == ["step"] * (len(events) - 1) + ["done"]
    assert len(events) > 5
    assert events[0][1].startswith(f'<li class="run-step">{STEP_LABELS["intake"]} <time class="text-body-secondary" datetime="')
    assert all(re.fullmatch(r'<li class="run-step">[^<]+ <time [^>]+>\d\d:\d\d:\d\d UTC</time></li>', data) for _, data in events[:-1])
    assert events[-1][1].startswith('<li class="run-waiting">Waiting for review <time')


def test_a_page_opened_after_the_run_gets_its_steps_then_done(web: FlaskClient, api: ApiClient) -> None:
    analyst = api.acting_as("analyst-1", Persona.ANALYST)
    analyst.create_request(*CALDER)
    finished(analyst, "KYB-01")

    events = _events(web.get("/due-diligence/KYB-01/events").text)

    assert [name for name, _ in events].count("done") == 1
    assert events[-1][0] == "done"
    assert "run-waiting" in events[-1][1]


def test_a_request_the_api_does_not_have_ends_at_once_with_its_reason(web: FlaskClient) -> None:
    answer = web.get("/due-diligence/KYB-99/events")

    assert answer.status_code == 200  # an error status would make the browser reconnect, forever
    [(name, data)] = _events(answer.text)
    assert name == "done"
    assert data.startswith('<li class="run-lost">Live status refused: no request KYB-99. The agents may still be working; reload the page to check.')


# When the stream breaks


def test_an_unreachable_api_ends_the_stream_with_done() -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    [(name, data)] = _follow(_on(httpx.MockTransport(refused)))

    assert name == "done"
    assert "Live status lost: the API could not be reached." in data


def test_a_stream_cut_off_before_done_still_ends_with_done() -> None:
    def cut_off(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=STEP, headers={"content-type": "text/event-stream"})

    events = _follow(_on(httpx.MockTransport(cut_off)))

    assert [name for name, _ in events] == ["step", "done"]
    assert "Request accepted" in events[0][1]
    assert "Live status lost" in events[1][1]


def test_an_event_that_does_not_fit_the_model_ends_the_stream_with_done_and_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    def garbled(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text='event: step\ndata: {"kind":"lap"}\n\n', headers={"content-type": "text/event-stream"})

    with caplog.at_level(logging.ERROR, logger="verikyb.web.blueprints.due_diligence"):
        [(name, data)] = _follow(_on(httpx.MockTransport(garbled)))

    assert name == "done"
    assert "Live status failed." in data
    assert "live status of KYB-01 failed" in caplog.text


def test_when_the_browser_goes_away_the_stream_from_the_api_is_closed() -> None:
    closed: list[bool] = []

    class Endless(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            while True:
                yield STEP.encode()

        def close(self) -> None:
            closed.append(True)

    app = _on(httpx.MockTransport(lambda _: httpx.Response(200, stream=Endless(), headers={"content-type": "text/event-stream"})))
    with app.test_client() as web:
        answer = _sign_in(web).get("/due-diligence/KYB-01/events", buffered=False)
        assert next(answer.response).startswith(b"event: step\n")  # type: ignore[call-overload]
        assert closed == []

        answer.close()

    assert closed == [True]
