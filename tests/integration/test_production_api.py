"""The API in production, on a database marked production as `verikyb db upgrade` marks it: it
starts from an image without data/fixtures, has none of the demo's data, and takes requests only
where a real registry answers."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from verikyb.accounts.models import NewAccount
from verikyb.accounts.store import AccountStore
from verikyb.api.app import create_app
from verikyb.db import create_db_engine
from verikyb.db.migrate import upgrade_database
from verikyb.db.temporary import temporary_database
from verikyb.guardrails.injection import PatternDetector
from verikyb.models import Persona
from verikyb.services import Services
from verikyb.settings import Environment, Settings

from ..Unit.test_policy_search import FakeEncoders
from ..Unit.test_production import production
from .conftest import TODAY, InScope, NoGuidance, NoModel, RunningApi

ANALYST = {"X-User-Id": "asha", "X-Persona": "analyst"}
FIXTURES = Path(__file__).resolve().parents[2] / "data" / "fixtures"


@pytest.fixture(params=[False, True], ids=["image-without-fixtures", "demo-fixtures-at-hand"])
async def production_api(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[tuple[httpx.AsyncClient, FastAPI]]:
    """The API running in production on its own new database, with one analyst, who has chosen
    a password: production has no other account. Its image has no data/fixtures; with the demo's
    files at hand, as in a checkout of the repository, it reads none of them either."""
    with temporary_database(Settings()) as database:
        engine = create_db_engine(database)
        try:
            upgrade_database(engine, Environment.PRODUCTION)
        finally:
            engine.dispose()
        fixtures = {"fixtures_dir": FIXTURES} if request.param else {}
        services = Services.from_settings(production(tmp_path, database_url=database.database_url, **fixtures))
        services.policy_search, services.evidence_search = NoGuidance(), InScope()
        services.injection_detector = PatternDetector()  # the classifier would download its model
        services.encoders = FakeEncoders()  # type: ignore[misc]  # the library's indexing: no model download
        accounts = AccountStore(services.engine)
        issued = accounts.create(NewAccount(username="asha", email="asha@example.com", full_name="Asha Rao", role=Persona.ANALYST), by="admin")
        accounts.change_password("asha", issued.temporary_password, "a-password-of-her-own")
        app = create_app(services.settings, llm=NoModel(), services=services, today=TODAY)
        try:
            async with RunningApi(app) as http:
                yield http, app
        finally:
            await services.aclose()


@pytest.mark.anyio
async def test_production_starts_clean_from_an_image_without_the_demo_s_files(production_api: tuple[httpx.AsyncClient, FastAPI]) -> None:
    http, app = production_api
    deps = app.state.pipeline.deps

    listed = await http.get("/requests", headers=ANALYST)

    assert listed.json() == {"requests": []}
    assert deps.audit.next_request_id() == "KYB-01"
    assert (deps.synthetic_companies, deps.prior_permissions, deps.screen_real_firms) == (frozenset(), {}, True)


@pytest.mark.anyio
async def test_production_refuses_a_request_for_india_and_creates_nothing(production_api: tuple[httpx.AsyncClient, FastAPI]) -> None:
    http, app = production_api

    refused = await http.post("/requests", data={"customer_name": "Saraswati Agro Exports Private Limited", "jurisdiction": "IN"}, headers=ANALYST)
    listed = await http.get("/requests", headers=ANALYST)

    assert refused.status_code == 422
    assert refused.json() == {"detail": "no company registry for IN is connected here; requests can be made for GB"}
    assert listed.json() == {"requests": []}
    assert app.state.pipeline.deps.audit.next_request_id() == "KYB-01"  # it took no number
