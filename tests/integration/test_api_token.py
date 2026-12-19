"""The shared API token: with `VERIKYB_API_TOKEN` set, a call reaches the API only if it carries the
token, checked before anything else about the call; `/health` stays open for the container's
health check. Unset, the API takes calls as before. A token that could never protect anything,
blank or with spaces around it, is refused when the settings load."""

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from verikyb.models import Persona
from verikyb.settings import Settings
from verikyb.web.api_client import ApiClient

ANALYST = {"X-User-Id": "analyst-1", "X-Persona": "analyst"}
TOKEN = "shared-secret"
CALDER = {"customer_name": "Calder & Finch Payments Ltd", "jurisdiction": "GB", "company_number": "99000105"}


def _refused(response: httpx.Response) -> bool:
    return response.status_code == 401 and response.json() == {"detail": "a valid API token is needed"} and response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "authorization",
    [
        [],  # none
        [("Authorization", "Bearer wrong-secret")],
        [("Authorization", f"Bearer {TOKEN}x")],
        [("Authorization", f"Basic {TOKEN}")],
        [("Authorization", TOKEN)],  # no scheme
        [("Authorization", "Bearer ")],
        [("Authorization", f"Bearer {TOKEN}"), ("Authorization", "Bearer wrong-secret")],  # two: which one would count?
        [("Authorization", "Bearer s\xe9cret".encode("latin-1"))],  # not ASCII: a wrong token, never a 500
    ],
)
async def test_with_a_token_set_a_call_without_it_is_refused(open_api: Callable[..., Any], authorization: list[tuple[str, Any]]) -> None:
    async with open_api(api_token=SecretStr(TOKEN)) as http:
        response = await http.get("/questionnaire", headers=httpx.Headers([*ANALYST.items(), *authorization]))

    assert _refused(response)


@pytest.mark.anyio
@pytest.mark.parametrize("authorization", [f"Bearer {TOKEN}", f"bearer {TOKEN}", f"  BEARER   {TOKEN}  "])
async def test_with_a_token_set_a_call_that_carries_it_goes_through(open_api: Callable[..., Any], authorization: str) -> None:
    async with open_api(api_token=SecretStr(TOKEN)) as http:
        response = await http.get("/questionnaire", headers=ANALYST | {"Authorization": authorization})

    assert response.status_code == 200
    assert response.json()


@pytest.mark.anyio
async def test_the_token_is_checked_before_anything_else_about_the_call(open_api: Callable[..., Any]) -> None:
    secured = open_api(api_token=SecretStr(TOKEN))
    async with secured as http:
        no_persona = await http.get("/requests")  # 401 for the headers too, but the token's reason first
        broken_form = await http.post("/requests", data={"jurisdiction": "XX"}, headers=ANALYST)  # never validated: not 422
        created = await http.post("/requests", data=CALDER, headers=ANALYST)
        listed = await http.get("/requests", headers=ANALYST | {"Authorization": f"Bearer {TOKEN}"})
        schema, docs = await http.get("/openapi.json"), await http.get("/docs")

    assert all(_refused(response) for response in (no_persona, broken_form, created, schema, docs))
    assert listed.json()["requests"] == []  # nothing was created without the token


@pytest.mark.anyio
async def test_health_stays_open_for_the_container_check(open_api: Callable[..., Any]) -> None:
    async with open_api(api_token=SecretStr(TOKEN)) as http:
        response = await http.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


@pytest.mark.anyio
async def test_without_a_token_set_calls_need_no_token(open_api: Callable[..., Any]) -> None:
    async with open_api() as http:
        response = await http.get("/questionnaire", headers=ANALYST)

    assert response.status_code == 200


def test_the_uis_client_sends_the_token_with_every_call_and_every_user() -> None:
    client = ApiClient.from_settings(Settings(api_token=SecretStr(TOKEN)))

    acting = client.acting_as("analyst-1", Persona.ANALYST)

    assert acting._http.headers["Authorization"] == f"Bearer {TOKEN}"  # the connection's own: sent with each call
    assert "Authorization" not in ApiClient.from_settings(Settings(api_token=None))._http.headers


@pytest.mark.parametrize(("token", "error"), [("", "is set but blank"), ("   ", "is set but blank"), (" shared-secret", "has spaces around it"), ("shared-secret\n", "has spaces around it")])
def test_a_token_that_could_never_protect_anything_is_refused(token: str, error: str) -> None:
    with pytest.raises(ValidationError, match=error):
        Settings(api_token=SecretStr(token))
