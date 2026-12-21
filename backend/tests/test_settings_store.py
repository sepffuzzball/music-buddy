from __future__ import annotations

import logging

import psycopg
import pytest
from alembic import command as alembic_command
from conftest import TEST_APP_KEY
from psycopg import errors as pg_errors
from pydantic import ValidationError
from sqlalchemy import select

from musicbuddy.core import settings_store
from musicbuddy.core.settings_store import (
    SECRET_KEYS,
    AppSettings,
    DiscoverySettings,
    apprise_urls,
    load,
    public_view,
    update,
)
from musicbuddy.db.music import AppSetting, Job
from musicbuddy.db.session import (
    alembic_config,
    create_engine_from_url,
    current_revision,
    make_session_factory,
    run_migrations,
)
from musicbuddy.jobs import library


def test_settings_defaults() -> None:
    settings = AppSettings()
    assert settings.musicbrainz_rps == 1.0
    assert settings.tidal_rps == 2.0
    assert settings.tidal_burst == 5
    assert settings.lastfm_rps == 1.0
    assert settings.download_concurrency == 1
    assert settings.track_pause_s == (2.0, 8.0)
    assert settings.album_pause_s == (30.0, 90.0)
    assert settings.bandwidth_mb_s == 20.0
    assert settings.daily_tracks == 500
    assert settings.daily_gb == 25.0
    assert settings.disk_min_free_pct == 10.0
    assert settings.quiet_hours_start is None
    assert settings.quiet_hours_end is None
    assert settings.timezone == "UTC"
    assert settings.schedules == {
        "plex_poll": "*/10 * * * *",
        "plex_accounts_sync": "15 3 * * *",
        "plex_library_map": "45 3 * * *",
        "release_check": "0 */6 * * *",
        "discovery": "0 3 * * *",
        "discography_sync": "0 2 * * *",
        "metadata_verify": "0 4 * * *",
        "quality_scan": "0 5 * * 0",
        "link_health": "0 * * * *",
        "recycle_purge": "30 4 * * *",
        "listen_match": "*/30 * * * *",
    }
    assert settings.apprise_urls == []
    assert settings.singles_policy == "replace"
    assert settings.standard_only is False
    assert settings.allow_lossy is False
    assert settings.auto_download is True
    assert settings.recycle_days == 14
    assert settings.review_threshold == 0.9
    assert settings.discovery == DiscoverySettings()
    discovery = settings.discovery
    assert discovery.source_weights == {
        "listenbrainz": 1.0,
        "lastfm": 0.8,
        "tidal": 0.6,
    }
    assert discovery.half_life_days == 30
    assert discovery.window_days == 90
    assert discovery.max_seeds == 25
    assert discovery.favorite_weight == 0.5
    assert discovery.agreement_boost == 0.25
    assert discovery.popularity_damping == 0.3
    assert discovery.popularity_pivot == 100_000
    assert discovery.snooze_days == 30
    assert discovery.promote_plays == 5
    assert discovery.cache_days == 7
    assert discovery.feed_size == 50
    assert settings.metadata.authority.ids == "musicbrainz"
    assert settings.metadata.authority.structure == "musicbrainz"
    assert settings.metadata.authority.availability == "tidal"
    assert settings.metadata.authority.quality == "tidal"
    assert settings.metadata.authority.explicit == "tidal"
    assert settings.metadata.authority.artwork == ["tidal", "coverartarchive"]
    assert settings.metadata.autofix == ["ids", "explicit", "artwork"]
    assert settings.metadata.nights == 7
    assert settings.library.duplicates_policy == "review"
    assert settings.library.upgrades_enabled is True
    assert SECRET_KEYS == {"apprise_urls"}


@pytest.mark.parametrize(
    "patch",
    [
        {"download_concurrency": 0},
        {"download_concurrency": 3},
        {"musicbrainz_rps": 0},
        {"tidal_burst": 0},
        {"track_pause_s": (-1, 5)},
        {"track_pause_s": (10, 5)},
        {"album_pause_s": (5, 1)},
        {"disk_min_free_pct": 101},
        {"review_threshold": 1.5},
        {"review_threshold": 0.4},
        {"quiet_hours_start": "25:00"},
        {"quiet_hours_end": "7:00"},
        {"timezone": "Not/A_Zone"},
        {"schedules": {"plex_poll": "* * *"}},
        {"schedules": {"release_check": "every six hours"}},
        {"singles_policy": "other"},
        {"apprise_urls": ["   "]},
        {"apprise_urls": ["not-a-url"]},
        {"apprise_urls": ["ntfy://"]},
        {"apprise_urls": ["http://[broken"]},
        {"discovery": {"half_life_days": 0}},
        {"discovery": {"window_days": 0}},
        {"discovery": {"max_seeds": 0}},
        {"discovery": {"favorite_weight": -0.1}},
        {"discovery": {"favorite_weight": 1.5}},
        {"discovery": {"agreement_boost": -0.1}},
        {"discovery": {"popularity_damping": -0.1}},
        {"discovery": {"popularity_pivot": 0}},
        {"discovery": {"snooze_days": -1}},
        {"discovery": {"promote_plays": -1}},
        {"discovery": {"cache_days": -1}},
        {"discovery": {"feed_size": 0}},
        {"discovery": {"source_weights": {"bogus": 1.0}}},
        {
            "discovery": {
                "source_weights": {"listenbrainz": -1.0, "lastfm": 0.8, "tidal": 0.6}
            }
        },
        {"discovery": {"source_weights": {"listenbrainz": 1.0}}},
        {"discovery": {"unknown": 1}},
        {"metadata": {"authority": {"ids": "tidal"}}},
        {"metadata": {"authority": {"artwork": []}}},
        {"metadata": {"authority": {"artwork": ["tidal", "tidal"]}}},
        {"metadata": {"autofix": ["bogus"]}},
        {"metadata": {"autofix": ["ids", "ids"]}},
        {"metadata": {"nights": 0}},
        {"metadata": {"unknown": 1}},
        {"library": {"duplicates_policy": "other"}},
        {"library": {"upgrades_enabled": "maybe"}},
        {"library": {"unknown": 1}},
    ],
)
def test_settings_validation_rejects_invalid_values(
    database_url: str, patch: dict[str, object]
) -> None:
    run_migrations(database_url)
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            with pytest.raises(ValidationError):
                update(db, patch)
            assert db.scalars(select(AppSetting)).all() == []
    finally:
        engine.dispose()


def test_settings_update_rejects_unknown_keys_and_round_trips(database_url: str) -> None:
    run_migrations(database_url)
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            assert load(db) == AppSettings()
            with pytest.raises(ValueError, match="nope"):
                update(db, {"nope": 1})
            assert db.scalars(select(AppSetting)).all() == []

            updated = update(
                db,
                {
                    "download_concurrency": 2,
                    "quiet_hours_start": "23:30",
                    "quiet_hours_end": "06:00",
                    "timezone": "Europe/Berlin",
                    "apprise_urls": ["ntfy://host/topic"],
                    "schedules": {"plex_poll": "*/5 * * * *"},
                    "metadata": {"nights": 3, "autofix": ["ids"]},
                    "library": {"duplicates_policy": "keep_best", "upgrades_enabled": False},
                },
                app_key=TEST_APP_KEY,
            )
            assert updated.download_concurrency == 2
            assert updated.timezone == "Europe/Berlin"
            assert updated.track_pause_s == (2.0, 8.0)
            assert updated.metadata.nights == 3
            assert updated.metadata.autofix == ["ids"]
            assert updated.library.duplicates_policy == "keep_best"
            assert updated.library.upgrades_enabled is False
            stored_keys = set(db.scalars(select(AppSetting.key)).all())
            assert stored_keys == {
                "download_concurrency",
                "quiet_hours_start",
                "quiet_hours_end",
                "timezone",
                "apprise_urls",
                "schedules",
                "metadata",
                "library",
            }

            # Unchanged values are not rewritten.
            update(db, {"download_concurrency": 2}, app_key=TEST_APP_KEY)
            assert set(db.scalars(select(AppSetting.key)).all()) == stored_keys

        with factory() as db:
            reloaded = load(db, TEST_APP_KEY)
            assert reloaded.download_concurrency == 2
            assert reloaded.quiet_hours_start == "23:30"
            assert reloaded.quiet_hours_end == "06:00"
            assert reloaded.timezone == "Europe/Berlin"
            assert reloaded.apprise_urls == ["ntfy://host/topic"]
            assert reloaded.schedules["plex_poll"] == "*/5 * * * *"
            assert reloaded.metadata.nights == 3
            assert reloaded.metadata.autofix == ["ids"]
            assert reloaded.library.duplicates_policy == "keep_best"
            assert reloaded.library.upgrades_enabled is False
            # Defaults remain for keys that were never stored.
            assert reloaded.bandwidth_mb_s == 20.0
            # Without the app key, secrets are reported empty.
            assert load(db).apprise_urls == []
    finally:
        engine.dispose()


def test_discovery_settings_update_round_trips(database_url: str) -> None:
    run_migrations(database_url)
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        weights = {"listenbrainz": 1.0, "lastfm": 0.5, "tidal": 0.25}
        with factory() as db:
            updated = update(
                db,
                {
                    "discovery": {
                        "source_weights": weights,
                        "half_life_days": 14,
                        "feed_size": 20,
                    }
                },
            )
            assert updated.discovery.source_weights == weights
            assert updated.discovery.half_life_days == 14
            assert updated.discovery.feed_size == 20
            assert set(db.scalars(select(AppSetting.key)).all()) == {"discovery"}

        with factory() as db:
            reloaded = load(db)
            assert reloaded.discovery.source_weights == weights
            assert reloaded.discovery.half_life_days == 14
            assert reloaded.discovery.feed_size == 20
            assert reloaded.discovery.window_days == 90
    finally:
        engine.dispose()


def test_apprise_urls_are_encrypted_at_rest_and_need_key(database_url: str) -> None:
    run_migrations(database_url)
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        raw_urls = ["ntfy://user:secret@host/topic", "discord://webhook/token-secret"]
        with factory() as db:
            update(db, {"apprise_urls": raw_urls}, app_key=TEST_APP_KEY)
            row = db.get(AppSetting, "apprise_urls")
            assert row is not None
            assert isinstance(row.value, str)
            assert raw_urls[0] not in row.value
            assert "secret" not in row.value
            assert "token-secret" not in row.value

            assert load(db).apprise_urls == []
            assert load(db, TEST_APP_KEY).apprise_urls == raw_urls
            assert apprise_urls(db, TEST_APP_KEY) == raw_urls
            assert apprise_urls(db, None) == []

            with pytest.raises(ValueError, match="app_key"):
                update(db, {"apprise_urls": ["ntfy://host/other"]})

            update(db, {"daily_tracks": 42})
            assert load(db, TEST_APP_KEY).apprise_urls == raw_urls
    finally:
        engine.dispose()


def test_encrypt_legacy_rewrites_plaintext_apprise_urls(database_url: str) -> None:
    run_migrations(database_url)
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        raw_urls = ["ntfy://user:secret@host/topic"]
        with factory() as db:
            db.add(AppSetting(key="apprise_urls", value=list(raw_urls)))
            db.commit()

        with factory() as db:
            assert settings_store.encrypt_legacy(db, TEST_APP_KEY) is True

        with factory() as db:
            row = db.get(AppSetting, "apprise_urls")
            assert row is not None
            assert isinstance(row.value, str)
            assert raw_urls[0] not in row.value
            assert "secret" not in row.value
            assert apprise_urls(db, TEST_APP_KEY) == raw_urls
            assert load(db, TEST_APP_KEY).apprise_urls == raw_urls
            assert settings_store.encrypt_legacy(db, TEST_APP_KEY) is False
    finally:
        engine.dispose()


def test_load_with_wrong_key_returns_empty_and_logs_once(
    database_url: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_migrations(database_url)
    engine = create_engine_from_url(database_url)
    wrong_key = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            update(db, {"apprise_urls": ["ntfy://host/topic"]}, app_key=TEST_APP_KEY)
            monkeypatch.setattr(settings_store, "_CONFIG_ERROR_LOGGED", False)
            with caplog.at_level(logging.ERROR, logger="musicbuddy.core.settings_store"):
                assert load(db, wrong_key).apprise_urls == []
                assert load(db, wrong_key).apprise_urls == []
        messages = [
            record.getMessage()
            for record in caplog.records
            if "APP_KEY cannot decrypt stored settings" in record.getMessage()
        ]
        assert len(messages) == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "value",
    [
        "plain-text-not-ciphertext",
        ["not-a-url"],
        ["ntfy://host/topic", 123],
        {"unexpected": True},
    ],
)
def test_encrypt_legacy_leaves_non_convertible_values_untouched(
    database_url: str, value: object
) -> None:
    run_migrations(database_url)
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            db.add(AppSetting(key="apprise_urls", value=value))
            db.commit()
        with factory() as db:
            with pytest.raises(ValueError, match="APP_KEY cannot decrypt stored settings"):
                settings_store.encrypt_legacy(db, TEST_APP_KEY)
            db.rollback()
        with factory() as db:
            row = db.get(AppSetting, "apprise_urls")
            assert row is not None
            assert row.value == value
    finally:
        engine.dispose()


def test_encrypt_legacy_does_not_overwrite_ciphertext_from_other_key(
    database_url: str,
) -> None:
    run_migrations(database_url)
    engine = create_engine_from_url(database_url)
    other_key = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            update(
                db,
                {"apprise_urls": ["ntfy://host/topic"]},
                app_key=TEST_APP_KEY,
            )
            original = db.get(AppSetting, "apprise_urls")
            assert original is not None
            original_value = original.value
        with factory() as db:
            with pytest.raises(ValueError, match="APP_KEY cannot decrypt stored settings"):
                settings_store.encrypt_legacy(db, other_key)
            db.rollback()
        with factory() as db:
            row = db.get(AppSetting, "apprise_urls")
            assert row is not None
            assert row.value == original_value
            assert apprise_urls(db, TEST_APP_KEY) == ["ntfy://host/topic"]
    finally:
        engine.dispose()


def test_0008_migration_marks_existing_delivered_rows(fresh_db_url: str) -> None:
    config = alembic_config(fresh_db_url)
    engine = create_engine_from_url(fresh_db_url)
    try:
        alembic_command.upgrade(config, "0007_m2_r2")
        with psycopg.connect(fresh_db_url, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO notifications (kind, title, body, delivered_at) "
                "VALUES ('downloaded', 'Sent', 'Body', now())"
            )
            conn.execute(
                "INSERT INTO notifications (kind, title, body) "
                "VALUES ('downloaded', 'Waiting', 'Body')"
            )
        alembic_command.upgrade(config, "head")
        assert current_revision(engine) == "0018_user_avatar"
        with psycopg.connect(fresh_db_url) as conn:
            states = conn.execute(
                "SELECT title, state, deliveries FROM notifications ORDER BY id"
            ).fetchall()
        assert states == [
            ("Sent", "delivered", {}),
            ("Waiting", "pending", {}),
        ]
        alembic_command.downgrade(config, "0007_m2_r2")
        assert current_revision(engine) == "0007_m2_r2"
        with psycopg.connect(fresh_db_url) as conn:
            columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'notifications'"
                ).fetchall()
            }
        assert "state" not in columns
        assert "deliveries" not in columns
    finally:
        engine.dispose()


def test_public_view_masks_apprise_urls() -> None:
    settings = AppSettings(
        apprise_urls=[
            "ntfy://user:secret@ntfy.example/topic",
            "discord://webhook-id/token",
        ]
    )
    view = public_view(settings)
    assert view["apprise_urls"] == ["ntfy://***", "discord://***"]
    assert "secret" not in str(view)
    assert "token" not in str(view)
    assert view["musicbrainz_rps"] == settings.musicbrainz_rps
    assert settings_store.SECRET_KEYS == {"apprise_urls"}


def test_public_view_masking_never_raises() -> None:
    settings = AppSettings()
    settings.apprise_urls = ["http://[broken", "no-scheme"]
    view = public_view(settings)
    assert view["apprise_urls"] == ["***", "***"]


def test_warnings_are_stored_in_extra_not_payload(database_url: str) -> None:
    run_migrations(database_url)
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        payload = {"tidal_id": "5001"}
        with factory() as db:
            job = Job(kind="download", payload=payload, status="running", progress=0)
            db.add(job)
            db.commit()
            job_id = int(job.id)

        with factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            library._record_warning(job, "Cover artwork unavailable: https://x.test/a?token=secret")
            db.commit()

        with factory() as db:
            stored = db.get(Job, job_id)
            assert stored is not None
            assert stored.payload == payload
            assert "warnings" not in stored.payload
            warnings = stored.extra["warnings"]
            assert len(warnings) == 1
            assert warnings[0].startswith("Cover artwork unavailable: ")
    finally:
        engine.dispose()


def test_m2_migration_upgrade_downgrade_round_trip(fresh_db_url: str) -> None:
    config = alembic_config(fresh_db_url)
    engine = create_engine_from_url(fresh_db_url)
    try:
        alembic_command.upgrade(config, "0004_job_claims")
        with psycopg.connect(fresh_db_url, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO artists (name, policy) VALUES ('Existing', 'legacy-value')"
            )
        run_migrations(fresh_db_url)
        assert current_revision(engine) == "0018_user_avatar"

        with psycopg.connect(fresh_db_url) as conn:
            policy = conn.execute(
                "SELECT policy FROM artists WHERE name = 'Existing'"
            ).fetchone()
            assert policy == ("all",)
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            }
            user_columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'users'"
                ).fetchall()
            }
            job_columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'jobs'"
                ).fetchall()
            }
        for table in (
            "releases",
            "notifications",
            "rate_buckets",
            "provider_state",
            "usage_daily",
            "app_settings",
            "scheduler_runs",
            "job_runs",
            "usage_ledger",
        ):
            assert table in tables
        assert {"needs_approval", "quota_artists_week", "quota_gb_week"} <= user_columns
        assert "extra" in job_columns

        with psycopg.connect(fresh_db_url, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO jobs (kind, status) VALUES ('download', 'pending_approval')"
            )

        alembic_command.downgrade(config, "0004_job_claims")
        assert current_revision(engine) == "0004_job_claims"
        with psycopg.connect(fresh_db_url) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            }
            user_columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'users'"
                ).fetchall()
            }
            job_columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'jobs'"
                ).fetchall()
            }
        for table in (
            "releases",
            "notifications",
            "rate_buckets",
            "provider_state",
            "usage_daily",
            "app_settings",
            "scheduler_runs",
            "job_runs",
            "usage_ledger",
        ):
            assert table not in tables
        assert "needs_approval" not in user_columns
        assert "extra" not in job_columns

        alembic_command.upgrade(config, "head")
        assert current_revision(engine) == "0018_user_avatar"
        with psycopg.connect(fresh_db_url) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            }
            assert "releases" in tables
            assert "app_settings" in tables
            assert "job_runs" in tables
            assert "usage_ledger" in tables
    finally:
        engine.dispose()


def test_0006_migration_upgrade_downgrade_round_trip(fresh_db_url: str) -> None:
    config = alembic_config(fresh_db_url)
    engine = create_engine_from_url(fresh_db_url)
    try:
        alembic_command.upgrade(config, "0005_m2")
        alembic_command.upgrade(config, "head")
        assert current_revision(engine) == "0018_user_avatar"

        with psycopg.connect(fresh_db_url, autocommit=True) as conn:
            rejected_job_id = conn.execute(
                "INSERT INTO jobs (kind, status) VALUES ('download', 'rejected') "
                "RETURNING id"
            ).fetchone()
            assert rejected_job_id is not None
            conn.execute(
                "INSERT INTO job_runs (job_id, attempt, claim_token, status) "
                "VALUES (%s, 1, 'claim-token', 'failed')",
                (rejected_job_id[0],),
            )
            conn.execute(
                "INSERT INTO notifications (kind, title, body, dedupe_key) "
                "VALUES ('new_release', 'Title', 'Body', 'release:1')"
            )
            with pytest.raises(pg_errors.UniqueViolation):
                conn.execute(
                    "INSERT INTO notifications (kind, title, body, dedupe_key) "
                    "VALUES ('new_release', 'Title', 'Body', 'release:1')"
                )

        with psycopg.connect(fresh_db_url) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            }
            notification_columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'notifications'"
                ).fetchall()
            }
            usage_ledger_columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'usage_ledger'"
                ).fetchall()
            }
            scheduler_columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'scheduler_runs'"
                ).fetchall()
            }
        assert {"job_runs", "usage_ledger"} <= tables
        assert {
            "dedupe_key",
            "delivered_at",
            "attempts",
            "next_attempt_at",
            "last_error",
            "state",
            "deliveries",
        } <= notification_columns
        assert "dedupe_key" in usage_ledger_columns
        assert {"occurrence", "revision"} <= scheduler_columns

        alembic_command.downgrade(config, "0005_m2")
        assert current_revision(engine) == "0005_m2"
        with psycopg.connect(fresh_db_url) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            }
            notification_columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'notifications'"
                ).fetchall()
            }
            scheduler_columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'scheduler_runs'"
                ).fetchall()
            }
            remaining_downloads = conn.execute(
                "SELECT status FROM jobs WHERE kind = 'download'"
            ).fetchall()
        assert "job_runs" not in tables
        assert "usage_ledger" not in tables
        assert "dedupe_key" not in notification_columns
        assert "delivered_at" not in notification_columns
        assert "attempts" not in notification_columns
        assert "next_attempt_at" not in notification_columns
        assert "last_error" not in notification_columns
        assert "state" not in notification_columns
        assert "deliveries" not in notification_columns
        assert "occurrence" not in scheduler_columns
        assert "revision" not in scheduler_columns
        assert remaining_downloads == []

        with psycopg.connect(fresh_db_url, autocommit=True) as conn, pytest.raises(
            pg_errors.CheckViolation
        ):
            conn.execute("INSERT INTO jobs (kind, status) VALUES ('download', 'rejected')")

        alembic_command.upgrade(config, "head")
        assert current_revision(engine) == "0018_user_avatar"
        with psycopg.connect(fresh_db_url, autocommit=True) as conn:
            conn.execute("INSERT INTO jobs (kind, status) VALUES ('download', 'rejected')")
    finally:
        engine.dispose()


def test_0010_m3_fixes_upgrade_downgrade_round_trip(fresh_db_url: str) -> None:
    config = alembic_config(fresh_db_url)
    engine = create_engine_from_url(fresh_db_url)
    try:
        alembic_command.upgrade(config, "0009_m3")
        alembic_command.upgrade(config, "head")
        assert current_revision(engine) == "0018_user_avatar"

        with psycopg.connect(fresh_db_url, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO plex_accounts (server_account_id, name) "
                "VALUES (77, 'Default Mapping')"
            )
        with psycopg.connect(fresh_db_url, autocommit=True) as conn:
            with pytest.raises(pg_errors.CheckViolation):
                conn.execute(
                    "INSERT INTO plex_accounts (server_account_id, name, mapping) "
                    "VALUES (78, 'Bad Mapping', 'sometimes')"
                )

        with psycopg.connect(fresh_db_url) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            }
            observation_columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'listen_observations'"
                ).fetchall()
            }
            account_columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'plex_accounts'"
                ).fetchall()
            }
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' "
                    "AND tablename IN ('listens', 'listen_observations')"
                ).fetchall()
            }
            mapping = conn.execute(
                "SELECT mapping FROM plex_accounts WHERE server_account_id = 77"
            ).fetchone()
        assert "listen_observations" in tables
        assert {
            "id",
            "listen_id",
            "source",
            "event_key",
            "observed_at",
            "created_at",
        } <= observation_columns
        assert "mapping" in account_columns
        assert mapping == ("auto",)
        assert "ix_listens_listened_at_id" in indexes
        assert "ix_listens_unattributed_server_account_listened_at" in indexes
        assert "ix_listen_observations_listen_id" in indexes
        assert "ix_listens_unattributed_server_account_id" not in indexes

        alembic_command.downgrade(config, "0009_m3")
        assert current_revision(engine) == "0009_m3"
        with psycopg.connect(fresh_db_url) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            }
            account_columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'plex_accounts'"
                ).fetchall()
            }
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' "
                    "AND tablename = 'listens'"
                ).fetchall()
            }
        assert "listen_observations" not in tables
        assert "mapping" not in account_columns
        assert "ix_listens_listened_at_id" not in indexes
        assert "ix_listens_unattributed_server_account_id" in indexes
        assert "ix_listens_unattributed_server_account_listened_at" not in indexes

        alembic_command.upgrade(config, "head")
        assert current_revision(engine) == "0018_user_avatar"
    finally:
        engine.dispose()


def test_0017_plex_login_migration_round_trip(fresh_db_url: str) -> None:
    config = alembic_config(fresh_db_url)
    engine = create_engine_from_url(fresh_db_url)
    try:
        alembic_command.upgrade(config, "0016_m5_verify")
        assert current_revision(engine) == "0016_m5_verify"
        with psycopg.connect(fresh_db_url, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO users (name, role, auth_source) "
                "VALUES ('Existing', 'member', 'plex')"
            )

        alembic_command.upgrade(config, "head")
        assert current_revision(engine) == "0018_user_avatar"

        with psycopg.connect(fresh_db_url, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO users (name, role, auth_source) "
                "VALUES ('New', 'member', 'plex')"
            )
        with psycopg.connect(fresh_db_url) as conn:
            columns = {
                row[0]: row
                for row in conn.execute(
                    "SELECT column_name, is_nullable, column_default "
                    "FROM information_schema.columns "
                    "WHERE table_name = 'users'"
                ).fetchall()
            }
            grants = conn.execute(
                "SELECT name, plex_login_granted FROM users ORDER BY id"
            ).fetchall()
        assert "plex_login_granted" in columns
        assert columns["plex_login_granted"][1] == "NO"
        assert str(columns["plex_login_granted"][2]) == "false"
        assert grants == [("Existing", False), ("New", False)]

        alembic_command.downgrade(config, "0016_m5_verify")
        assert current_revision(engine) == "0016_m5_verify"
        with psycopg.connect(fresh_db_url) as conn:
            columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'users'"
                ).fetchall()
            }
        assert "plex_login_granted" not in columns
    finally:
        engine.dispose()
