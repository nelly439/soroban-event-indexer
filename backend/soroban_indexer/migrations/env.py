"""Alembic environment: online/offline migrations for SQLite and PostgreSQL."""

from __future__ import annotations

import os

from alembic import context
from sqlalchemy.engine import Connection

from soroban_indexer.config import ENV_VARS
from soroban_indexer.db import Base, make_engine

config = context.config
target_metadata = Base.metadata


def database_url() -> str:
    """URL from the programmatic caller, DATABASE_URL, or the documented default."""
    attributes = config.attributes
    from_caller = attributes.get("database_url")
    if from_caller:
        return str(from_caller)
    env_url = os.environ.get("DATABASE_URL")
    if env_url:
        return env_url
    configured = config.get_main_option("sqlalchemy.url")
    return configured or ENV_VARS["DATABASE_URL"]


def configure(connection: Connection | None = None, **kwargs: object) -> None:
    """Configure the migration context, batching alters on SQLite."""
    if connection is not None:
        kwargs["connection"] = connection
        kwargs["render_as_batch"] = connection.dialect.name == "sqlite"
    context.configure(target_metadata=target_metadata, compare_type=True, **kwargs)


def run_migrations_offline() -> None:
    """Emit SQL without a database connection."""
    configure(
        url=database_url(),
        literal_binds=True,
        render_as_batch=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations against an existing connection or a fresh engine."""
    supplied = config.attributes.get("connection")
    if supplied is not None:
        configure(connection=supplied)
        with context.begin_transaction():
            context.run_migrations()
        return

    engine = make_engine(database_url())
    try:
        with engine.begin() as connection:
            configure(connection=connection)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
