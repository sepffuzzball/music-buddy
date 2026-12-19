"""Alembic migration environment."""

from __future__ import annotations

import math
import os
import time
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool, text

from musicbuddy.db.models import Base
from musicbuddy.db.session import MIGRATION_LOCK_KEY, to_sqlalchemy_url

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_url() -> str:
    explicit = config.attributes.get("database_url")
    if explicit:
        return to_sqlalchemy_url(str(explicit))
    env_url = os.environ.get("DATABASE_URL")
    if env_url:
        return to_sqlalchemy_url(env_url)
    configured = config.get_main_option("sqlalchemy.url")
    if not configured:
        raise RuntimeError("DATABASE_URL is required to run migrations")
    return to_sqlalchemy_url(configured)


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _database_url()
    connectable = engine_from_config(section, prefix="sqlalchemy.", poolclass=pool.NullPool)

    raw_timeout = os.environ.get("MIGRATION_LOCK_TIMEOUT_S", "600")
    try:
        timeout = float(raw_timeout)
    except ValueError:
        timeout = math.nan
    if not math.isfinite(timeout) or timeout <= 0:
        raise RuntimeError("MIGRATION_LOCK_TIMEOUT_S must be a positive number of seconds.")

    # Hold a session-level advisory lock on a dedicated connection for the whole
    # migration run. Migrations that build indexes concurrently commit the
    # migration connection's transaction, which would release a transaction-level
    # lock while concurrent index builds are still in flight. Poll with
    # pg_try_advisory_lock in autocommit mode so a runner waiting for the lock is
    # idle between attempts instead of blocking inside a transaction whose
    # snapshot would block the other runner's CREATE INDEX CONCURRENTLY.
    with connectable.connect() as lock_connection:
        postgresql = lock_connection.dialect.name == "postgresql"
        if postgresql:
            lock_connection.execution_options(isolation_level="AUTOCOMMIT")
            deadline = time.monotonic() + timeout
            while True:
                acquired = lock_connection.execute(
                    text("SELECT pg_try_advisory_lock(:key)"),
                    {"key": MIGRATION_LOCK_KEY},
                ).scalar_one()
                if acquired:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        f"Timed out after {timeout:g}s waiting for the database "
                        "migration lock; another musicbuddy process is migrating. "
                        "Retry or check for a stuck process."
                    )
                time.sleep(min(0.05, remaining))
        try:
            with connectable.connect() as connection:
                context.configure(connection=connection, target_metadata=target_metadata)
                with context.begin_transaction():
                    context.run_migrations()
        finally:
            if postgresql:
                lock_connection.execute(
                    text("SELECT pg_advisory_unlock(:key)"),
                    {"key": MIGRATION_LOCK_KEY},
                )


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
