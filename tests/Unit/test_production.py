"""Production starts clean, and nothing of the demo reaches it: its settings refuse the demo's, it
never reads data/fixtures (the demo's recordings and synthetic world, which its image does not
even hold), and it offers no jurisdiction whose registry is the demo's stand-in."""

import json
import re
from pathlib import Path
from typing import Any, get_args

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from verikyb.api.schemas import Jurisdiction
from verikyb.models import PartyKind
from verikyb.services import Services
from verikyb.settings import Environment, Settings, SourceMode
from verikyb.sources.http import RecordingStore, SourceUnavailableError

from .test_recorded_http import COMPANY_URL, Registry, answering, recording, unreachable

ROOT = Path(__file__).resolve().parents[2]
SOURCE_KEYS: dict[str, Any] = {"companies_house_api_key": SecretStr("key"), "fca_email": "kyb@example.com", "fca_api_key": SecretStr("key"), "sec_user_agent": "VeriKYB kyb@example.com"}
REFUSED = {
    "demo_mode": "VERIKYB_DEMO_MODE cannot be on in production",
    "sources": "VERIKYB_SOURCES must be live in production",
    "screen_real_firms": "VERIKYB_SCREEN_REAL_FIRMS cannot be off in production",
}


def production(tmp_path: Path, **changes: Any) -> Settings:
    """Production as its image runs it: the source keys set, and no data/fixtures folder at all."""
    folders = {"config_dir": ROOT / "config", "fixtures_dir": tmp_path / "no-fixtures", "cache_dir": tmp_path / "cache", "sanctions_dir": tmp_path / "sanctions", "state_dir": tmp_path / "state"}
    return Settings(**(folders | SOURCE_KEYS | {"environment": Environment.PRODUCTION} | changes))


# The settings


def test_production_answers_live_screens_every_firm_and_has_no_demo_accounts(tmp_path: Path) -> None:
    settings = production(tmp_path)

    assert (settings.sources, settings.screen_real_firms, settings.demo) == (SourceMode.LIVE, True, False)
    assert settings.recordings_dir == tmp_path / "cache"


def test_development_keeps_the_demo_as_it_was() -> None:
    settings = Settings()

    assert (settings.sources, settings.screen_real_firms, settings.demo) == (SourceMode.REPLAY, False, True)
    assert settings.recordings_dir == settings.fixtures_dir


@pytest.mark.parametrize(("change", "value"), [("demo_mode", True), ("sources", SourceMode.REPLAY), ("screen_real_firms", False)])
def test_production_refuses_each_setting_of_the_demo_naming_it(tmp_path: Path, change: str, value: object) -> None:
    with pytest.raises(ValidationError, match=REFUSED[change]):
        production(tmp_path, **{change: value})


def test_production_set_in_the_environment_takes_its_defaults_there_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERIKYB_ENVIRONMENT", "prod")

    settings = Settings()

    assert (settings.environment, settings.sources, settings.screen_real_firms) == (Environment.PRODUCTION, SourceMode.LIVE, True)


@pytest.mark.parametrize(("variable", "value", "change"), [("VERIKYB_DEMO_MODE", "true", "demo_mode"), ("VERIKYB_SOURCES", "replay", "sources"), ("VERIKYB_SCREEN_REAL_FIRMS", "false", "screen_real_firms")])
def test_production_refuses_the_demo_s_settings_from_the_environment(monkeypatch: pytest.MonkeyPatch, variable: str, value: str, change: str) -> None:
    """As a deployment would set them, copied from development's .env."""
    monkeypatch.setenv("VERIKYB_ENVIRONMENT", "production")
    monkeypatch.setenv(variable, value)

    with pytest.raises(ValidationError, match=REFUSED[change]):
        Settings()


def test_production_offers_only_the_jurisdictions_with_a_real_registry(tmp_path: Path) -> None:
    assert Settings().jurisdictions == get_args(Jurisdiction)  # development: every one the API takes
    assert production(tmp_path).jurisdictions == ("GB",)  # India's registry is the demo's stand-in


# The settings templates, .env.example and .env.production.example


def shown_in(template: str) -> dict[str, str]:
    """Every setting a template shows, the commented-out ones too, without the quotes around a value."""
    lines = re.findall(r"^(?:# )?([A-Z_]+)=(.*)$", (ROOT / template).read_text(encoding="utf-8"), re.M)
    return {name: value.strip("'\"") for name, value in lines}


@pytest.mark.parametrize("template", [".env.example", ".env.production.example"])
def test_a_template_names_only_settings_the_app_reads(template: str) -> None:
    """A misspelled name would be ignored without a word."""
    settings = {f"VERIKYB_{name.upper()}" for name in Settings.model_fields}
    model_routes = set(re.findall(r"os\.environ/(\w+)", (ROOT / "config" / "models.yaml").read_text(encoding="utf-8")))

    assert set(shown_in(template)) - settings - model_routes == set()


def test_production_takes_every_value_its_template_shows(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in shown_in(".env.production.example").items():
        monkeypatch.setenv(name, value)

    settings = Settings()

    assert (settings.environment, settings.web_secure_cookies, settings.smtp_security) == (Environment.PRODUCTION, True, "starttls")
    assert all(getattr(settings, name) for name in (*SOURCE_KEYS, "database_url", "api_token", "web_secret_key"))


# The sources


@pytest.mark.anyio
async def test_production_never_answers_from_the_demo_s_recordings(tmp_path: Path) -> None:
    """Not even with the source down, when live mode falls back on an earlier answer: a demo
    recording is never one. Production keeps its own answers, in its cache."""
    demo = RecordingStore(tmp_path / "fixtures" / "registry")
    demo.save(recording())  # fresh: development would answer from it without asking the source
    settings = production(tmp_path, fixtures_dir=tmp_path / "fixtures")

    down = Registry(settings, network=unreachable().transport)
    with pytest.raises(SourceUnavailableError):
        await down._get_json("/company/01234567")
    await down.aclose()
    up = Registry(settings, network=answering({"company_name": "LIVE LTD"}).transport)
    assert await up._get_json("/company/01234567") == {"company_name": "LIVE LTD"}
    await up.aclose()

    kept = [store.load(httpx.URL(COMPANY_URL)) for store in (RecordingStore(tmp_path / "cache" / "registry"), demo)]
    assert [found.body if found else None for found in kept] == [{"company_name": "LIVE LTD"}, {"company_name": "RECORDED LTD"}]  # its own answer; the demo's untouched


# The services


@pytest.mark.anyio
@pytest.mark.parametrize("fixtures", [None, ROOT / "data" / "fixtures"], ids=["image-without-fixtures", "demo-fixtures-at-hand"])
async def test_production_has_no_india_registry_and_needs_none_of_the_demo_s_files(tmp_path: Path, fixtures: Path | None) -> None:
    services = Services.from_settings(production(tmp_path, **({"fixtures_dir": fixtures} if fixtures else {})))

    assert services.india is None
    assert services.registry("GB") is services.companies_house
    with pytest.raises(ValueError, match="no registry adapter for jurisdiction IN"):
        services.registry("IN")
    await services.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(("environment", "searched", "found"), [("development", ("synthetic", "ofac_sdn"), {"Tarnov Shipping Ltd", "Brightwater Holdings Ltd"}), ("production", ("ofac_sdn",), {"Brightwater Holdings Ltd"})])
async def test_production_screens_against_the_downloaded_lists_only(tmp_path: Path, environment: str, searched: tuple[str, ...], found: set[str]) -> None:
    """Tarnov Shipping is on the demo's synthetic list, which production never searches."""
    lists = tmp_path / "sanctions"
    lists.mkdir()
    entry = {"list_name": "ofac_sdn", "entry_id": "OFAC-1", "kind": "entity", "name": "Brightwater Holdings Ltd", "countries": ["IR"], "programs": ["IRAN"]}
    (lists / "ofac_sdn.jsonl").write_text(json.dumps(entry) + "\n", encoding="utf-8")
    demo_files = {"config_dir": ROOT / "config", "fixtures_dir": ROOT / "data" / "fixtures", "sanctions_dir": lists}  # the synthetic list among them
    settings = production(tmp_path, **demo_files) if environment == "production" else Settings(**demo_files)
    services = Services.from_settings(settings)

    hits = {hit.entry.name for name in ("Tarnov Shipping Ltd", "Brightwater Holdings Ltd") for hit in services.sanctions.search(name, PartyKind.ENTITY, 0.9, 5)}

    assert hits == found
    assert services.sanctions_coverage == (searched, ("un_consolidated", "opensanctions_sanctions"))
    await services.aclose()
