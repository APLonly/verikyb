"""The UI's tests against the real API, in process, over the real pipeline offline: no network,
no model, the same answers every run."""

import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from verikyb.api.app import create_app as create_api
from verikyb.services import Services
from verikyb.settings import Settings, SourceMode
from verikyb.web.api_client import ApiClient

from ..integration.conftest import ROOT, TODAY, NoGuidance, NoModel


@pytest.fixture
def api_settings(tmp_path: Path) -> Settings:
    return Settings(sources=SourceMode.REPLAY, config_dir=ROOT / "config", fixtures_dir=ROOT / "data" / "fixtures", sanctions_dir=tmp_path / "sanctions", state_dir=tmp_path / "state")


@pytest.fixture
def api(api_settings: Settings) -> Iterator[ApiClient]:
    """The client, with no one acting, on the real API opened as uvicorn would open it."""
    services = Services.from_settings(api_settings)
    services.policy_search = NoGuidance()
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
