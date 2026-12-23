"""The database: URLs, migrations, the environment marker that keeps demo data out of production's
database, and the throwaway databases. Each test that changes a database's schema or marker gets
its own throwaway database, never the suite's."""

from collections.abc import Iterator

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from psycopg.pq import TransactionStatus
from pydantic import SecretStr, ValidationError
from sqlalchemy import Connection, Engine, inspect
from sqlalchemy.dialects.postgresql.base import ischema_names
from sqlalchemy.exc import OperationalError

from verikyb import cli
from verikyb.db import DatabaseNotConfiguredError, WrongEnvironmentError, conninfo, create_db_engine, prepare_database, sqlalchemy_url
from verikyb.db import engine as database
from verikyb.db.engine import at_once, warm
from verikyb.db.migrate import current, head, marked_environment, upgrade_database
from verikyb.db.schema import Vector, metadata
from verikyb.db.temporary import NoTestDatabaseError, temporary_database
from verikyb.settings import Environment, Settings

from ..conftest import EMPTIED

DEV, PROD = Environment.DEVELOPMENT, Environment.PRODUCTION


@pytest.fixture
def fresh() -> Iterator[Engine]:
    """An engine on a new, empty database: never upgraded, never marked."""
    with temporary_database(Settings()) as settings:
        engine = create_db_engine(settings)
        try:
            yield engine
        finally:
            engine.dispose()


@pytest.mark.parametrize("scheme", ["postgresql", "postgres", "postgresql+psycopg"])
def test_any_way_of_writing_a_postgres_url_is_accepted(scheme: str) -> None:
    settings = Settings(database_url=SecretStr(f"{scheme}://u:p@db.example:5432/verikyb?sslmode=require"))

    assert sqlalchemy_url(settings) == "postgresql+psycopg://u:p@db.example:5432/verikyb?sslmode=require"
    assert conninfo(settings) == "postgresql://u:p@db.example:5432/verikyb?sslmode=require"


@pytest.mark.parametrize("field", ["database_url", "test_database_url"])
def test_a_url_for_another_database_is_refused_when_read(field: str) -> None:
    with pytest.raises(ValidationError, match="must be a Postgres URL"):
        Settings(**{field: SecretStr("mysql://u:p@localhost/verikyb")})


def test_without_a_database_url_nothing_connects_and_it_says_why() -> None:
    with pytest.raises(DatabaseNotConfiguredError, match="VERIKYB_DATABASE_URL is not set"):
        create_db_engine(Settings(database_url=None))


def test_without_a_test_server_no_throwaway_database_is_made() -> None:
    with pytest.raises(NoTestDatabaseError, match="VERIKYB_TEST_DATABASE_URL"), temporary_database(Settings(test_database_url=None)):
        pass


def test_a_throwaway_database_is_dropped_afterwards() -> None:
    with temporary_database(Settings()) as settings:
        url = settings.database_url
        assert url is not None
        engine = create_db_engine(settings)
        with engine.connect():
            pass
        engine.dispose()

    gone = create_db_engine(settings)
    try:
        with pytest.raises(OperationalError, match="does not exist"):
            gone.connect()
    finally:
        gone.dispose()


def test_development_upgrades_a_new_database_and_marks_it(fresh: Engine) -> None:
    prepare_database(fresh, DEV)

    assert current(fresh) == head()
    assert marked_environment(fresh) == "development"
    assert {"audit_events", "chat_messages", "verikyb_meta"} <= set(inspect(fresh).get_table_names())


def test_upgrading_again_changes_nothing(fresh: Engine) -> None:
    upgrade_database(fresh, DEV)
    upgrade_database(fresh, DEV)

    assert (current(fresh), marked_environment(fresh)) == (head(), "development")


def test_production_never_changes_the_schema_when_it_starts(fresh: Engine) -> None:
    with pytest.raises(WrongEnvironmentError, match="run `verikyb db upgrade`"):
        prepare_database(fresh, PROD)

    assert current(fresh) is None  # nothing was created
    upgrade_database(fresh, PROD)  # the release step
    prepare_database(fresh, PROD)  # now it starts
    assert marked_environment(fresh) == "production"


@pytest.mark.parametrize(("marked", "running"), [(PROD, DEV), (DEV, PROD)])
def test_a_database_marked_for_another_environment_is_refused_unchanged(fresh: Engine, marked: Environment, running: Environment) -> None:
    upgrade_database(fresh, marked)

    for attempt in (prepare_database, upgrade_database):
        with pytest.raises(WrongEnvironmentError, match=f"belongs to {marked.value}, and this is {running.value}"):
            attempt(fresh, running)
    assert marked_environment(fresh) == marked.value


def test_the_tables_the_code_queries_are_the_tables_the_migrations_make(fresh: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(ischema_names, "vector", Vector)  # else SQLAlchemy reads pgvector's columns as unknown, and leaves them out of the comparison
    upgrade_database(fresh, DEV)

    with fresh.connect() as connection:
        differences = compare_metadata(MigrationContext.configure(connection), metadata)

    assert differences == []


def test_the_db_command_upgrades_then_reports(fresh: Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    settings = Settings(database_url=SecretStr(fresh.url.render_as_string(hide_password=False)))
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    assert cli.main(["db", "status"]) == 1  # behind: says so, changes nothing
    assert "migration none (behind: run `verikyb db upgrade`" in capsys.readouterr().out
    assert cli.main(["db", "upgrade"]) == 0
    assert f"migration {head()} (up to date); environment development; this is development" in capsys.readouterr().out


def test_the_db_command_refuses_a_database_of_another_environment(fresh: Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    upgrade_database(fresh, PROD)
    settings = Settings(database_url=SecretStr(fresh.url.render_as_string(hide_password=False)), environment=DEV)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    assert cli.main(["db", "upgrade"]) == 1
    assert "belongs to production" in capsys.readouterr().err


@pytest.mark.parametrize(("written", "environment"), [("dev", DEV), ("Development", DEV), (" prod ", PROD), ("PRODUCTION", PROD)])
def test_the_environment_takes_its_short_forms_in_any_case(written: str, environment: Environment) -> None:
    assert Settings(environment=written).environment is environment  # type: ignore[arg-type]


def test_an_unknown_environment_is_refused_naming_the_allowed_values() -> None:
    with pytest.raises(ValidationError, match="'development' or 'production'"):
        Settings(environment="staging")  # type: ignore[arg-type]


def test_every_table_is_emptied_between_tests_or_deliberately_kept() -> None:
    """A new table left out of the tests' setup would carry one test's rows into the next."""
    kept = {"users", "verikyb_meta"}  # re-seeded when changed; the environment marker
    assert set(metadata.tables) - set(EMPTIED) - kept == set()


# Round trips to a database that may be far away


@pytest.fixture
def engine() -> Iterator[Engine]:
    """An engine of the test's own on the suite's database, so its pool and listeners are its own."""
    engine = create_db_engine(Settings())
    yield engine
    engine.dispose()


def _backend(connection: Connection) -> int:
    return int(connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())


def _transaction(connection: Connection) -> TransactionStatus:
    """INTRANS: a transaction was begun and must be ended, a trip to the server each."""
    status: TransactionStatus = connection.connection.dbapi_connection.info.transaction_status  # type: ignore[union-attr]
    return status


def test_a_read_begins_no_transaction_and_leaves_its_connection_fit_for_one(engine: Engine) -> None:
    with at_once(engine) as connection:
        read, reading = _backend(connection), _transaction(connection)
    with engine.begin() as connection:  # a write that needs a transaction, on the same connection
        wrote, writing = _backend(connection), _transaction(connection)

    assert (reading, writing) == (TransactionStatus.IDLE, TransactionStatus.INTRANS)
    assert read == wrote


def test_a_write_at_once_is_kept_and_writes_that_belong_together_still_fail_together(engine: Engine) -> None:
    insert = "INSERT INTO settings (key, value, set_by, set_at) VALUES (%s, '1', 'test', now())"
    with at_once(engine) as connection:
        connection.exec_driver_sql(insert, ("one",))

    def fails_half_way() -> None:
        with engine.begin() as connection:
            connection.exec_driver_sql(insert, ("two",))
            raise ZeroDivisionError

    with pytest.raises(ZeroDivisionError):
        fails_half_way()

    with at_once(engine) as connection:
        assert connection.exec_driver_sql("SELECT key FROM settings").scalars().all() == ["one"]


def test_a_connection_just_used_is_not_checked_again_and_a_rested_one_is(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    pings: list[object] = []
    real = engine.dialect.do_ping
    monkeypatch.setattr(engine.dialect, "do_ping", lambda connection: pings.append(connection) or real(connection))

    for _ in range(3):
        with at_once(engine) as connection:
            _backend(connection)
    just_used = len(pings)
    monkeypatch.setattr(database, "REST_SECONDS", -1.0)  # as if it had rested
    with at_once(engine) as connection:
        _backend(connection)

    assert (just_used, len(pings)) == (0, 1)


def test_a_connection_the_server_closed_while_it_rested_is_replaced_unseen(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """A hosted database, or the pooler before it, closes what has been idle."""
    with at_once(engine) as connection:
        closed = _backend(connection)
    other = create_db_engine(Settings())
    with at_once(other) as connection:
        connection.exec_driver_sql(f"SELECT pg_terminate_backend({closed})")
    other.dispose()
    monkeypatch.setattr(database, "REST_SECONDS", -1.0)

    with at_once(engine) as connection:
        assert _backend(connection) != closed


def test_a_few_connections_are_opened_ahead_of_use(engine: Engine) -> None:
    warm(engine, 3)

    assert engine.pool.checkedin() == 3  # type: ignore[attr-defined]


def test_a_database_that_cannot_be_reached_is_logged_when_warming_and_never_stops_the_start(caplog: pytest.LogCaptureFixture) -> None:
    nowhere = create_db_engine(Settings(database_url=SecretStr("postgresql://nobody:nothing@127.0.0.1:1/none")))

    warm(nowhere, 2)  # does not raise

    assert "could not be opened ahead of use" in caplog.text
