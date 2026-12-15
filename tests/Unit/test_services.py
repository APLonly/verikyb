from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from verikyb.services import Services
from verikyb.settings import Settings, SourceMode
from verikyb.sources.companies_house import CompaniesHouseClient
from verikyb.sources.mock_india import MockIndiaRegistry

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
async def services() -> AsyncIterator[Services]:
    built = Services.from_settings(Settings(sources=SourceMode.REPLAY, config_dir=ROOT / "config", fixtures_dir=ROOT / "data" / "fixtures"))
    yield built
    await built.aclose()


@pytest.mark.anyio
async def test_services_are_built_from_settings(services: Services) -> None:
    assert services.thresholds.entity_matching.auto_accept > 0
    assert services.policy_search is None  # nothing slow is built at startup


@pytest.mark.anyio
async def test_each_jurisdiction_has_its_registry(services: Services) -> None:
    assert isinstance(services.registry("GB"), CompaniesHouseClient)
    assert isinstance(services.registry("IN"), MockIndiaRegistry)
    with pytest.raises(ValueError, match="no registry adapter for jurisdiction US"):
        services.registry("US")


@pytest.mark.anyio
async def test_one_client_per_source_is_shared(services: Services) -> None:
    assert services.registry("GB") is services.registry("GB") is services.companies_house


@pytest.mark.anyio
async def test_the_policy_search_and_its_models_are_built_once_on_first_use(services: Services, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(ROOT)  # the corpus paths are relative to the repository

    policy = services.policy

    assert services.policy is policy
    assert services.encoders is services.encoders
