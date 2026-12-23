"""Database engine, migrations and bootstrap initialization."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session, sessionmaker

from musicbuddy.core.config import Settings
from musicbuddy.core.security import hash_password
from musicbuddy.db.models import AppState, User

MIGRATION_LOCK_KEY = 727274  # Postgres advisory lock key for migrations.
BOOTSTRAP_SEED_LOCK_KEY = 727275  # Postgres advisory lock key for bootstrap seeding.
READINESS_STATEMENT_TIMEOUT_MS = 2000
READINESS_WARNING_INTERVAL_SECONDS = 60.0

logger = logging.getLogger(__name__)
_readiness_warning_times: dict[str, float] = {}
_readiness_warning_lock = threading.Lock()


def to_sqlalchemy_url(database_url: str) -> str:
    if database_url.startswith("postgresql+psycopg://"):
        return database_url
    if database_url.startswith("postgresql://"):
        return "postgresql+psycopg://" + database_url[len("postgresql://") :]
    if database_url.startswith("postgres://"):
        return "postgresql+psycopg://" + database_url[len("postgres://") :]
    raise ValueError("DATABASE_URL must be a postgresql:// URL")


def to_psycopg_conninfo(database_url: str) -> str:
    if database_url.startswith("postgresql+psycopg://"):
        return "postgresql://" + database_url[len("postgresql+psycopg://") :]
    if database_url.startswith("postgres://"):
        return "postgresql://" + database_url[len("postgres://") :]
    return database_url


def create_engine_from_url(database_url: str) -> Engine:
    return create_engine(
        to_sqlalchemy_url(database_url),
        pool_pre_ping=True,
        pool_timeout=10,
        future=True,
    )


def create_readiness_engine_from_url(database_url: str) -> Engine:
    return create_engine(
        to_sqlalchemy_url(database_url),
        pool_pre_ping=True,
        pool_size=1,
        max_overflow=1,
        pool_timeout=2,
        connect_args={
            "connect_timeout": 2,
        },
        future=True,
    )


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, class_=Session)


def migrations_dir() -> Path:
    return Path(__file__).resolve().parent / "migrations"


def alembic_config(database_url: str | None = None) -> Config:
    config = Config()
    config.set_main_option("script_location", str(migrations_dir()))
    config.set_main_option("prepend_sys_path", str(Path(__file__).resolve().parents[2]))
    config.set_main_option("path_separator", "os")
    if database_url is not None:
        # Keep the URL out of ConfigParser options so percent-encoded credentials
        # are not interpreted as interpolation placeholders.
        config.attributes["database_url"] = database_url
    return config


def run_migrations(database_url: str) -> None:
    """Apply all Alembic migrations; env.py holds the PostgreSQL advisory lock."""
    config = alembic_config(database_url)
    command.upgrade(config, "head")


@lru_cache(maxsize=1)
def head_revision() -> str | None:
    script = ScriptDirectory.from_config(alembic_config())
    heads = script.get_heads()
    if len(heads) != 1:
        return None
    return heads[0]


def _revision_on(connection: Connection) -> str | None:
    exists = connection.execute(
        text("SELECT to_regclass('public.alembic_version') IS NOT NULL")
    ).scalar_one()
    if not exists:
        return None
    return connection.execute(
        text("SELECT version_num FROM alembic_version")
    ).scalar_one_or_none()


def current_revision(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return _revision_on(connection)


def _redact_password(message: str) -> str:
    return re.sub(
        r"(?i)\bpassword\s*=\s*(?:'[^']*'|\"[^\"]*\"|\S+)",
        "password=***",
        message,
    )


def _warn_readiness_once(key: str, message: str) -> None:
    now = time.monotonic()
    with _readiness_warning_lock:
        last = _readiness_warning_times.get(key)
        if last is not None and now - last < READINESS_WARNING_INTERVAL_SECONDS:
            return
        _readiness_warning_times[key] = now
    logger.warning(message)


def check_ready(engine: Engine) -> tuple[bool, bool]:
    """Return (database_ok, migrations_current) using one connection."""
    try:
        with engine.connect() as connection:
            with connection.begin():
                connection.execute(
                    text(
                        "SELECT set_config('statement_timeout', :timeout, true)"
                    ),
                    {"timeout": str(READINESS_STATEMENT_TIMEOUT_MS)},
                )
                connection.execute(text("SELECT 1"))
                current = _revision_on(connection)
        head = head_revision()
    except Exception as exc:
        message = _redact_password(str(exc))
        _warn_readiness_once(
            "database",
            f"readiness database check failed: {type(exc).__name__}: {message}",
        )
        return False, False
    migrations_ok = current is not None and current == head
    if not migrations_ok:
        _warn_readiness_once(
            "migrations",
            "readiness migrations not current: "
            f"current={current!r} head={head!r}",
        )
    return True, migrations_ok


def seed_bootstrap_admin(session_factory: sessionmaker[Session], settings: Settings) -> None:
    """Create the environment-provided bootstrap admin once, on first start."""
    with session_factory() as db:
        with db.begin():
            # The singleton row may not exist yet, so lock an advisory key before
            # selecting to serialize concurrent first-start seeding.
            db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": BOOTSTRAP_SEED_LOCK_KEY})
            state = db.execute(
                select(AppState).where(AppState.id == 1).with_for_update()
            ).scalar_one_or_none()
            if state is None:
                state = AppState(id=1, bootstrap_initialized=False, bootstrap_disabled=False)
                db.add(state)
                db.flush()
            if state.bootstrap_initialized:
                return
            state.bootstrap_initialized = True
            if not settings.bootstrap_configured:
                return
            username = settings.bootstrap_username.strip()
            password_hash = hash_password(settings.bootstrap_password)
            user = User(
                name=username,
                role="admin",
                theme="system",
                auth_source="bootstrap",
                username=username,
                password_hash=password_hash,
                plex_account_id=None,
                disabled=False,
            )
            db.add(user)
            db.flush()
            state.bootstrap_user_id = user.id


def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    with factory() as session:
        yield session


def engine_metadata_names(engine: Engine) -> list[str]:
    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
        ).all()
    return [str(row[0]) for row in rows]
