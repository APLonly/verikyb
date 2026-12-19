"""Run time Settings"""

from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from pydantic import HttpUrl, NonNegativeFloat, PositiveFloat, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class SourceMode(StrEnum):
    REPLAY = "replay"
    LIVE = "live"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="verikyb_", extra="ignore")
    api_url: HttpUrl = HttpUrl("http://127.0.0.1:8000")
    api_timeout_seconds: PositiveFloat = 30.0
    # Shared by the UI and the API: when set, the API refuses every call that does not carry it, and
    # the UI sends it. Set it whenever anything but the UI can reach the API, which trusts the UI to
    # say who is acting.
    api_token: SecretStr | None = None
    web_secret_key: SecretStr | None = None
    web_secure_cookies: bool = True  # the session cookie over HTTPS only; False for the UI on plain http://
    companies_house_api_key: SecretStr | None = None
    fca_email: str | None = None
    fca_api_key: SecretStr | None = None
    sec_user_agent: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_public_key: str | None = None
    langfuse_host: HttpUrl = HttpUrl("https://us.cloud.langfuse.com")
    sources: SourceMode = SourceMode.REPLAY
    config_dir: Path = Path("config")
    fixtures_dir: Path = Path("data/fixtures")
    models_dir: Path = Path("data/models")  # embedding and reranker models, downloaded on first use
    state_dir: Path = Path("data/state")  # SQLite files (the audit log, the run checkpoints) and uploaded documents
    max_upload_mb: PositiveFloat = 10.0  # per uploaded document
    sanctions_dir: Path = Path("data/processed/sanctions")  # the lists `make data` downloads
    # The PEP list (opensanctions_peps, ~720k entries) needs several GB of memory: opt in when needed.
    sanctions_lists: list[str] = ["ofac_sdn", "un_consolidated", "opensanctions_sanctions"]
    # The public demo never shows sanctions or adverse-media signals for real firms.
    screen_real_firms: bool = False
    cache_ttl_hours: NonNegativeFloat = 24.0

    @field_validator("api_token")
    @classmethod
    def _usable_token(cls, token: SecretStr | None) -> SecretStr | None:
        """A token set but blank would leave the API open while looking protected, and one with
        spaces around it can never be sent in a header: both are refused, not quietly used."""
        if token is not None:
            value = token.get_secret_value()
            if not value.strip():
                raise ValueError("is set but blank: give it a value, or leave it unset")
            if value != value.strip():
                raise ValueError("has spaces around it, which a header cannot carry")
        return token


@lru_cache
def get_settings() -> Settings:
    return Settings()
