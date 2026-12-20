"""Brings a database up to date, and checks it belongs to this environment.

The first upgrade marks the database with the environment that ran it. From then on a database
marked `production` refuses a development run (whose demo data would land in it), and the other
way round. In development the API upgrades the database itself when it starts; in production the
schema is changed only by `verikyb db upgrade`, run on purpose, and the API refuses to start on
a database that is behind.
"""

from pathlib import Path

from alembic.command import upgrade
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect, select
from sqlalchemy.dialects.postgresql import insert

from verikyb.db.schema import meta
from verikyb.settings import Environment

MIGRATIONS = Path(__file__).parent / "migrations"
ENVIRONMENT_KEY = "environment"


class WrongEnvironmentError(RuntimeError):
    """The database is marked for another environment, or is not at the schema this code needs."""


def _config() -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    return config


def head() -> str:
    """The newest migration this code knows."""
    revision = ScriptDirectory.from_config(_config()).get_current_head()
    if revision is None:
        raise RuntimeError(f"no migrations in {MIGRATIONS}")
    return revision


def current(engine: Engine) -> str | None:
    """The database's migration, or None for a database never upgraded."""
    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def marked_environment(engine: Engine) -> str | None:
    """The environment the database belongs to, or None before its first upgrade."""
    if not inspect(engine).has_table(meta.name):
        return None
    with engine.connect() as connection:
        return connection.execute(select(meta.c.value).where(meta.c.key == ENVIRONMENT_KEY)).scalar_one_or_none()


def upgrade_database(engine: Engine, environment: Environment) -> None:
    """Every pending migration, then the environment marker if the database has none yet. A database
    marked for another environment is refused before anything changes."""
    _check_marker(engine, environment)
    config = _config()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        upgrade(config, "head")
    with engine.begin() as connection:
        connection.execute(insert(meta).values(key=ENVIRONMENT_KEY, value=environment.value).on_conflict_do_nothing())
    _check_marker(engine, environment)  # two first upgrades racing: only one marker won


def prepare_database(engine: Engine, environment: Environment) -> None:
    """What the API runs as it starts: in development, upgrade; in production, only check, since the
    schema changes there by `verikyb db upgrade` alone."""
    if environment is Environment.DEVELOPMENT:
        upgrade_database(engine, environment)
        return
    _check_marker(engine, environment)
    found, needed = current(engine), head()
    if found != needed:
        raise WrongEnvironmentError(f"the database is at migration {found or 'none'}, and this code needs {needed}: run `verikyb db upgrade`")
    if marked_environment(engine) is None:
        raise WrongEnvironmentError("the database has no environment marker: run `verikyb db upgrade`")


def _check_marker(engine: Engine, environment: Environment) -> None:
    marked = marked_environment(engine)
    if marked is not None and marked != environment.value:
        raise WrongEnvironmentError(f"the database belongs to {marked}, and this is {environment.value}: check VERIKYB_DATABASE_URL and VERIKYB_ENVIRONMENT")
