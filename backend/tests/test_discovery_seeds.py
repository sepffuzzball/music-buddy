"""DB-backed discovery seed and exclusion tests, plus the 0011 migration round trip."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from alembic import command as alembic_command
from psycopg import errors as pg_errors
from sqlalchemy.orm import Session

from musicbuddy.core.settings_store import DiscoverySettings
from musicbuddy.db.discovery import DiscoveryFeedback
from musicbuddy.db.listening import Listen
from musicbuddy.db.models import User
from musicbuddy.db.music import Album, Artist, Track
from musicbuddy.db.session import (
    alembic_config,
    create_engine_from_url,
    current_revision,
    make_session_factory,
)
from musicbuddy.discovery.scoring import artist_key
from musicbuddy.discovery.seeds import exclusion_sets, weighted_plays
from musicbuddy.listening.rules import normalize_text

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def add_user(db: Session, name: str = "Listener") -> User:
    user = User(
        name=name,
        role="member",
        theme="system",
        auth_source="bootstrap",
        username=name.lower().replace(" ", "-"),
    )
    db.add(user)
    db.flush()
    return user


def add_listen(
    db: Session,
    *,
    user: User | None,
    artist_name: str,
    listened_at: datetime,
    artist_mbids: list[str] | None = None,
    artist_id: int | None = None,
) -> Listen:
    listen = Listen(
        user_id=user.id if user is not None else None,
        listened_at=listened_at,
        source="plex_webhook",
        client="plexamp",
        artist_name=artist_name,
        track_name="Track",
        artist_mbids=artist_mbids or [],
        artist_id=artist_id,
    )
    db.add(listen)
    db.flush()
    return listen


def test_weighted_plays_decays_ignores_outside_window_and_groups_by_mbid(db: Session) -> None:
    user = add_user(db)
    other = add_user(db, name="Other")
    cfg = DiscoverySettings()

    add_listen(
        db,
        user=user,
        artist_name="Recent",
        listened_at=NOW,
        artist_mbids=["mbid-recent"],
    )
    add_listen(
        db,
        user=user,
        artist_name="Old",
        listened_at=NOW - timedelta(days=60),
        artist_mbids=["mbid-old"],
    )
    add_listen(
        db,
        user=user,
        artist_name="Ancient",
        listened_at=NOW - timedelta(days=100),
        artist_mbids=["mbid-ancient"],
    )
    add_listen(
        db,
        user=user,
        artist_name="Name One",
        listened_at=NOW,
        artist_mbids=["mbid-grouped"],
    )
    add_listen(
        db,
        user=user,
        artist_name="Name Two",
        listened_at=NOW - timedelta(days=30),
        artist_mbids=["mbid-grouped"],
    )
    add_listen(
        db,
        user=user,
        artist_name="The Band!",
        listened_at=NOW,
    )
    add_listen(
        db,
        user=user,
        artist_name="the band",
        listened_at=NOW - timedelta(days=10),
    )
    artist = Artist(name="Library Artist", mbid="mbid-from-artist", tidal_id="tidal-lib")
    db.add(artist)
    db.flush()
    add_listen(
        db,
        user=user,
        artist_name="Ignored Name",
        listened_at=NOW,
        artist_mbids=["mbid-from-listen"],
        artist_id=artist.id,
    )
    add_listen(
        db,
        user=other,
        artist_name="Other User",
        listened_at=NOW,
        artist_mbids=["mbid-other"],
    )
    db.commit()

    rows = weighted_plays(db, user.id, NOW, cfg)
    by_key = {row[0]: row for row in rows}

    assert "name:ancient" not in by_key
    assert by_key["mbid:mbid-recent"][4] == pytest.approx(1.0)
    assert by_key["mbid:mbid-recent"][5] == 1
    assert by_key["mbid:mbid-old"][4] == pytest.approx(0.25)
    assert by_key["mbid:mbid-old"][5] == 1

    grouped = by_key["mbid:mbid-grouped"]
    assert grouped[2] == "mbid-grouped"
    assert grouped[4] == pytest.approx(1.0 + 0.5)
    assert grouped[5] == 2

    named = by_key["name:the band"]
    assert named[4] == pytest.approx(1.0 + 0.5 ** (10 / 30))
    assert named[5] == 2

    from_artist = by_key["mbid:mbid-from-artist"]
    assert from_artist[1] == "Library Artist"
    assert from_artist[3] == "tidal-lib"

    assert "mbid:mbid-other" not in by_key

    all_rows = weighted_plays(db, None, NOW, cfg)
    all_by_key = {row[0]: row for row in all_rows}
    assert "mbid:mbid-other" in all_by_key


def test_exclusion_sets_include_library_monitored_and_user_feedback(db: Session) -> None:
    user = add_user(db, "Owner")
    other = add_user(db, "Other")

    library_artist = Artist(
        name="Library Artist",
        mbid="mbid-library",
        tidal_id="tidal-library",
        extra={
            "secondary_mbids": ["mbid-secondary"],
            "secondary_tidal_ids": ["tidal-secondary"],
        },
    )
    monitored_artist = Artist(name="Monitored Artist", mbid="mbid-monitored", monitored=True)
    idle_artist = Artist(name="Idle Artist", mbid="mbid-idle")
    db.add_all([library_artist, monitored_artist, idle_artist])
    db.flush()
    album = Album(artist_id=library_artist.id, title="Album")
    db.add(album)
    db.flush()
    track = Track(
        album_id=album.id,
        title="Track",
        path="Library Artist/Album/01 - Track.flac",
        confidence=0.95,
    )
    db.add(track)
    db.flush()

    dismissed = DiscoveryFeedback(
        user_id=user.id,
        artist_key=artist_key("mbid-dismissed", None, "Dismissed Artist"),
        artist_mbid="mbid-dismissed",
        name="Dismissed Artist",
        kind="dismissed",
    )
    snoozed_future = DiscoveryFeedback(
        user_id=user.id,
        artist_key=artist_key(None, None, "Snoozed Future"),
        name="Snoozed Future",
        kind="snoozed",
        until=NOW + timedelta(days=1),
    )
    snoozed_expired = DiscoveryFeedback(
        user_id=user.id,
        artist_key=artist_key(None, None, "Snoozed Expired"),
        name="Snoozed Expired",
        kind="snoozed",
        until=NOW - timedelta(days=1),
    )
    snoozed_open = DiscoveryFeedback(
        user_id=user.id,
        artist_key=artist_key(None, None, "Snoozed Open"),
        name="Snoozed Open",
        kind="snoozed",
        until=None,
    )
    other_dismissed = DiscoveryFeedback(
        user_id=other.id,
        artist_key=artist_key(None, None, "Other Dismissed"),
        name="Other Dismissed",
        kind="dismissed",
    )
    tidal_dismissed = DiscoveryFeedback(
        user_id=user.id,
        artist_key="tidal:tidal-dismissed",
        artist_mbid="mbid-dismissed-tidal",
        name="Tidal Dismissed",
        kind="dismissed",
    )
    db.add_all(
        [
            dismissed,
            snoozed_future,
            snoozed_expired,
            snoozed_open,
            other_dismissed,
            tidal_dismissed,
        ]
    )
    db.commit()

    keys, names = exclusion_sets(db, user.id, NOW)

    assert "mbid:mbid-library" in keys
    assert "tidal:tidal-library" in keys
    assert "mbid:mbid-secondary" in keys
    assert "tidal:tidal-secondary" in keys
    assert "name:library artist" in keys
    assert normalize_text("Library Artist") in names
    assert "mbid:mbid-monitored" in keys
    assert "mbid:mbid-idle" not in keys
    assert normalize_text("Idle Artist") not in names

    assert "mbid:mbid-dismissed" in keys
    assert "name:dismissed artist" in keys
    assert normalize_text("Dismissed Artist") in names
    assert "tidal:tidal-dismissed" in keys
    assert "mbid:mbid-dismissed-tidal" in keys
    assert normalize_text("Tidal Dismissed") in names
    assert "name:snoozed future" in keys
    assert "name:snoozed open" in keys
    assert "name:snoozed expired" not in keys
    assert "name:other dismissed" not in keys

    household_keys, household_names = exclusion_sets(db, None, NOW)
    assert "mbid:mbid-library" in household_keys
    assert "mbid:mbid-monitored" in household_keys
    assert "mbid:mbid-dismissed" not in household_keys
    assert normalize_text("Dismissed Artist") not in household_names
    assert "name:snoozed future" not in household_keys


def test_0011_m4_discovery_migration_round_trip(fresh_db_url: str) -> None:
    config = alembic_config(fresh_db_url)
    engine = create_engine_from_url(fresh_db_url)
    try:
        alembic_command.upgrade(config, "0010_m3_fixes")
        alembic_command.upgrade(config, "head")
        assert current_revision(engine) == "0018_user_avatar"

        expected_tables = {
            "recommendations",
            "discovery_feedback",
            "discovery_prefs",
            "discovery_auto_adds",
            "similar_cache",
        }
        with psycopg.connect(fresh_db_url) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            }
        assert expected_tables <= tables

        with psycopg.connect(fresh_db_url, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO users (name, role, auth_source) VALUES ('A', 'member', 'bootstrap')"
            )
            conn.execute(
                "INSERT INTO recommendations "
                "(user_id, artist_key, name, score, raw_score, explanation) "
                "VALUES (NULL, 'mbid:x', 'X', 80, 1.5, 'Because')"
            )
            with pytest.raises(pg_errors.UniqueViolation):
                conn.execute(
                    "INSERT INTO recommendations "
                    "(user_id, artist_key, name, score, raw_score, explanation) "
                    "VALUES (NULL, 'mbid:x', 'X', 80, 1.5, 'Because')"
                )
            user_id = conn.execute("SELECT id FROM users WHERE name = 'A'").fetchone()[0]
            conn.execute(
                "INSERT INTO recommendations "
                "(user_id, artist_key, name, score, raw_score, explanation) "
                "VALUES (%s, 'mbid:x', 'X', 80, 1.5, 'Because')",
                (user_id,),
            )
            with pytest.raises(pg_errors.UniqueViolation):
                conn.execute(
                    "INSERT INTO recommendations "
                    "(user_id, artist_key, name, score, raw_score, explanation) "
                    "VALUES (%s, 'mbid:x', 'X', 80, 1.5, 'Because')",
                    (user_id,),
                )
            with pytest.raises(pg_errors.CheckViolation):
                conn.execute(
                    "INSERT INTO recommendations "
                    "(user_id, artist_key, name, score, raw_score, explanation) "
                    "VALUES (%s, 'mbid:y', 'Y', 101, 1.5, 'Because')",
                    (user_id,),
                )
            with pytest.raises(pg_errors.CheckViolation):
                conn.execute(
                    "INSERT INTO discovery_feedback "
                    "(user_id, artist_key, name, kind) "
                    "VALUES (%s, 'mbid:f', 'F', 'invalid')",
                    (user_id,),
                )
            with pytest.raises(pg_errors.CheckViolation):
                conn.execute(
                    "INSERT INTO discovery_prefs (user_id, min_score) VALUES (%s, 101)",
                    (user_id,),
                )

        alembic_command.downgrade(config, "0010_m3_fixes")
        assert current_revision(engine) == "0010_m3_fixes"
        with psycopg.connect(fresh_db_url) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            }
        assert not (expected_tables & tables)

        alembic_command.upgrade(config, "head")
        assert current_revision(engine) == "0018_user_avatar"
        with psycopg.connect(fresh_db_url) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            }
        assert expected_tables <= tables
        with psycopg.connect(fresh_db_url) as conn:
            rows = conn.execute("SELECT count(*) FROM similar_cache").fetchone()
        assert rows == (0,)
    finally:
        engine.dispose()


def test_0012_m4_aliases_migration_round_trip(fresh_db_url: str) -> None:
    config = alembic_config(fresh_db_url)
    engine = create_engine_from_url(fresh_db_url)
    try:
        alembic_command.upgrade(config, "0011_m4")
        assert current_revision(engine) == "0011_m4"
        alembic_command.upgrade(config, "head")
        assert current_revision(engine) == "0018_user_avatar"
        with psycopg.connect(fresh_db_url) as conn:
            columns = {
                row[0]: row
                for row in conn.execute(
                    "SELECT column_name, is_nullable, column_default "
                    "FROM information_schema.columns "
                    "WHERE table_name = 'recommendations'"
                ).fetchall()
            }
            assert "aliases" in columns
            assert columns["aliases"][1] == "NO"
            assert "[]" in str(columns["aliases"][2])
            conn.execute(
                "INSERT INTO recommendations "
                "(user_id, artist_key, name, score, raw_score, explanation) "
                "VALUES (NULL, 'mbid:x', 'X', 80, 1.5, 'Because')"
            )
            row = conn.execute(
                "SELECT aliases FROM recommendations WHERE artist_key = 'mbid:x'"
            ).fetchone()
            assert row == ([],)
            conn.rollback()

        alembic_command.downgrade(config, "0011_m4")
        assert current_revision(engine) == "0011_m4"
        with psycopg.connect(fresh_db_url) as conn:
            columns = {
                row[0]
                for row in conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'recommendations'"
                ).fetchall()
            }
        assert "aliases" not in columns

        alembic_command.upgrade(config, "head")
        assert current_revision(engine) == "0018_user_avatar"
    finally:
        engine.dispose()
