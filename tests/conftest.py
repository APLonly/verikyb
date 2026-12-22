"""Shared fixtures. The suite runs offline: every external call has a fake or a recorded fixture.

The tables are in Postgres: the suite creates its own database on the server
VERIKYB_TEST_DATABASE_URL names (from the environment or .env), which must be on this machine,
empties its tables before each test, and drops it at the end.
"""

import os
import socket
from asyncio.proactor_events import BaseProactorEventLoop
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import tldextract
from dotenv import dotenv_values
from pydantic import SecretStr
from sqlalchemy import text

from verikyb.accounts import passwords
from verikyb.accounts import store as account_store
from verikyb.accounts.store import AccountStore
from verikyb.config import load_yaml
from verikyb.db import create_db_engine
from verikyb.db.migrate import upgrade_database
from verikyb.db.temporary import create_database, drop_database
from verikyb.llm.gateway import LLMGateway, ModelsConfig
from verikyb.settings import Environment, Settings
from verikyb.sources import http as source_http

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
_real_connect = socket.socket.connect
_real_getaddrinfo = socket.getaddrinfo
_real_sock_connect = BaseProactorEventLoop.sock_connect

# Presidio's email recognizer checks domains with tldextract, which on its first run for each Python
# version downloads the public suffix list (the cache is keyed by version, so a patch upgrade empties
# it). The offline guard below is not an error tldextract falls back from, so it uses the list it ships.
tldextract.tldextract.TLD_EXTRACTOR = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None)


ROOT = Path(__file__).resolve().parents[1]
TEST_SERVER = "VERIKYB_TEST_DATABASE_URL"
CHECKPOINT_TABLES = ("checkpoint_writes", "checkpoint_blobs", "checkpoints")
_database: dict[str, str] = {}  # "server" and "url" of this run's database


def pytest_configure(config: pytest.Config) -> None:
    """Creates this run's database and points every Settings() at it, before any test module is
    imported (some build their settings at import)."""
    server = os.environ.get(TEST_SERVER) or dotenv_values(ROOT / ".env").get(TEST_SERVER)
    if not server:
        pytest.exit(f"{TEST_SERVER} is not set: the tests need a Postgres server on this machine (see README)", returncode=4)
    if urlsplit(server).hostname not in LOOPBACK:
        pytest.exit(f"{TEST_SERVER} must name a server on this machine, never a shared or cloud one", returncode=4)
    url = create_database(server, "verikyb_test")
    _database.update(server=server, url=url)
    os.environ.update({"VERIKYB_DATABASE_URL": url, "VERIKYB_ENVIRONMENT": Environment.DEVELOPMENT, TEST_SERVER: server})
    engine = create_db_engine(Settings(database_url=SecretStr(url)))
    try:
        upgrade_database(engine, Environment.DEVELOPMENT)
    finally:
        engine.dispose()


def pytest_unconfigure(config: pytest.Config) -> None:
    if _database:
        drop_database(_database["server"], _database["url"])


@pytest.fixture(autouse=True)
def _cheap_password_hashes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hashes at a low cost, so tests that make accounts stay quick; each hash records its own cost,
    so checking works the same. (test_accounts checks production's cost.)"""
    monkeypatch.setattr(passwords, "COST", (2**10, 8, 1))


@pytest.fixture(autouse=True)
def _busy_sources_recover_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A source that is busy is asked a second time after a pause, which no test needs to sit out."""
    monkeypatch.setattr(source_http, "RETRY_PAUSE", 0)


@pytest.fixture(scope="session")
def db_engine() -> Any:
    engine = create_db_engine(Settings())
    yield engine
    engine.dispose()


EMPTIED = ("audit_events", "chat_messages", "account_events", "llm_calls", "model_prices", "settings", "request_summaries", "admin_events", "policy_chunks", "evidence_vectors", "library_documents", *CHECKPOINT_TABLES)
_demo_users: dict[str, str] = {}  # the users table's checksum just after the demo accounts were made


@pytest.fixture(autouse=True)
def _empty_tables(db_engine: Any) -> None:
    """Every test starts on empty tables: no request, audit event, message, checkpoint, price or
    passage left by another, and exactly the five demo accounts as development has them. (The
    marker of the database's environment stays.)

    Only what a test changed is put back, as most tests write no table at all: one query finds the
    tables that have rows (and which exist yet: LangGraph makes its own on first use), and compares
    the users table with its checksum after seeding. Emptying every table before every test cost
    about 0.2 seconds a test, minutes over the suite."""
    with db_engine.connect() as connection:
        present = set(connection.execute(text("SELECT name FROM unnest(CAST(:names AS text[])) AS name WHERE to_regclass(name) IS NOT NULL"), {"names": list(EMPTIED)}).scalars())
        checks = [f"SELECT '{name}' WHERE EXISTS (SELECT 1 FROM {name})" for name in EMPTIED if name in present]
        written = set(connection.execute(text(" UNION ALL ".join(checks))).scalars()) if checks else set()
        users = connection.execute(text(USERS_CHECKSUM)).scalar_one()
    users_changed = users != _demo_users.get("checksum")
    if written or users_changed:
        with db_engine.begin() as connection:
            connection.execute(text(f"TRUNCATE {', '.join(sorted(written | ({'users'} if users_changed else set())))} RESTART IDENTITY"))
    if users_changed:
        AccountStore(db_engine).ensure_demo_users()
        with db_engine.connect() as connection:
            _demo_users["checksum"] = connection.execute(text(USERS_CHECKSUM)).scalar_one()
    for known in account_store._KNOWN.values():  # what the last test's process learned of the accounts
        known.clear()


USERS_CHECKSUM = "SELECT md5(coalesce(string_agg(u::text, '|' ORDER BY u.id), '')) FROM users u"


def _refuse_beyond_loopback(host: Any, action: str) -> None:
    if isinstance(host, bytes):
        host = host.decode()
    if host is not None and host not in LOOPBACK:
        raise RuntimeError(f"tests must run offline, but one {action} {host}")


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any test that connects beyond this machine. Loopback stays open because the
    asyncio event loop on Windows talks to itself over a local socket pair."""

    def guarded_connect(sock: socket.socket, address: Any) -> None:
        _refuse_beyond_loopback(address[0] if isinstance(address, tuple) else address, "connected to")
        _real_connect(sock, address)

    def guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        _refuse_beyond_loopback(host, "looked up")
        return _real_getaddrinfo(host, *args, **kwargs)

    async def guarded_sock_connect(loop: Any, sock: socket.socket, address: Any) -> None:
        _refuse_beyond_loopback(address[0] if isinstance(address, tuple) else address, "connected to")
        await _real_sock_connect(loop, sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(BaseProactorEventLoop, "sock_connect", guarded_sock_connect)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def config_dir() -> Path:
    return CONFIG_DIR


@pytest.fixture
def fake_gateway() -> Callable[..., LLMGateway]:

    def build(failing: frozenset[str] = frozenset()) -> LLMGateway:
        config = load_yaml(CONFIG_DIR / "models.yaml", ModelsConfig)
        for route in config.model_list:
            failed = route.model_name in failing
            reply = "litellm.InternalServerError" if failed else route.model_name
            route.litellm_params["mock_response"] = reply
        return LLMGateway(config.model_copy(update={"num_retries": 0}))

    return build
