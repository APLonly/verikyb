"""The connection to Postgres, shared by every table.

Prepared statements are off: a pooler in transaction mode (Supabase's on port 6543, PgBouncer)
hands each transaction to any server connection, where a statement prepared on another does not
exist. Nothing here keeps state on a connection between transactions for the same reason.

The database is often far away (a hosted one in another region: 100 to 200 ms for each round
trip), so what counts is how many trips a page makes. A read or a one-statement write takes one
(`at_once`), where a transaction takes three; a connection that was just used is not checked again;
and a few are opened before anyone needs them, since opening one takes about ten trips.
"""

import logging
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Connection, Engine, create_engine, event
from sqlalchemy.exc import InvalidatePoolError, SQLAlchemyError

from verikyb.settings import Settings

logger = logging.getLogger(__name__)
REST_SECONDS = 30.0  # a connection unused for longer is checked before it is used
WARM_CONNECTIONS = 3  # opened at start-up: a page asks for several things at once
# Kept alive on the wire, so a router between here and the database never drops one silently.
KEEPALIVE: dict[str, Any] = {"connect_timeout": 15, "keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3}


class DatabaseNotConfiguredError(RuntimeError):
    """VERIKYB_DATABASE_URL is not set."""


def _url(settings: Settings) -> str:
    if settings.database_url is None:
        raise DatabaseNotConfiguredError("VERIKYB_DATABASE_URL is not set: VeriKYB keeps its tables in Postgres")
    return settings.database_url.get_secret_value()


def sqlalchemy_url(settings: Settings) -> str:
    """The URL with the psycopg 3 driver named, however it was written."""
    scheme, rest = _url(settings).split("://", 1)
    return f"postgresql+psycopg://{rest}" if scheme != "postgresql+psycopg" else f"{scheme}://{rest}"


def conninfo(settings: Settings) -> str:
    """The URL as psycopg itself takes it (LangGraph's checkpointer connects with psycopg directly)."""
    return "postgresql://" + _url(settings).split("://", 1)[1]


def create_db_engine(settings: Settings) -> Engine:
    """A pooled engine. The connection used last is used first, so it seldom rests long enough to be
    checked; one the server or a pooler closed meanwhile is found by that check, and replaced."""
    engine = create_engine(sqlalchemy_url(settings), pool_size=settings.db_pool_size, max_overflow=settings.db_pool_size, pool_use_lifo=True, connect_args={"prepare_threshold": None, **KEEPALIVE})

    @event.listens_for(engine, "checkin")
    def rested(_: Any, record: Any) -> None:
        record.info["rested_at"] = time.monotonic()

    @event.listens_for(engine, "checkout")
    def checked(connection: Any, record: Any, _: Any) -> None:
        if time.monotonic() - record.info.get("rested_at", time.monotonic()) > REST_SECONDS:
            try:
                engine.dialect.do_ping(connection)
            except engine.dialect.loaded_dbapi.Error as error:
                raise InvalidatePoolError from error  # the others rested as long: all are replaced

    return engine


@contextmanager
def at_once(engine: Engine) -> Iterator[Connection]:
    """A connection on which each statement is a transaction of its own, in one round trip: for
    reading, and for a write that is a single statement. Writes that belong together need
    `engine.begin()`."""
    with engine.connect() as connection:
        yield connection.execution_options(isolation_level="AUTOCOMMIT")


def warm(engine: Engine, connections: int = WARM_CONNECTIONS) -> None:
    """Opens a few connections at the same time and leaves them in the pool. A database that cannot
    be reached is only logged: whoever needs it next gets the error."""

    def opened(_: int) -> None:
        with at_once(engine) as connection:
            connection.exec_driver_sql("SELECT pg_sleep(0.05)")  # held until the others are open too

    try:
        with ThreadPoolExecutor(connections) as pool:
            list(pool.map(opened, range(connections)))
    except SQLAlchemyError as error:
        logger.warning("the database connections could not be opened ahead of use: %s", error)
