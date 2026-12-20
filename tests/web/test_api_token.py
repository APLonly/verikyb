"""The UI behind an API that needs the shared token: with it, every page works as before; without it
(the two set differently), the page says the workbench is not connected, rather than blaming the
person, and the log says how to fix it. And the session cookie goes over HTTPS only when configured."""

from collections.abc import Iterator

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from verikyb.api.app import create_app as create_api
from verikyb.guardrails.injection import PatternDetector
from verikyb.services import Services
from verikyb.settings import Settings
from verikyb.web.api_client import ApiClient
from verikyb.web.app import create_app

from ..integration.conftest import TODAY, InScope, NoGuidance, NoModel
from .conftest import WEB_SETTINGS, csrf_token, sign_in, with_accounts


@pytest.fixture
def secured_api(api_settings: Settings) -> Iterator[TestClient]:
    services = Services.from_settings(api_settings)
    services.policy_search, services.evidence_search, services.injection_detector = NoGuidance(), InScope(), PatternDetector()
    with TestClient(create_api(api_settings.model_copy(update={"api_token": SecretStr("shared-secret")}), llm=NoModel(), services=services, today=TODAY)) as http:
        yield http
        http.portal.call(services.aclose)


def test_a_ui_with_the_token_works_and_one_without_it_says_it_is_not_connected(secured_api: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    unshared = create_app(WEB_SETTINGS, api_client=ApiClient(secured_api)).test_client()

    refused = unshared.post("/login", data={"user_id": "analyst-1", "csrf_token": csrf_token(unshared)})  # signing in already asks the API

    assert refused.status_code == 502
    assert "API not connected" in refused.text
    assert "a valid API token is needed" not in refused.text  # the person is not asked to fix the deployment
    assert "set VERIKYB_API_TOKEN to the same value for the API and the UI" in caplog.text

    secured_api.headers["Authorization"] = "Bearer shared-secret"  # as ApiClient.from_settings sets it
    shared = sign_in(create_app(WEB_SETTINGS, api_client=ApiClient(secured_api)).test_client(), "analyst-1")

    assert shared.get("/due-diligence/").status_code == 200


@pytest.mark.parametrize("secure", [True, False])
def test_the_session_cookie_is_sent_over_https_only_when_configured(secure: bool) -> None:
    unused = ApiClient(httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(with_accounts(lambda _: httpx.Response(500)))))  # only signing in asks the API
    web = create_app(WEB_SETTINGS.model_copy(update={"web_secure_cookies": secure}), api_client=unused).test_client()

    signed_in = web.post("/login", data={"user_id": "analyst-1", "csrf_token": csrf_token(web)}, base_url="https://localhost")

    assert ("; Secure" in signed_in.headers["Set-Cookie"]) is secure
