"""Throwaway databases, for the tests and the evaluations: created on the server
VERIKYB_TEST_DATABASE_URL names, brought up to date, and dropped afterwards, so a run never
touches a real database and never sees another run's rows."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg import sql
from pydantic import SecretStr

from verikyb.settings import Settings


class NoTestDatabaseError(RuntimeError):
    """VERIKYB_TEST_DATABASE_URL is not set."""


def _with_database(url: str, name: str) -> str:
    """The URL with its database replaced (and any query string kept)."""
    head, _, rest = url.partition("://")
    authority, _, tail = rest.partition("/")
    query = tail.partition("?")[2]
    return f"{head}://{authority}/{name}" + (f"?{query}" if query else "")


def create_database(server_url: str, prefix: str = "verikyb_tmp") -> str:
    """A new, empty database on the server; returns its URL."""
    name = f"{prefix}_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(_psycopg(server_url), autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    return _with_database(server_url, name)


def drop_database(server_url: str, url: str) -> None:
    """Drops the database `url` names, closing any connection still open to it."""
    name = url.partition("://")[2].partition("/")[2].partition("?")[0]
    with psycopg.connect(_psycopg(server_url), autocommit=True) as connection:
        connection.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@contextmanager
def temporary_database(settings: Settings, prefix: str = "verikyb_tmp") -> Iterator[Settings]:
    """The settings pointed at a new database for the length of the block, then dropped."""
    if settings.test_database_url is None:
        raise NoTestDatabaseError("VERIKYB_TEST_DATABASE_URL is not set: it names the Postgres server for throwaway databases (tests and evaluations)")
    server = settings.test_database_url.get_secret_value()
    url = create_database(server, prefix)
    try:
        yield settings.model_copy(update={"database_url": SecretStr(url)})
    finally:
        drop_database(server, url)


def _psycopg(url: str) -> str:
    return "postgresql://" + url.partition("://")[2]
