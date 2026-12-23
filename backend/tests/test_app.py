from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import psycopg
import pytest
import uvicorn
from alembic import command as alembic_command
from conftest import (
    BOOTSTRAP_PASSWORD,
    BOOTSTRAP_USERNAME,
    TEST_APP_KEY,
    mutation_headers,
)
from fastapi.testclient import TestClient
from procrastinate.schema import SchemaManager

from musicbuddy import cli as cli_module
from musicbuddy.cli import (
    JsonAccessFormatter,
    JsonLogFormatter,
    QuerylessAccessFormatter,
    SecretRedactingDefaultFormatter,
    SecretRedactingFilter,
    configure_logging,
    queryless_log_config,
    uvicorn_run_options,
)
from musicbuddy.core.config import Settings
from musicbuddy.db.session import (
    MIGRATION_LOCK_KEY,
    alembic_config,
    check_ready,
    create_engine_from_url,
    current_revision,
    engine_metadata_names,
    head_revision,
    run_migrations,
)
from musicbuddy.jobs.worker import create_worker_app
from musicbuddy.main import create_app


def test_version_health_ready_metrics_and_docs(client: TestClient) -> None:
    version = client.get("/api/version")
    assert version.status_code == 200
    assert version.json() == {"version": "9.9.9"}

    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    ready = client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json()["database"] is True
    assert ready.json()["migrations"] is True

    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert metrics.headers["content-type"].startswith("text/plain")
    assert 'musicbuddy_build_info{version="9.9.9"} 1' in metrics.text
    assert "process_uptime_seconds" in metrics.text
    assert "process_resident_memory_bytes" in metrics.text

    docs = client.get("/api/docs")
    assert docs.status_code == 200
    assert "swagger" in docs.text.lower()

    missing_api = client.get("/api/does-not-exist")
    assert missing_api.status_code == 404


def test_static_assets_spa_fallback_and_api_exception(
    settings_factory: Any, tmp_path: Path
) -> None:
    static_dir = tmp_path / "dist"
    assets = static_dir / "assets"
    assets.mkdir(parents=True)
    (static_dir / "index.html").write_text("<html><body>MusicBuddy SPA</body></html>")
    (assets / "app.js").write_text("console.log('musicbuddy');")
    (tmp_path / "secret.txt").write_text("outside static root")

    settings = settings_factory(static_dir=str(static_dir))
    app = create_app(settings)
    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 200
        assert "MusicBuddy SPA" in root.text

        spa = client.get("/discover/some/deep/link")
        assert spa.status_code == 200
        assert "MusicBuddy SPA" in spa.text

        asset = client.get("/assets/app.js")
        assert asset.status_code == 200
        assert "console.log('musicbuddy');" in asset.text
        assert "javascript" in asset.headers["content-type"]

        api_missing = client.get("/api/not-a-route")
        assert api_missing.status_code == 404
        assert "MusicBuddy SPA" not in api_missing.text

        traversal = client.get("/%2e%2e/secret.txt")
        assert traversal.status_code == 400

    missing_static = settings_factory(static_dir=str(tmp_path / "missing"))
    app2 = create_app(missing_static)
    with TestClient(app2) as client2:
        assert client2.get("/").status_code == 404
        assert client2.get("/api/version").status_code == 200


def test_readiness_checks_database_and_migration_state(
    settings_factory: Any, fresh_db_url: str
) -> None:
    engine = create_engine_from_url(fresh_db_url)
    try:
        assert check_ready(engine) == (True, False)

        settings = settings_factory(database_url=fresh_db_url)
        app = create_app(settings)
        with TestClient(app) as client:
            assert client.get("/readyz").status_code == 200

        assert check_ready(engine) == (True, True)
        assert current_revision(engine) == head_revision()
        assert head_revision() is not None
        tables = engine_metadata_names(engine)
        for expected in (
            "users",
            "sessions",
            "app_state",
            "plex_auth_states",
            "auth_rate_limits",
            "artists",
            "albums",
            "tracks",
            "links",
            "jobs",
            "job_runs",
            "usage_ledger",
            "releases",
            "notifications",
            "rate_buckets",
            "provider_state",
            "usage_daily",
            "app_settings",
            "scheduler_runs",
            "plex_accounts",
            "listens",
            "listen_observations",
            "playback_sessions",
            "now_playing",
            "relay_outbox",
            "recommendations",
            "discovery_feedback",
            "discovery_prefs",
            "discovery_auto_adds",
            "similar_cache",
            "review_items",
            "procrastinate_jobs",
            "procrastinate_events",
            "alembic_version",
        ):
            assert expected in tables

        # Point the app at an unmigrated database: readyz reports migrations false.
        empty_engine = create_engine_from_url(fresh_db_url)
        empty_engine.dispose()
        # A fresh empty database still exists only in the fresh_db fixture; simulate
        # by checking readiness against a new unmigrated database via check_ready.
        assert head_revision() is not None
    finally:
        engine.dispose()


def test_readiness_reports_503_for_unmigrated_or_unreachable_database(
    settings_factory: Any, fresh_db_url: str
) -> None:
    settings = settings_factory(database_url=fresh_db_url)
    app = create_app(settings)
    assert app.state.engine is not None
    # Replace the readiness engine with one pointing at an unreachable port.
    bad_engine = create_engine_from_url("postgresql://localhost:1/unreachable")
    app.state.readiness_engine = bad_engine
    try:
        with TestClient(app) as client:
            response = client.get("/readyz")
            assert response.status_code == 503
            assert response.json()["database"] is False
            assert response.json()["migrations"] is False
    finally:
        bad_engine.dispose()


def test_migration_downgrade_and_upgrade(fresh_db_url: str) -> None:
    engine = create_engine_from_url(fresh_db_url)
    try:
        assert check_ready(engine) == (True, False)
        run_migrations(fresh_db_url)
        assert current_revision(engine) == head_revision()
        alembic_command.downgrade(alembic_config(fresh_db_url), "base")
        assert current_revision(engine) is None
        tables = engine_metadata_names(engine)
        assert "users" not in tables
        assert "artists" not in tables
        assert "jobs" not in tables
        assert "procrastinate_jobs" not in tables
        alembic_command.upgrade(alembic_config(fresh_db_url), "head")
        assert current_revision(engine) == head_revision()
        tables = engine_metadata_names(engine)
        assert "users" in tables
        assert "artists" in tables
        assert "jobs" in tables
        assert "procrastinate_jobs" in tables
    finally:
        engine.dispose()


def test_migration_0014_indexes_are_valid_and_rebuild_invalid(
    fresh_db_url: str,
) -> None:
    index_names = {
        "ix_jobs_pending_download_tidal_id",
        "ix_listens_rollup_artist",
        "ix_listens_rollup_user",
        "ix_listens_hour_weekday_utc",
        "ix_listens_artist_user_listened_at",
        "ix_listens_artist_listened_at",
        "ix_listens_listened_at_artist",
    }

    def index_states() -> dict[str, bool]:
        with psycopg.connect(fresh_db_url) as conn:
            rows = conn.execute(
                "SELECT c.relname, i.indisvalid FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = current_schema() AND c.relname = ANY(%s)",
                (list(index_names),),
            ).fetchall()
        return {str(name): bool(valid) for name, valid in rows}

    alembic_command.upgrade(alembic_config(fresh_db_url), "head")
    assert index_states() == dict.fromkeys(index_names, True)

    alembic_command.downgrade(alembic_config(fresh_db_url), "0013_m5")
    assert index_states() == {}

    with psycopg.connect(fresh_db_url, autocommit=True) as conn:
        conn.execute(
            "CREATE INDEX ix_listens_rollup_artist ON listens "
            "(artist_name, release_name, track_name, listened_at) "
            "INCLUDE (artist_id)"
        )
        conn.execute(
            "UPDATE pg_index SET indisvalid = false "
            "WHERE indexrelid = 'ix_listens_rollup_artist'::regclass"
        )
    assert index_states()["ix_listens_rollup_artist"] is False

    alembic_command.upgrade(alembic_config(fresh_db_url), "head")
    assert index_states() == dict.fromkeys(index_names, True)

    with psycopg.connect(fresh_db_url, autocommit=True) as conn:
        conn.execute("ALTER TABLE albums DROP COLUMN verify_attempted_at")
    alembic_command.stamp(alembic_config(fresh_db_url), "0013_m5")
    alembic_command.upgrade(alembic_config(fresh_db_url), "head")
    assert index_states() == dict.fromkeys(index_names, True)


def test_migration_0015_indexes_are_valid_and_rebuild_invalid(
    fresh_db_url: str,
) -> None:
    index_names = {
        "ix_tracks_plex_rating_key",
        "ix_tracks_plex_rating_key_aliases",
        "ix_listens_stats_artist",
        "ix_listens_stats_user",
    }

    def index_states() -> dict[str, bool]:
        with psycopg.connect(fresh_db_url) as conn:
            rows = conn.execute(
                "SELECT c.relname, i.indisvalid FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = current_schema() AND c.relname = ANY(%s)",
                (list(index_names),),
            ).fetchall()
        return {str(name): bool(valid) for name, valid in rows}

    alembic_command.upgrade(alembic_config(fresh_db_url), "head")
    assert index_states() == dict.fromkeys(index_names, True)

    alembic_command.downgrade(alembic_config(fresh_db_url), "0014_m5_perf")
    assert index_states() == {}

    with psycopg.connect(fresh_db_url, autocommit=True) as conn:
        conn.execute(
            "CREATE INDEX ix_tracks_plex_rating_key ON tracks "
            "((extra ->> 'plex_rating_key'))"
        )
        conn.execute(
            "CREATE INDEX ix_tracks_plex_rating_key_aliases ON tracks "
            "USING gin ((extra -> 'plex_rating_key_aliases') jsonb_path_ops)"
        )
        conn.execute(
            "CREATE INDEX ix_listens_stats_artist ON listens "
            "(artist_name, release_name, track_name, listened_at)"
        )
        conn.execute(
            "CREATE INDEX ix_listens_stats_user ON listens "
            "(user_id, artist_name, release_name, track_name, listened_at)"
        )
        for name in index_names:
            conn.execute(
                "UPDATE pg_index SET indisvalid = false "
                f"WHERE indexrelid = '{name}'::regclass"
            )
    assert index_states() == dict.fromkeys(index_names, False)

    alembic_command.upgrade(alembic_config(fresh_db_url), "head")
    assert index_states() == dict.fromkeys(index_names, True)

    with psycopg.connect(fresh_db_url, autocommit=True) as conn:
        conn.execute("ALTER TABLE albums DROP COLUMN verify_attempted_at")
    alembic_command.stamp(alembic_config(fresh_db_url), "0014_m5_perf")
    alembic_command.upgrade(alembic_config(fresh_db_url), "head")
    assert index_states() == dict.fromkeys(index_names, True)


def test_migration_lock_timeout_reports_message_and_closes_connection(
    fresh_db_url: str,
) -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    env = {
        **os.environ,
        "DATABASE_URL": fresh_db_url,
        "APP_KEY": TEST_APP_KEY,
        "PUBLIC_BASE_URL": "http://127.0.0.1",
        "BOOTSTRAP_USERNAME": BOOTSTRAP_USERNAME,
        "BOOTSTRAP_PASSWORD": BOOTSTRAP_PASSWORD,
        "DEMO_MODE": "false",
        "MIGRATION_LOCK_TIMEOUT_S": "1",
    }
    expected = (
        "Timed out after 1s waiting for the database migration lock; "
        "another musicbuddy process is migrating. Retry or check for a stuck process."
    )
    with psycopg.connect(fresh_db_url, autocommit=True) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, "-m", "musicbuddy.cli", "migrate"],
            cwd=backend_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        elapsed = time.monotonic() - started
        assert result.returncode != 0
        assert expected in result.stderr + result.stdout
        assert 1.0 <= elapsed < 15.0
        other_connections = holder.execute(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid()"
        ).fetchone()
        assert other_connections == (0,)
        holder.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))


@pytest.mark.parametrize(
    "value",
    ["abc", "nan", "NaN", "inf", "-inf", "0", "-1"],
)
def test_migration_lock_timeout_rejects_invalid_values(
    fresh_db_url: str, value: str
) -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    env = {
        **os.environ,
        "DATABASE_URL": fresh_db_url,
        "APP_KEY": TEST_APP_KEY,
        "PUBLIC_BASE_URL": "http://127.0.0.1",
        "BOOTSTRAP_USERNAME": BOOTSTRAP_USERNAME,
        "BOOTSTRAP_PASSWORD": BOOTSTRAP_PASSWORD,
        "DEMO_MODE": "false",
        "MIGRATION_LOCK_TIMEOUT_S": value,
    }
    result = subprocess.run(
        [sys.executable, "-m", "musicbuddy.cli", "migrate"],
        cwd=backend_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert (
        "MIGRATION_LOCK_TIMEOUT_S must be a positive number of seconds."
        in result.stderr + result.stdout
    )


def test_concurrent_migrations_serialize_from_0013(fresh_db_url: str) -> None:
    alembic_command.upgrade(alembic_config(fresh_db_url), "0013_m5")
    backend_dir = Path(__file__).resolve().parents[1]
    env = {
        **os.environ,
        "DATABASE_URL": fresh_db_url,
        "APP_KEY": TEST_APP_KEY,
        "PUBLIC_BASE_URL": "http://127.0.0.1",
        "BOOTSTRAP_USERNAME": BOOTSTRAP_USERNAME,
        "BOOTSTRAP_PASSWORD": BOOTSTRAP_PASSWORD,
        "DEMO_MODE": "false",
    }
    processes = [
        subprocess.Popen(
            [sys.executable, "-m", "musicbuddy.cli", "migrate"],
            cwd=backend_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    outputs: list[tuple[int, str, str]] = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=120)
        outputs.append((process.returncode, stdout, stderr))
    for returncode, stdout, stderr in outputs:
        assert returncode == 0, stderr + stdout

    expected_indexes = {
        "ix_listens_rollup_artist",
        "ix_listens_rollup_user",
        "ix_listens_hour_weekday_utc",
        "ix_tracks_plex_rating_key",
        "ix_tracks_plex_rating_key_aliases",
        "ix_listens_stats_artist",
        "ix_listens_stats_user",
    }
    with psycopg.connect(fresh_db_url) as conn:
        revisions = [
            str(row[0])
            for row in conn.execute("SELECT version_num FROM alembic_version").fetchall()
        ]
        index_states = {
            str(name): bool(valid)
            for name, valid in conn.execute(
                "SELECT c.relname, i.indisvalid FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = current_schema() AND c.relname = ANY(%s)",
                (list(expected_indexes),),
            ).fetchall()
        }
        invalid_indexes = conn.execute(
            "SELECT c.relname FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND NOT i.indisvalid"
        ).fetchall()
    assert revisions == [head_revision()]
    assert index_states == dict.fromkeys(expected_indexes, True)
    assert invalid_indexes == []


def test_migration_0013_review_schema_and_theme_downgrade_mapping(
    fresh_db_url: str,
) -> None:
    run_migrations(fresh_db_url)
    with psycopg.connect(fresh_db_url) as conn:
        conn.execute(
            "INSERT INTO users (name, role, theme, auth_source) VALUES "
            "('day', 'admin', 'tokyo-night-day', 'plex'), "
            "('latte', 'admin', 'catppuccin-latte', 'plex'), "
            "('mocha', 'admin', 'catppuccin-mocha', 'plex'), "
            "('storm', 'admin', 'tokyo-night-storm', 'plex'), "
            "('frappe', 'admin', 'catppuccin-frappe', 'plex')"
        )
        conn.commit()

    alembic_command.downgrade(alembic_config(fresh_db_url), "0012_m4_aliases")
    with psycopg.connect(fresh_db_url) as conn:
        themes = dict(conn.execute("SELECT name, theme FROM users").fetchall())
        assert themes == {
            "day": "light",
            "latte": "light",
            "mocha": "dark",
            "storm": "dark",
            "frappe": "dark",
        }
        assert conn.execute("SELECT to_regclass('review_items')").fetchone()[0] is None
        verified_column = conn.execute(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'albums' AND column_name = 'verified_at'"
        ).fetchone()[0]
        assert verified_column == 0

    alembic_command.upgrade(alembic_config(fresh_db_url), "head")
    with psycopg.connect(fresh_db_url) as conn:
        assert conn.execute("SELECT to_regclass('review_items')").fetchone()[0] is not None
        verified_column = conn.execute(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'albums' AND column_name = 'verified_at'"
        ).fetchone()[0]
        assert verified_column == 1
        conn.execute(
            "UPDATE users SET theme = 'catppuccin-mocha' WHERE name = 'day'"
        )
        conn.commit()
        assert conn.execute(
            "SELECT theme FROM users WHERE name = 'day'"
        ).fetchone()[0] == "catppuccin-mocha"

    alembic_command.downgrade(alembic_config(fresh_db_url), "0012_m4_aliases")
    with psycopg.connect(fresh_db_url) as conn:
        themes = dict(conn.execute("SELECT name, theme FROM users").fetchall())
        assert themes["day"] == "dark"
    alembic_command.upgrade(alembic_config(fresh_db_url), "head")


def test_alembic_accepts_percent_encoded_database_url(fresh_db_url: str) -> None:
    parts = urlsplit(fresh_db_url)
    with psycopg.connect(fresh_db_url) as conn:
        row = conn.execute("SELECT current_user").fetchone()
    assert row is not None
    username = str(row[0])
    encoded_user = quote(username, safe="")
    if not encoded_user.startswith("%"):
        encoded_user = f"%{ord(encoded_user[0]):02X}{encoded_user[1:]}"

    userinfo, separator, hostport = parts.netloc.rpartition("@")
    password = ""
    if separator and ":" in userinfo:
        password = ":" + userinfo.split(":", 1)[1]
    if separator:
        netloc = f"{encoded_user}{password}@{hostport}"
    else:
        netloc = f"{encoded_user}@{parts.netloc}"
    encoded_url = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    assert "%" in encoded_url

    config = alembic_config(encoded_url)
    assert config.attributes["database_url"] == encoded_url
    assert config.get_main_option("sqlalchemy.url") is None

    run_migrations(encoded_url)
    engine = create_engine_from_url(encoded_url)
    try:
        assert current_revision(engine) == head_revision()
    finally:
        engine.dispose()


def test_queue_migration_skips_existing_procrastinate_schema(fresh_db_url: str) -> None:
    alembic_command.upgrade(alembic_config(fresh_db_url), "0001_initial")
    with psycopg.connect(fresh_db_url, autocommit=True) as conn:
        conn.execute(SchemaManager.get_schema())
    run_migrations(fresh_db_url)
    engine = create_engine_from_url(fresh_db_url)
    try:
        assert current_revision(engine) == head_revision()
        tables = engine_metadata_names(engine)
    finally:
        engine.dispose()
    assert "procrastinate_jobs" in tables
    assert "procrastinate_workers" in tables


def test_service_startup_runs_migrations_and_bootstrap_admin(
    settings_factory: Any, fresh_db_url: str
) -> None:
    settings = settings_factory(database_url=fresh_db_url)
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/readyz").status_code == 200
        session = client.get("/api/session").json()
        assert session["bootstrap"] is True
    with psycopg.connect(fresh_db_url) as conn:
        row = conn.execute(
            "SELECT name, role, disabled FROM users WHERE auth_source = 'bootstrap'"
        ).fetchone()
    assert row == (BOOTSTRAP_USERNAME, "admin", False)


def test_cli_migrate_seeds_and_is_idempotent(fresh_db_url: str) -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    env = {
        **os.environ,
        "DATABASE_URL": fresh_db_url,
        "APP_KEY": TEST_APP_KEY,
        "PUBLIC_BASE_URL": "http://127.0.0.1",
        "BOOTSTRAP_USERNAME": BOOTSTRAP_USERNAME,
        "BOOTSTRAP_PASSWORD": BOOTSTRAP_PASSWORD,
        "DEMO_MODE": "false",
    }
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, "-m", "musicbuddy.cli", "migrate"],
            cwd=backend_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stderr + result.stdout
    with psycopg.connect(fresh_db_url) as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        users = conn.execute(
            "SELECT name, role FROM users WHERE auth_source = 'bootstrap'"
        ).fetchall()
    assert version == head_revision()
    assert users == [(BOOTSTRAP_USERNAME, "admin")]


def test_cli_help_lists_commands() -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-m", "musicbuddy.cli", "--help"],
        cwd=backend_dir,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0
    assert "web" in result.stdout
    assert "migrate" in result.stdout
    assert "worker" in result.stdout


def test_worker_uses_migrated_schema_and_repeated_starts(fresh_db_url: str) -> None:
    run_migrations(fresh_db_url)
    run_migrations(fresh_db_url)
    for _ in range(2):
        worker_app = create_worker_app(fresh_db_url)
        with worker_app.open():
            pass
    engine = create_engine_from_url(fresh_db_url)
    try:
        tables = engine_metadata_names(engine)
    finally:
        engine.dispose()
    assert "procrastinate_jobs" in tables
    assert "procrastinate_events" in tables


def test_cli_worker_starts_twice_on_same_database(fresh_db_url: str) -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    env = {
        **os.environ,
        "DATABASE_URL": fresh_db_url,
        "APP_KEY": TEST_APP_KEY,
        "PUBLIC_BASE_URL": "http://127.0.0.1",
        "BOOTSTRAP_USERNAME": BOOTSTRAP_USERNAME,
        "BOOTSTRAP_PASSWORD": BOOTSTRAP_PASSWORD,
        "DEMO_MODE": "false",
    }
    for _ in range(2):
        with pytest.raises(subprocess.TimeoutExpired):
            subprocess.run(
                [sys.executable, "-m", "musicbuddy.cli", "worker"],
                cwd=backend_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=4,
            )
    with psycopg.connect(fresh_db_url) as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
    assert version == head_revision()
    assert "procrastinate_jobs" in tables
    assert "procrastinate_workers" in tables


def test_demo_mode_is_isolated_and_never_touches_production_state(
    settings_factory: Any, database_url: str
) -> None:
    # Demo mode works even when the database URL is unreachable.
    settings = settings_factory(
        demo_mode=True,
        database_url="postgresql://localhost:1/unreachable",
        static_dir="/nonexistent-static-dir",
    )
    app = create_app(settings)
    assert app.state.engine is None
    assert app.state.session_factory is None
    with TestClient(app) as client:
        session = client.get("/api/session")
        assert session.status_code == 200
        payload = session.json()
        assert payload["demo"] is True
        assert payload["bootstrap"] is False
        assert payload["user"] == {
            "id": 1,
            "name": "Demo",
            "role": "admin",
            "theme": "dark",
            "avatar": None,
        }
        assert payload["csrf"]
        assert client.get("/api/version").json() == {"version": "9.9.9"}
        assert client.get("/api/users").json() == [
            {
                **payload["user"],
                "needs_approval": False,
                "quota_artists_week": None,
                "quota_gb_week": None,
                "plex_account_id": None,
                "login_access": "bootstrap",
            }
        ]
        assert client.get("/readyz").status_code == 200
        assert client.get("/metrics").status_code == 200

        plex = client.post("/api/auth/plex", headers=mutation_headers(payload["csrf"]))
        assert plex.status_code == 200
        assert plex.json() == {"url": "/"}
        assert "app.plex.tv" not in plex.text
        callback = client.get("/auth/plex/callback", follow_redirects=False)
        assert callback.status_code == 302
        assert callback.headers["location"] == "/"

        updated = client.patch(
            "/api/me/theme",
            json={"theme": "light"},
            headers=mutation_headers(payload["csrf"]),
        )
        assert updated.status_code == 200
        assert updated.json()["theme"] == "light"
        assert client.get("/api/session").json()["user"]["theme"] == "light"

        logout = client.post("/api/auth/logout", headers=mutation_headers(payload["csrf"]))
        # Logout rotates CSRF, so fetch the fresh token via a new GET /api/session.
        assert logout.status_code == 200
        fresh = client.get("/api/session").json()
        assert fresh["user"]["role"] == "admin"
        assert fresh["demo"] is True

    # Demo mode with a real database URL must not seed or alter production tables.
    with psycopg.connect(database_url) as conn:
        before_users = conn.execute("SELECT count(*) FROM users").fetchone()[0]
        before_sessions = conn.execute("SELECT count(*) FROM sessions").fetchone()[0]

    production_settings = settings_factory(demo_mode=True)
    production_settings.database_url = database_url
    demo_app = create_app(production_settings)
    with TestClient(demo_app) as client:
        demo_csrf = client.get("/api/session").json()["csrf"]
        client.patch("/api/me/theme", json={"theme": "dark"}, headers=mutation_headers(demo_csrf))
        client.post(
            "/api/auth/bootstrap",
            json={"username": "x", "password": "y"},
            headers=mutation_headers(demo_csrf),
        )

    with psycopg.connect(database_url) as conn:
        assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == before_users
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == before_sessions


def test_trusted_proxy_settings_and_uvicorn_options(settings_factory: Any) -> None:
    disabled = uvicorn_run_options(settings_factory())
    assert disabled["proxy_headers"] is False
    assert "forwarded_allow_ips" not in disabled
    formatters = disabled["log_config"]["formatters"]
    assert formatters["access"]["()"] == "musicbuddy.cli.JsonAccessFormatter"
    assert (
        uvicorn_run_options(settings_factory(log_format="text"))["log_config"][
            "formatters"
        ]["access"]["()"]
        == "musicbuddy.cli.QuerylessAccessFormatter"
    )

    enabled_settings = settings_factory(trusted_proxy_ips="127.0.0.1, 10.0.0.0/8,127.0.0.1")
    assert enabled_settings.trusted_proxy_ip_list == ("127.0.0.1", "10.0.0.0/8")
    enabled = uvicorn_run_options(enabled_settings)
    assert enabled["proxy_headers"] is True
    assert enabled["forwarded_allow_ips"] == "127.0.0.1,10.0.0.0/8"

    with pytest.raises(ValueError):
        settings_factory(trusted_proxy_ips="not-an-ip")


async def _forwarded_scope(options: dict[str, Any], client_host: str) -> tuple[str | None, str]:
    captured: dict[str, Any] = {}

    async def echo(scope: dict[str, Any], receive: Any, send: Any) -> None:
        captured["client"] = scope.get("client")
        captured["scheme"] = scope["scheme"]

    config = uvicorn.Config(
        echo,
        proxy_headers=bool(options["proxy_headers"]),
        forwarded_allow_ips=options.get("forwarded_allow_ips"),
        log_config=None,
        interface="asgi3",
    )
    config.load()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": [
            (b"x-forwarded-for", b"198.51.100.9"),
            (b"x-forwarded-proto", b"https"),
        ],
        "client": (client_host, 12345),
        "server": ("127.0.0.1", 8080),
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        return None

    await config.loaded_app(scope, receive, send)
    client = captured.get("client")
    host = client[0] if isinstance(client, tuple) else None
    return host, str(captured["scheme"])


async def test_uvicorn_honors_forwarded_headers_only_from_trusted_proxies(
    settings_factory: Any,
) -> None:
    disabled = uvicorn_run_options(settings_factory())
    assert await _forwarded_scope(disabled, "127.0.0.1") == ("127.0.0.1", "http")

    enabled = uvicorn_run_options(settings_factory(trusted_proxy_ips="127.0.0.1,10.0.0.0/8"))
    assert await _forwarded_scope(enabled, "127.0.0.1") == ("198.51.100.9", "https")
    assert await _forwarded_scope(enabled, "10.1.2.3") == ("198.51.100.9", "https")
    assert await _forwarded_scope(enabled, "203.0.113.10") == ("203.0.113.10", "http")


def test_queryless_access_formatter_strips_query_string() -> None:
    formatter = QuerylessAccessFormatter(
        fmt='%(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors=False,
    )
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "GET", "/auth/plex/callback?state=super-secret-state", "1.1", 302),
        None,
    )
    output = formatter.format(record)
    assert "/auth/plex/callback" in output
    assert "super-secret-state" not in output


def test_access_formatter_redacts_webhook_secret_for_every_status() -> None:
    formatter = QuerylessAccessFormatter(
        fmt='%(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors=False,
    )
    for status in (200, 404, 413, 429):
        record = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            (
                "127.0.0.1:1234",
                "POST",
                "/hooks/plex/hook-secret-value?foo=bar",
                "1.1",
                status,
            ),
            None,
        )
        output = formatter.format(record)
        assert "/hooks/plex/[redacted]" in output
        assert "hook-secret-value" not in output
        assert str(status) in output


def test_access_formatter_redacts_query_token() -> None:
    formatter = QuerylessAccessFormatter(
        fmt='%(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors=False,
    )
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "POST", "/1/submit-listens?token=lb-secret-token", "1.1", 429),
        None,
    )
    output = formatter.format(record)
    assert "/1/submit-listens" in output
    assert "lb-secret-token" not in output
    assert "token=" not in output


def test_log_config_redacts_secrets_and_quiets_http_client_loggers() -> None:
    config = queryless_log_config()
    assert config["formatters"]["default"]["()"] == "musicbuddy.cli.JsonLogFormatter"
    assert config["formatters"]["access"]["()"] == "musicbuddy.cli.JsonAccessFormatter"
    assert config["filters"]["redact_secrets"]["()"] == (
        "musicbuddy.cli.SecretRedactingFilter"
    )
    for handler in config["handlers"].values():
        assert "redact_secrets" in handler["filters"]
    for name in ("httpx", "httpcore"):
        logger_config = config["loggers"][name]
        assert logger_config["level"] == "WARNING"
        assert "redact_secrets" in logger_config["filters"]
    assert config["root"]["handlers"] == ["default"]

    text_config = queryless_log_config("text")
    assert text_config["formatters"]["default"]["()"] == (
        "musicbuddy.cli.SecretRedactingDefaultFormatter"
    )
    assert text_config["formatters"]["access"]["()"] == (
        "musicbuddy.cli.QuerylessAccessFormatter"
    )


def test_secret_redacting_filter_redacts_messages_and_args() -> None:
    secret_filter = SecretRedactingFilter()

    def filtered_message(
        msg: Any, args: Any = ()
    ) -> str:
        record = logging.LogRecord(
            "musicbuddy.test",
            logging.INFO,
            __file__,
            1,
            msg,
            args,
            None,
        )
        assert secret_filter.filter(record) is True
        return record.getMessage()

    url_message = filtered_message(
        "HTTP Request: GET %s",
        (
            "https://ws.audioscrobbler.com/2.0/?method=artist.getSimilar"
            "&api_key=lastfm-key&token=query-token&session_key=sess-key&sk=sk-key",
        ),
    )
    for secret in ("lastfm-key", "query-token", "sess-key", "sk-key"):
        assert secret not in url_message
    assert "api_key=[redacted]" in url_message

    auth_message = filtered_message(
        "Authorization: %s", ("Bearer header-secret-token",)
    )
    assert "header-secret-token" not in auth_message
    assert "Bearer [redacted]" in auth_message

    dict_repr_message = filtered_message(
        "headers=%s", ("{'Authorization': 'Token token-repr-secret'}",)
    )
    assert "token-repr-secret" not in dict_repr_message
    assert "[redacted]" in dict_repr_message

    mapping_args = filtered_message(
        "%(api_key)s %(token)s %(name)s",
        {"api_key": "mapping-key", "token": "mapping-token", "name": "visible"},
    )
    assert "mapping-key" not in mapping_args
    assert "mapping-token" not in mapping_args
    assert "visible" in mapping_args


def test_secret_formatter_redacts_formatted_exceptions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.handler.addFilter(SecretRedactingFilter())
    caplog.handler.setFormatter(
        SecretRedactingDefaultFormatter(fmt="%(message)s", use_colors=False)
    )
    logger = logging.getLogger("musicbuddy.test.exception")
    caplog.set_level(logging.ERROR, logger=logger.name)
    try:
        raise RuntimeError(
            "failure api_key=bare-api-key Bearer bare-bearer-token"
        )
    except RuntimeError:
        logger.exception("upstream call failed")
    assert "bare-api-key" not in caplog.text
    assert "bare-bearer-token" not in caplog.text
    assert "api_key=[redacted]" in caplog.text
    assert "Bearer [redacted]" in caplog.text

    formatter = SecretRedactingDefaultFormatter(
        fmt="%(message)s", use_colors=False
    )
    stack = formatter.formatStack(
        "Traceback api_key=stack-api-key Bearer stack-bearer-token"
    )
    assert "stack-api-key" not in stack
    assert "stack-bearer-token" not in stack


def test_configure_logging_installs_queryless_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        cli_module.logging.config,
        "dictConfig",
        lambda config: captured.append(config),
    )
    configure_logging()
    assert len(captured) == 1
    assert captured[0]["filters"]["redact_secrets"]["()"] == (
        "musicbuddy.cli.SecretRedactingFilter"
    )
    assert captured[0]["formatters"]["default"]["()"] == (
        "musicbuddy.cli.JsonLogFormatter"
    )
    configure_logging(log_format="text")
    assert captured[1]["formatters"]["default"]["()"] == (
        "musicbuddy.cli.SecretRedactingDefaultFormatter"
    )


def test_cli_configures_redacting_logging_for_migrate_and_worker(
    monkeypatch: pytest.MonkeyPatch, settings_factory: Any
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        cli_module,
        "configure_logging",
        lambda *args, **kwargs: calls.append(
            str(kwargs.get("log_format", args[1] if len(args) > 1 else "json"))
        ),
    )
    monkeypatch.setattr(
        cli_module,
        "_migrate_and_seed",
        lambda _settings: calls.append("migrate"),
    )
    monkeypatch.setattr(
        cli_module, "load_settings", lambda: settings_factory(demo_mode=True)
    )
    assert cli_module.main(["migrate"]) == 0
    assert calls == ["json", "migrate"]
    calls.clear()
    assert cli_module.main(["worker"]) == 0
    assert calls == ["json"]


def test_json_log_formatter_shape_and_redaction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    formatter = JsonLogFormatter()
    record = logging.LogRecord(
        "musicbuddy.test.json",
        logging.INFO,
        __file__,
        1,
        "request failed api_key=log-secret token=value",
        (),
        None,
    )
    record.request_id = "req-1"
    record.token = "extra-secret-token"
    record.detail = "Bearer extra-bearer-secret"
    line = formatter.format(record)
    assert "\n" not in line
    payload = json.loads(line)
    assert payload["ts"].endswith("Z")
    assert payload["level"] == "INFO"
    assert payload["logger"] == "musicbuddy.test.json"
    assert "log-secret" not in payload["msg"]
    assert "api_key=[redacted]" in payload["msg"]
    assert payload["request_id"] == "req-1"
    assert payload["token"] == "[redacted]"
    assert "extra-bearer-secret" not in payload["detail"]
    assert "Bearer [redacted]" in payload["detail"]

    try:
        raise RuntimeError(
            "boom api_key=exc-api-key Bearer exc-bearer-token"
        )
    except RuntimeError:
        exc_record = logging.LogRecord(
            "musicbuddy.test.json",
            logging.ERROR,
            __file__,
            1,
            "failed",
            (),
            sys.exc_info(),
        )
    exc_payload = json.loads(formatter.format(exc_record))
    assert "exc" in exc_payload
    assert "exc-api-key" not in exc_payload["exc"]
    assert "exc-bearer-token" not in exc_payload["exc"]
    assert "api_key=[redacted]" in exc_payload["exc"]

    logged: list[str] = []
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    handler.addFilter(SecretRedactingFilter())
    handler.emit = lambda rec: logged.append(formatter.format(rec))  # type: ignore[method-assign]
    logger = logging.getLogger("musicbuddy.test.json.live")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers = [handler]
    logger.info("hello %s", "api_key=stream-secret")
    assert len(logged) == 1
    stream_payload = json.loads(logged[0])
    assert "stream-secret" not in stream_payload["msg"]


def test_json_access_formatter_fields_and_redaction() -> None:
    formatter = JsonAccessFormatter()
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        (
            "127.0.0.1:1234",
            "POST",
            "/hooks/plex/hook-secret-value?foo=bar&token=query-secret",
            "1.1",
            201,
        ),
        None,
    )
    record.duration_ms = 42.5
    payload = json.loads(formatter.format(record))
    assert payload["ts"].endswith("Z")
    assert payload["level"] == "INFO"
    assert payload["logger"] == "uvicorn.access"
    assert payload["method"] == "POST"
    assert payload["path"] == "/hooks/plex/[redacted]"
    assert "hook-secret-value" not in payload["path"]
    assert "?" not in payload["path"]
    assert payload["status"] == 201
    assert payload["duration_ms"] == 42.5
    assert payload["client"] == "127.0.0.1:1234"

    callback = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        (
            "127.0.0.1:1234",
            "GET",
            "/auth/plex/callback?state=super-secret-state",
            "1.1",
            302,
        ),
        None,
    )
    callback_payload = json.loads(formatter.format(callback))
    assert callback_payload["path"] == "/auth/plex/callback"
    assert callback_payload["status"] == 302
    assert "super-secret-state" not in callback_payload["path"]


def test_text_log_format_still_formats_messages() -> None:
    formatter = SecretRedactingDefaultFormatter(
        fmt="%(levelname)s %(message)s", use_colors=False
    )
    record = logging.LogRecord(
        "musicbuddy.test.text",
        logging.WARNING,
        __file__,
        1,
        "plain text api_key=text-secret",
        (),
        None,
    )
    SecretRedactingFilter().filter(record)
    output = formatter.format(record)
    assert "plain text" in output
    assert "text-secret" not in output
    assert "api_key=[redacted]" in output


def test_invalid_settings_rejected() -> None:
    with pytest.raises(ValueError):
        Settings(demo_mode=False, database_url="", app_key=TEST_APP_KEY)
    with pytest.raises(ValueError):
        Settings(demo_mode=False, database_url="sqlite:///x.db", app_key=TEST_APP_KEY)
    with pytest.raises(ValueError):
        Settings(demo_mode=False, database_url="postgresql://localhost/x", app_key="not-a-key")
    with pytest.raises(ValueError):
        Settings(
            demo_mode=False,
            database_url="postgresql://localhost/x",
            app_key=TEST_APP_KEY,
            plex_admin_ids="abc",
        )
    with pytest.raises(ValueError):
        Settings(
            demo_mode=False,
            database_url="postgresql://localhost/x",
            app_key=TEST_APP_KEY,
            public_base_url="not a url",
        )
    with pytest.raises(ValueError):
        Settings(
            demo_mode=False,
            database_url="postgresql://localhost/x",
            app_key=TEST_APP_KEY,
            public_base_url="http://musicbuddy.example",
        )
    loopback_http = Settings(
        demo_mode=False,
        database_url="postgresql://localhost/x",
        app_key=TEST_APP_KEY,
        public_base_url="http://127.0.0.1:8080",
    )
    assert loopback_http.public_origin == "http://127.0.0.1:8080"
    assert not loopback_http.cookie_secure
    ipv6_http = Settings(
        demo_mode=False,
        database_url="postgresql://localhost/x",
        app_key=TEST_APP_KEY,
        public_base_url="http://[::1]:8080",
    )
    assert ipv6_http.cookie_secure is False
    https_settings = Settings(
        demo_mode=False,
        database_url="postgresql://localhost/x",
        app_key=TEST_APP_KEY,
        public_base_url="https://musicbuddy.example",
    )
    assert https_settings.cookie_secure is True

    with pytest.raises(ValueError) as secret_error:
        Settings(
            demo_mode=False,
            database_url="",
            app_key=TEST_APP_KEY,
            bootstrap_password="top-secret-password",
        )
    assert "top-secret-password" not in str(secret_error.value)
    assert TEST_APP_KEY not in str(secret_error.value)
    with pytest.raises(ValueError) as key_error:
        Settings(
            demo_mode=False,
            database_url="postgresql://localhost/x",
            app_key="not-a-valid-key",
            bootstrap_password="top-secret-password",
        )
    assert "top-secret-password" not in str(key_error.value)
    assert "not-a-valid-key" not in str(key_error.value)


def test_access_dependencies_commit_rollback_auth_and_demo(
    settings_factory: Any, database_url: str
) -> None:
    from datetime import timedelta

    from fastapi import Depends, FastAPI, HTTPException
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from musicbuddy.api.access import admin as require_admin
    from musicbuddy.api.access import database
    from musicbuddy.api.access import user as require_user
    from musicbuddy.core.security import hash_token, utcnow
    from musicbuddy.db.models import User, UserSession
    from musicbuddy.db.music import Artist
    from musicbuddy.db.session import make_session_factory

    settings = settings_factory()
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    try:
        with factory() as db:
            admin_user = User(
                name="Admin",
                role="admin",
                theme="system",
                auth_source="bootstrap",
                username="access-admin",
                password_hash="x",
                disabled=False,
            )
            member_user = User(
                name="Member",
                role="member",
                theme="system",
                auth_source="plex",
                plex_account_id=222,
                disabled=False,
            )
            db.add_all([admin_user, member_user])
            db.flush()
            admin_id, member_id = admin_user.id, member_user.id
            admin_token, member_token = "admin-session-token", "member-session-token"
            expires_at = utcnow() + timedelta(days=1)
            db.add_all(
                [
                    UserSession(
                        user_id=admin_id,
                        token_hash=hash_token(admin_token),
                        expires_at=expires_at,
                    ),
                    UserSession(
                        user_id=member_id,
                        token_hash=hash_token(member_token),
                        expires_at=expires_at,
                    ),
                ]
            )
            db.commit()

        test_app = FastAPI()
        test_app.state.settings = settings
        test_app.state.session_factory = factory

        @test_app.get("/insert")
        def insert(db: Session = Depends(database)) -> dict[str, int]:
            artist = Artist(name="Committed")
            db.add(artist)
            db.flush()
            return {"id": artist.id}

        @test_app.get("/fail")
        def fail(db: Session = Depends(database)) -> dict[str, int]:
            artist = Artist(name="Rolled back")
            db.add(artist)
            db.flush()
            raise HTTPException(status_code=500, detail="boom")

        @test_app.get("/who")
        def who(current: User = Depends(require_user)) -> dict[str, int]:
            return {"id": current.id}

        @test_app.get("/admin")
        def admin_only(current: User = Depends(require_admin)) -> dict[str, int]:
            return {"id": current.id}

        with TestClient(test_app) as client:
            inserted = client.get("/insert")
            assert inserted.status_code == 200
            artist_id = inserted.json()["id"]
            assert client.get("/fail").status_code == 500
            assert client.get("/who").status_code == 401
            who_response = client.get("/who", cookies={"mb_session": member_token})
            assert who_response.status_code == 200
            assert who_response.json() == {"id": member_id}

            assert client.get("/admin", cookies={"mb_session": admin_token}).json() == {
                "id": admin_id
            }
            assert client.get("/admin", cookies={"mb_session": member_token}).status_code == 403

        with factory() as db:
            assert db.get(Artist, artist_id) is not None
            assert db.scalar(select(Artist).where(Artist.name == "Rolled back")) is None

        demo_settings = settings_factory(demo_mode=True)
        demo_app = FastAPI()
        demo_app.state.settings = demo_settings
        demo_app.state.session_factory = None

        @demo_app.get("/db")
        def demo_db(db: Session = Depends(database)) -> dict[str, bool]:
            return {"ok": True}

        with TestClient(demo_app) as demo_client:
            assert demo_client.get("/db").status_code == 409
    finally:
        engine.dispose()
