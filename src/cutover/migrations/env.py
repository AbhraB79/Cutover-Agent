"""Alembic environment. Uses the connection handed over by cutover.migrate, or
DATABASE_URL when run from the `alembic` CLI. Never calls logging.fileConfig:
that would replace our JSON logging."""

from __future__ import annotations

from alembic import context

from cutover.db import Base

target_metadata = Base.metadata


def _run(connection) -> None:  # noqa: ANN001
    # render_as_batch: SQLite cannot ALTER most things; batch mode rebuilds the table.
    context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


connection = context.config.attributes.get("connection")
if context.is_offline_mode():
    # `--sql` / sql=True: write the SQL instead of running it (Phase 9 PostgreSQL check,
    # and a DBA can review the DDL before an Azure deployment). No database needed.
    context.configure(url=context.config.get_main_option("sqlalchemy.url"), target_metadata=target_metadata,
                      literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()
elif connection is not None:
    _run(connection)
else:
    from cutover.config import get_settings
    from cutover.db import make_engine

    engine = make_engine(get_settings().database_url)
    with engine.begin() as conn:
        _run(conn)
    engine.dispose()
