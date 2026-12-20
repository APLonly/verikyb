"""The database: URLs, migrations, the environment marker that keeps demo data out of production's
database, and the throwaway databases. Each test that changes a database's schema or marker gets
its own throwaway database, never the suite's."""

from collections.abc import Iterator

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from pydantic import SecretStr, ValidationError
from sqlalchemy import Engine, inspect
from sqlalchemy.exc import OperationalError

from verikyb import cli
from verikyb.db import DatabaseNotConfiguredError, WrongEnvironmentError, conninfo, create_db_engine, prepare_database, sqlalchemy_url
from verikyb.db.migrate import current, head, marked_environment, upgrade_database
from verikyb.db.schema import metadata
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


def test_the_tables_the_code_queries_are_the_tables_the_migrations_make(fresh: Engine) -> None:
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
