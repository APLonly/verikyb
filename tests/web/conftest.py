"""The UI's tests against the real API, in process, over the real pipeline offline: no network,
no model, the same answers every run. `web` is a browser on the UI; `sign_in` makes it a demo user."""

import re
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from flask.testing import FlaskClient
from pydantic import SecretStr

from verikyb.api.app import create_app as create_api
from verikyb.guardrails.injection import PatternDetector
from verikyb.services import Services
from verikyb.settings import Settings, SourceMode
from verikyb.web.api_client import ApiClient
from verikyb.web.app import create_app

from ..integration.conftest import ROOT, TODAY, InScope, NoGuidance, NoModel

WEB_SETTINGS = Settings(web_secret_key=SecretStr("test-secret"), web_secure_cookies=False)  # the test client speaks plain HTTP
TOKEN = re.compile(r'name="csrf_token" value="([^"]+)"')


@pytest.fixture
def api_settings(tmp_path: Path) -> Settings:
    return Settings(sources=SourceMode.REPLAY, config_dir=ROOT / "config", fixtures_dir=ROOT / "data" / "fixtures", sanctions_dir=tmp_path / "sanctions", state_dir=tmp_path / "state")


@pytest.fixture
def api(api_settings: Settings) -> Iterator[ApiClient]:
    """The client, with no one acting, on the real API opened as uvicorn would open it."""
    services = Services.from_settings(api_settings)
    services.policy_search = NoGuidance()
    services.evidence_search = InScope()
    services.injection_detector = PatternDetector()  # the classifier would download its model
    with TestClient(create_api(api_settings, llm=NoModel(), services=services, today=TODAY)) as http:
        yield ApiClient(http)
        http.portal.call(services.aclose)


def finished(client: ApiClient, request_id: str) -> None:
    """Waits for the request's run in the background to stop."""
    for _ in range(600):
        if not client.request(request_id).running:
            return
        time.sleep(0.05)
    raise AssertionError(f"the run of {request_id} did not finish")


@pytest.fixture
def web(api: ApiClient) -> Iterator[FlaskClient]:
    """A browser on the UI, which talks to the real API; no one signed in."""
    with create_app(WEB_SETTINGS, api_client=api).test_client() as client:
        yield client


def csrf_token(web: FlaskClient) -> str:
    """The session's CSRF token, from a page that always has a form, signed in or not."""
    found = TOKEN.search(web.get("/login").text)
    assert found, "the sign-in page has no CSRF token"
    return found.group(1)


def sign_in(web: FlaskClient, user_id: str) -> FlaskClient:
    """Signs in as a demo user, also to switch from another, as the header's switcher does."""
    signed = web.post("/login", data={"user_id": user_id, "csrf_token": csrf_token(web)})
    assert signed.status_code == 302, signed.text
    return web
