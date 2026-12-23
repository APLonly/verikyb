"""Run time Settings"""

from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import Field, HttpUrl, NonNegativeFloat, PositiveFloat, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class SourceMode(StrEnum):
    REPLAY = "replay"
    LIVE = "live"


class Environment(StrEnum):
    """Which deployment this is. A database records the environment that first used it, and the API
    refuses one marked for another: demo data never reaches production's database."""

    DEVELOPMENT = "development"
    PRODUCTION = "production"


POSTGRES_SCHEMES = ("postgresql", "postgres", "postgresql+psycopg")
ENVIRONMENT_NAMES = {"dev": Environment.DEVELOPMENT, "prod": Environment.PRODUCTION}  # short forms accepted


def _environment(value: object) -> Environment | None:
    """The environment a value names (its short forms and any case too), or None."""
    if isinstance(value, Environment):
        return value
    if isinstance(value, str):
        name = value.strip().lower()
        return ENVIRONMENT_NAMES.get(name) or next((e for e in Environment if e.value == name), None)
    return None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="verikyb_", extra="ignore")
    api_url: HttpUrl = HttpUrl("http://127.0.0.1:8000")
    api_timeout_seconds: PositiveFloat = 30.0
    # Shared by the UI and the API: when set, the API refuses every call that does not carry it, and
    # the UI sends it. Set it whenever anything but the UI can reach the API, which trusts the UI to
    # say who is acting.
    api_token: SecretStr | None = None
    environment: Environment = Environment.DEVELOPMENT
    # Postgres for every table: the cases' checkpoints, the audit log, the chat. Any host with
    # pgvector (Supabase, Azure, a local server); a pooler in transaction mode is fine.
    database_url: SecretStr | None = None
    db_pool_size: int = Field(default=10, ge=1, le=100)  # connections each process keeps open
    # A Postgres server for throwaway databases (tests and evaluations), never the real one: each run
    # creates its own database there and drops it afterwards.
    test_database_url: SecretStr | None = None
    # The five demo accounts and their sign-in buttons: on in development unless turned off, and
    # refused in production, which starts with no account but the admin made by `verikyb users
    # create-admin`.
    demo_mode: bool | None = None
    # Email for temporary passwords. Without a host, development writes the emails to the log, and
    # production shows the admin the password once instead.
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_sender: str | None = None  # "VeriKYB <no-reply@example.com>"
    public_url: HttpUrl | None = None  # the UI's address, for the link in those emails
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
    fixtures_dir: Path = Path("data/fixtures")  # the demo's recorded answers and synthetic world
    cache_dir: Path = Path("data/cache")  # production's own copies of the live answers: never the demo's
    models_dir: Path = Path("data/models")  # embedding and reranker models, downloaded on first use
    state_dir: Path = Path("data/state")  # uploaded documents (the tables are in Postgres)
    max_upload_mb: PositiveFloat = 10.0  # per uploaded document
    library_max_mb: PositiveFloat = 25.0  # per file an admin uploads to the shared library
    sanctions_dir: Path = Path("data/processed/sanctions")  # the lists `make lists` downloads
    # The PEP list (opensanctions_peps, ~720k entries) needs several GB of memory: opt in when needed.
    sanctions_lists: list[str] = ["ofac_sdn", "un_consolidated", "opensanctions_sanctions"]
    # The public demo never shows sanctions or adverse-media signals for real firms.
    screen_real_firms: bool = False
    cache_ttl_hours: NonNegativeFloat = 24.0

    @property
    def demo(self) -> bool:
        """Whether the demo accounts exist: development's default, never production's."""
        return self.environment is Environment.DEVELOPMENT if self.demo_mode is None else self.demo_mode

    @property
    def recordings_dir(self) -> Path:
        """Where the source clients keep answers: the demo's recordings in development (`make
        record` refreshes them), production's own cache otherwise, so a live answer is never
        mixed with the demo's, nor a demo recording ever served as a live one."""
        return self.cache_dir if self.environment is Environment.PRODUCTION else self.fixtures_dir

    @property
    def jurisdictions(self) -> tuple[str, ...]:
        """Where a request can be made. India's registry here is the demo's stand-in, synthetic
        records only, so production offers the UK's alone."""
        return ("GB",) if self.environment is Environment.PRODUCTION else ("GB", "IN")

    @model_validator(mode="before")
    @classmethod
    def _production_defaults(cls, data: Any) -> Any:
        """Production answers from the live registers and screens every firm, unless told
        otherwise (which `_production_is_clean` then refuses)."""
        if isinstance(data, dict) and _environment(data.get("environment")) is Environment.PRODUCTION:
            data = {"sources": SourceMode.LIVE, "screen_real_firms": True} | data
        return data

    @model_validator(mode="after")
    def _production_is_clean(self) -> Self:
        if self.environment is not Environment.PRODUCTION:
            return self
        if self.demo_mode:
            raise ValueError("VERIKYB_DEMO_MODE cannot be on in production: production starts clean")
        if self.sources is not SourceMode.LIVE:
            raise ValueError("VERIKYB_SOURCES must be live in production: it answers from the registers, never from the demo's recordings")
        if not self.screen_real_firms:
            raise ValueError("VERIKYB_SCREEN_REAL_FIRMS cannot be off in production: every customer there is a real firm to screen")
        return self

    @field_validator("environment", mode="before")
    @classmethod
    def _environment_names(cls, value: object) -> object:
        """The short forms people write too: "dev" and "prod", in any case. Anything else is
        refused, naming the values allowed."""
        return _environment(value) or value

    @field_validator("database_url", "test_database_url")
    @classmethod
    def _postgres_url(cls, url: SecretStr | None) -> SecretStr | None:
        """Only a Postgres URL: anything else would fail later, at the first query, less clearly."""
        if url is not None and url.get_secret_value().split("://", 1)[0] not in POSTGRES_SCHEMES:
            raise ValueError(f"must be a Postgres URL ({', '.join(s + '://' for s in POSTGRES_SCHEMES)}...)")
        return url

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
