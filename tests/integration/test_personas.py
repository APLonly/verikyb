"""The API, not the UI, decides who may do what: every route is called directly, as every persona,
with nothing the UI would add or hide."""

import re
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from verikyb.api.app import create_app
from verikyb.models import Persona

# The only routes anyone may call without saying who they are: the health check, and signing in,
# where nobody is signed in yet (behind the UI's token, as every route is).
PUBLIC = {"/health", "/auth/sign-in", "/auth/password", "/auth/accounts/KYB-99", "/auth/demo-accounts", "/auth/demo-sign-in/KYB-99"}
UNKNOWN = "auditor"  # a persona the API does not know is refused like a wrong one
Route = tuple[str, str, frozenset[str]]  # method, path with a request ID, personas allowed


def _routes() -> list[Route]:
    """Every route and the personas it documents, read from the schema /docs is drawn from."""
    found = []
    for path, operations in create_app().openapi()["paths"].items():
        for method, operation in operations.items():
            header = next((p for p in operation.get("parameters", []) if p["name"] == "x-persona"), None)
            allowed = frozenset(header["schema"]["enum"]) if header else frozenset()
            found.append((method.upper(), re.sub(r"\{[^}]+\}", "KYB-99", path), allowed))
    return found


ROUTES = _routes()
GUARDED = [route for route in ROUTES if route[1] not in PUBLIC]


@pytest.fixture
def unstarted() -> TestClient:
    """The app with nothing opened: no pipeline, no worker. A route that looked at anything
    before checking the caller would fail here, not answer 401 or 403."""
    return TestClient(create_app())


def test_every_route_but_the_public_ones_says_which_personas_may_use_it() -> None:
    assert {path for _, path, _ in ROUTES} >= {"/health", "/questionnaire", "/requests", "/requests/KYB-99"}
    for method, path, allowed in ROUTES:
        if path in PUBLIC:
            assert not allowed, f"{method} {path} is public, yet asks for a persona"
        else:
            assert allowed, f"{method} {path} does not say which personas may use it"
            assert allowed <= set(Persona), f"{method} {path}"


@pytest.mark.parametrize(("method", "path", "persona"), [(m, p, persona) for m, p, allowed in GUARDED for persona in [*Persona, UNKNOWN] if persona not in allowed])
def test_a_persona_not_allowed_is_refused_with_403_before_anything_else(unstarted: TestClient, method: str, path: str, persona: str) -> None:
    refused = unstarted.request(method, path, headers={"X-User-Id": "someone", "X-Persona": persona})

    assert refused.status_code == 403
    assert refused.json()["detail"].startswith(f"a {persona} cannot do this; it needs: ")


@pytest.mark.parametrize(("method", "path"), [(m, p) for m, p, _ in GUARDED])
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Persona": "analyst"},
        {"X-User-Id": "analyst-1"},
        {"X-User-Id": "   ", "X-Persona": "analyst"},
        {"X-User-Id": "analyst-1", "X-Persona": ""},
    ],
)
def test_a_call_that_does_not_say_who_is_acting_is_refused_with_401(unstarted: TestClient, method: str, path: str, headers: dict[str, str]) -> None:
    refused = unstarted.request(method, path, headers=headers)

    assert refused.status_code == 401
    assert refused.json() == {"detail": "the X-User-Id and X-Persona headers are needed"}


@pytest.mark.anyio
async def test_every_persona_a_route_allows_gets_past_the_check(open_api: Callable[..., Any]) -> None:
    """Called without a body or an existing request, so each answer is 404, 422 or a result:
    anything but a refusal of the caller."""
    async with open_api() as http:
        for method, path, allowed in GUARDED:
            for persona in allowed:
                answer = await http.request(method, path, headers={"X-User-Id": f"{persona}-1", "X-Persona": persona})
                assert answer.status_code not in {401, 403}, f"{persona} refused at {method} {path}: {answer.text}"
                assert answer.status_code < 500, f"{method} {path}"


def test_case_and_spaces_in_the_persona_do_not_change_the_answer(unstarted: TestClient) -> None:
    analyst = {"X-User-Id": "analyst-1"}

    assert unstarted.post("/requests", headers=analyst | {"X-Persona": "Analyst"}).status_code == 403  # personas are exact
    assert unstarted.post("/requests", headers=analyst | {"X-Persona": " reviewer "}).status_code == 403
