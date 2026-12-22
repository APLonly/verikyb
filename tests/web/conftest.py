"""The UI's tests against the real API, in process, over the real pipeline offline: no network,
no model, the same answers every run. `web` is a browser on the UI; `sign_in` makes it a demo user."""

import html
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from flask.testing import FlaskClient
from pydantic import SecretStr

from verikyb.accounts.store import DEMO_USERS as DEMO_ACCOUNTS
from verikyb.api.app import create_app as create_api
from verikyb.guardrails.injection import PatternDetector
from verikyb.services import Services
from verikyb.settings import Settings, SourceMode
from verikyb.web.api_client import ApiClient
from verikyb.web.app import create_app
from verikyb.web.users import User

from ..integration.conftest import ROOT, TODAY, InScope, NoGuidance, NoModel
from ..Unit.test_policy_search import FakeEncoders

# The demo accounts as the UI holds them once signed in, for tests that render a template as one.
DEMO_USERS = {username: User(username, role, username, is_demo=True) for username, role in DEMO_ACCOUNTS}
WEB_SETTINGS = Settings(web_secret_key=SecretStr("test-secret"), web_secure_cookies=False)  # the test client speaks plain HTTP
TOKEN = re.compile(r'name="csrf_token" value="([^"]+)"')
CHIP = re.compile(r'<span class="evidence-id" title="([^"]+)">')  # one source's records, a line each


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
    services.encoders = FakeEncoders()  # type: ignore[misc]  # the library's indexing: no model download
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


def demo_account(username: str) -> dict[str, Any]:
    """A demo account as the API answers it."""
    role = dict(DEMO_ACCOUNTS)[username]
    return {
        "username": username,
        "email": f"{username}@demo.invalid",
        "full_name": username,
        "role": role,
        "active": True,
        "is_demo": True,
        "must_change_password": False,
        "locked": False,
        "auth_version": 1,
        "created_at": "2026-12-01T00:00:00+00:00",
        "created_by": "system",
        "last_login_at": None,
        "password_expires_at": None,
    }


def with_accounts(handler: Callable[[httpx.Request], httpx.Response]) -> Callable[[httpx.Request], httpx.Response]:
    """A stub API's handler, with the demo accounts answered as the real API answers them: signing in
    and the check of the session on each page. Everything else goes to `handler`."""

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/auth/demo-accounts":
            return httpx.Response(200, json=[demo_account(name) for name, _ in DEMO_ACCOUNTS])
        if path.startswith(("/auth/accounts/", "/auth/demo-sign-in/")):
            name = path.rsplit("/", 1)[1]
            return httpx.Response(200, json=demo_account(name)) if name in dict(DEMO_ACCOUNTS) else httpx.Response(404, json={"detail": "no account"})
        return handler(request)

    return answer


def cited(markup: str) -> set[str]:
    """Every evidence ID the source chips of a page, or of a part of one, stand for."""
    return {evidence_id for title in CHIP.findall(markup) for evidence_id in html.unescape(title).split("\n")}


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
