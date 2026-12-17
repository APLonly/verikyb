import json
from collections.abc import Callable

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import HttpUrl, ValidationError

from verikyb import __version__
from verikyb.api.app import create_app as create_api
from verikyb.api.schemas import HealthResponse
from verikyb.models import Persona, RequestStatus
from verikyb.settings import Settings
from verikyb.web.api_client import (
    ApiClient,
    ApiError,
    ApiRejectedError,
    ApiUnavailableError,
    get_api_client,
)
from verikyb.web.app import create_app as create_web

type Handler = Callable[[httpx.Request], httpx.Response]


def client_answering(handler: Handler) -> ApiClient:
    """A client whose every call is answered by `handler`, without a network."""
    return ApiClient(httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(handler)))


def test_health_parses_the_real_api_answer() -> None:
    """The real FastAPI app, called in process: this checks the contract between the two."""
    health = ApiClient(TestClient(create_api())).health()

    assert health == HealthResponse(status="ok", version=__version__)


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("connection refused"),
        httpx.ConnectTimeout("connect timed out"),
        httpx.ReadTimeout("no answer in time"),
        httpx.RemoteProtocolError("server disconnected"),
    ],
    ids=["refused", "connect-timeout", "read-timeout", "disconnected"],
)
def test_a_network_error_makes_the_api_unavailable(failure: httpx.HTTPError) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        failure.request = request
        raise failure

    with pytest.raises(ApiUnavailableError, match="GET /health failed") as raised:
        client_answering(fail).health()

    assert raised.value.__cause__ is failure  # kept for debugging


@pytest.mark.parametrize("status", [500, 502, 503, 504, 307])
def test_a_5xx_or_a_redirect_makes_the_api_unavailable(status: int) -> None:
    client = client_answering(lambda _: httpx.Response(status, json={"detail": "boom"}))

    with pytest.raises(ApiUnavailableError, match=f"answered {status}"):
        client.health()


def test_a_4xx_is_rejected_with_the_apis_reason() -> None:
    client = client_answering(lambda _: httpx.Response(403, json={"detail": "Not allowed here"}))

    with pytest.raises(ApiRejectedError) as raised:
        client.health()

    assert (raised.value.status_code, raised.value.reason) == (403, "Not allowed here")
    assert str(raised.value) == "403: Not allowed here"


def test_a_real_404_from_the_api_is_rejected_with_its_reason() -> None:
    client = ApiClient(TestClient(create_api()))

    with pytest.raises(ApiRejectedError) as raised:
        client._call("GET", "/no-such-route")

    assert (raised.value.status_code, raised.value.reason) == (404, "Not Found")


def test_a_validation_error_names_each_field_with_its_message() -> None:
    detail = [
        {"loc": ["body", "value"], "msg": "Field required", "type": "missing"},
        {"loc": ["body", "reason"], "msg": "String too short", "type": "string_too_short"},
        {"loc": ["body"], "msg": "Value error, sending a decision back needs a reason", "type": "value_error"},
        {"loc": ["query", "status", 0], "msg": "Input should be 'draft'", "type": "enum"},
    ]
    client = client_answering(lambda _: httpx.Response(422, json={"detail": detail}))

    with pytest.raises(ApiRejectedError) as raised:
        client.health()

    assert raised.value.reason == "value: Field required; reason: String too short; sending a decision back needs a reason; Input should be 'draft'"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(404, text="<html>nginx: not found</html>"),
        httpx.Response(404, json=["not", "an", "object"]),
        httpx.Response(404, json={"detail": ""}),
        httpx.Response(404, json={"error": "a different shape"}),
    ],
    ids=["html", "json-list", "empty-detail", "no-detail"],
)
def test_a_4xx_without_a_reason_falls_back_to_the_status_phrase(response: httpx.Response) -> None:
    with pytest.raises(ApiRejectedError) as raised:
        client_answering(lambda _: response).health()

    assert raised.value.reason == "Not Found"


def test_pages_catch_both_errors_as_one_type() -> None:
    assert issubclass(ApiUnavailableError, ApiError)
    assert issubclass(ApiRejectedError, ApiError)


def test_an_answer_that_breaks_the_contract_fails_loudly() -> None:
    client = client_answering(lambda _: httpx.Response(200, json={"status": "maybe"}))

    with pytest.raises(ValidationError):
        client.health()


def test_from_settings_uses_the_api_url_and_timeout() -> None:
    settings = Settings(api_url=HttpUrl("http://api.example.test:9000"), api_timeout_seconds=3)

    http = ApiClient.from_settings(settings)._http

    assert str(http.base_url) == "http://api.example.test:9000/"
    assert http.timeout == httpx.Timeout(3)


# Who is acting, and the paths called


def test_acting_as_sends_who_is_acting_on_the_same_connection() -> None:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "ok", "version": "1"})

    anonymous = client_answering(record)
    reviewer = anonymous.acting_as("reviewer-1", Persona.REVIEWER)
    reviewer.health()
    anonymous.health()

    assert reviewer._http is anonymous._http
    assert (seen[0].headers["x-user-id"], seen[0].headers["x-persona"]) == ("reviewer-1", "reviewer")
    assert "x-user-id" not in seen[1].headers  # the client it came from is unchanged


def test_ids_stay_one_segment_of_the_route() -> None:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(404, json={"detail": "no such request"})

    with pytest.raises(ApiRejectedError):
        client_answering(record).clear_flag("KYB-01/../KYB-02", "flag?x=1#y", "Explained")

    assert seen[0].url.raw_path == b"/requests/KYB-01%2F..%2FKYB-02/flags/flag%3Fx%3D1%23y/clear"


def test_empty_filters_are_not_sent() -> None:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"requests": []})

    client_answering(record).requests(status=RequestStatus.DRAFT, assignee="", q=None)

    assert dict(seen[0].url.params) == {"status": "draft"}


# The event stream


def _streaming(body: str, status: int = 200) -> ApiClient:
    return client_answering(lambda _: httpx.Response(status, content=body.encode(), headers={"content-type": "text/event-stream"}))


def _event(kind: str, **fields: str) -> str:
    return "data: " + json.dumps({"kind": kind, "label": kind, "at": "2026-12-17T09:30:00Z", **fields})


def test_the_stream_is_read_event_by_event_until_done() -> None:
    body = "\n".join([": a comment, skipped", "event: step", _event("step", step="intake"), "", "event: done", _event("done", outcome="waiting"), "", "event: step", _event("step", step="after"), "", ""])

    events = list(_streaming(body).events("KYB-01"))

    assert [(e.kind, e.step, e.outcome) for e in events] == [("step", "intake", None), ("done", None, "waiting")]


def test_data_over_several_lines_is_one_event() -> None:
    payload = json.dumps({"kind": "done", "label": "Waiting", "at": "2026-12-17T09:30:00Z", "outcome": "waiting"}, indent=1)
    body = "event: done\n" + "\n".join(f"data: {line}" for line in payload.splitlines())  # and no blank line at the end

    [event] = _streaming(body).events("KYB-01")

    assert event.outcome == "waiting"


def test_a_stream_cut_off_before_done_is_unavailable_not_finished() -> None:
    body = "\n".join(["event: step", _event("step", step="intake"), "", ""])

    with pytest.raises(ApiUnavailableError, match="ended before the run's done event"):
        list(_streaming(body).events("KYB-01"))


def test_a_refused_stream_is_rejected_with_the_apis_reason() -> None:
    with pytest.raises(ApiRejectedError) as raised:
        list(_streaming(json.dumps({"detail": "no request KYB-99"}), status=404).events("KYB-99"))

    assert (raised.value.status_code, raised.value.reason) == (404, "no request KYB-99")


def test_a_stream_waits_as_long_as_a_step_takes_but_connects_in_time() -> None:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=(_event("done", outcome="waiting") + "\n\n").encode())

    http = httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(record), timeout=3)
    list(ApiClient(http).events("KYB-01"))

    assert seen[0].extensions["timeout"] == {"connect": 3, "read": None, "write": 3, "pool": 3}


def test_pages_get_the_client_the_app_was_built_with() -> None:
    client = client_answering(lambda _: httpx.Response(200))
    app = create_web(api_client=client)

    with app.app_context():
        assert get_api_client() is client


def test_without_a_client_the_app_builds_one_from_its_settings() -> None:
    settings = Settings(api_url=HttpUrl("http://api.example.test:9000"))
    app = create_web(settings)

    with app.app_context():
        assert str(get_api_client()._http.base_url) == "http://api.example.test:9000/"
