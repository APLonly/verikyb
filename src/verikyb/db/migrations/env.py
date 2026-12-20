"""Alembic's entry point. Runs only with the connection `verikyb.db.migrate` hands it; two processes
upgrading at once are serialised by a transaction-scoped advisory lock, which a pooler in
transaction mode keeps (it holds the server connection for the whole transaction)."""

from alembic import context
from sqlalchemy import Connection, text

from verikyb.db.schema import metadata

MIGRATION_LOCK = 4_731_337  # any constant: the key of the advisory lock


def run() -> None:
    connection: Connection = context.config.attributes["connection"]
    context.configure(connection=connection, target_metadata=metadata, transaction_per_migration=False)
    with context.begin_transaction():
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK})
        context.run_migrations()


run()
