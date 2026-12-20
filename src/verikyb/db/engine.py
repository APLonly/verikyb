"""The connection to Postgres, shared by every table.

Prepared statements are off: a pooler in transaction mode (Supabase's on port 6543, PgBouncer)
hands each transaction to any server connection, where a statement prepared on another does not
exist. Nothing here keeps state on a connection between transactions for the same reason.
"""

from sqlalchemy import Engine, create_engine

from verikyb.settings import Settings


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
    """A pooled engine: connections are checked before use, so one the server or a pooler closed
    while idle is replaced rather than failing a request."""
    return create_engine(
        sqlalchemy_url(settings),
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_pool_size,
        pool_pre_ping=True,
        pool_recycle=1800,
        connect_args={"prepare_threshold": None},
    )
