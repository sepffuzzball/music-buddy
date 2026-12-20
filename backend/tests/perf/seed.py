"""Seed a 100,000-track benchmark database for PERF-01.

The benchmark uses its own disposable database named ``musicbuddy_test_bench``
and never touches a developer database or the shared pytest test database.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import psycopg

from musicbuddy.core.security import generate_token, hash_password, hash_token
from musicbuddy.db.session import run_migrations

BENCH_DATABASE = "musicbuddy_test_bench"
LONG_HISTORY_BENCH_DATABASE = "musicbuddy_test_bench_long"
DEFAULT_LISTEN_SPAN_SECONDS = 63_072_000
# About 21 years back from late 2026: listens reach 2005.
LONG_HISTORY_LISTEN_SPAN_SECONDS = 693_100_800
# Index of the listens INSERT statement within _SEED_SQL; it takes the span.
_LISTENS_SQL_INDEX = 5
DEFAULT_ADMIN_DATABASE_URL = "postgresql://localhost/postgres"

ADMIN_USERNAME = "boss"
ADMIN_PASSWORD = "secret-pass"


@dataclass(frozen=True)
class SeedResult:
    database_url: str
    admin_token: str
    member_token: str
    admin_id: int
    member_id: int
    elapsed_seconds: float


def _url_with_db(url: str, dbname: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "/" + dbname, parts.query, parts.fragment))


def _db_name(url: str) -> str:
    return urlsplit(url).path.lstrip("/")


def _validate_test_db_name(dbname: str, source: str) -> str:
    if not (dbname == "musicbuddy_test" or dbname.startswith("musicbuddy_test_")):
        raise RuntimeError(f"{source} must point to a musicbuddy_test_* database")
    return dbname


def admin_database_url() -> str:
    configured = os.environ.get("TEST_ADMIN_DATABASE_URL")
    if configured:
        return configured
    provided = os.environ.get("TEST_DATABASE_URL")
    if provided:
        _validate_test_db_name(_db_name(provided), "TEST_DATABASE_URL")
        return _url_with_db(provided, "postgres")
    return DEFAULT_ADMIN_DATABASE_URL


def create_bench_database(
    admin_url: str | None = None, dbname: str = BENCH_DATABASE
) -> str:
    url = admin_url or admin_database_url()
    _validate_test_db_name(dbname, "Benchmark database")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (dbname,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{dbname}"')
        conn.execute(f'CREATE DATABASE "{dbname}"')
    return _url_with_db(url, dbname)


def drop_bench_database(
    admin_url: str | None = None, dbname: str = BENCH_DATABASE
) -> None:
    url = admin_url or admin_database_url()
    _validate_test_db_name(dbname, "Benchmark database")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (dbname,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{dbname}"')


_SEED_SQL = (
    # Users and the bootstrap state. User 1 is the bootstrap admin; users 2 and 3
    # are Plex members whose account IDs match the test settings allowlist.
    """
    INSERT INTO users (
        id, name, role, theme, auth_source, username, password_hash,
        plex_account_id, disabled, needs_approval
    )
    VALUES
        (1, 'Admin', 'admin', 'system', 'bootstrap', %s, %s, NULL, false, false),
        (2, 'Alice', 'member', 'system', 'plex', NULL, NULL, 222, false, false),
        (3, 'Bob', 'member', 'system', 'plex', NULL, NULL, 333, false, false)
    """,
    """
    INSERT INTO app_state (id, bootstrap_initialized, bootstrap_user_id, bootstrap_disabled)
    VALUES (1, true, 1, false)
    """,
    """
    INSERT INTO artists (id, name, tidal_id, mbid, monitored, policy, owner_id, extra)
    SELECT
        g,
        'Artist ' || lpad(g::text, 4, '0'),
        (1000000 + g)::text,
        'mbid-artist-' || g,
        (g % 4 = 0),
        'all',
        1 + ((g - 1) % 3),
        '{}'::jsonb
    FROM generate_series(1, 2000) AS g
    """,
    """
    INSERT INTO albums (
        id, artist_id, title, tidal_id, mbid, release_date, kind, status, cover, extra
    )
    SELECT
        id,
        artist_id,
        'Album ' || lpad(id::text, 5, '0'),
        (2000000 + id)::text,
        'mbid-album-' || id,
        CASE
            WHEN id <= 9000 THEN DATE '2021-01-01' + ((id * 3) % 1800)
            ELSE current_date + ((id - 9000) % 120)
        END,
        CASE
            WHEN id % 13 = 0 THEN 'ep'
            WHEN id % 17 = 0 THEN 'single'
            ELSE 'album'
        END,
        CASE
            WHEN id <= 9000 THEN 'owned'
            ELSE (ARRAY['wanted', 'queued', 'failed', 'downloading'])[1 + ((id - 9001) % 4)]
        END,
        CASE
            WHEN id % 10 = 0 THEN NULL
            ELSE 'https://example.invalid/cover/' || id || '.jpg'
        END,
        jsonb_build_object(
            'quality',
            CASE
                WHEN id % 3 = 0 THEN 'flac'
                WHEN id % 3 = 1 THEN 'aac'
                ELSE 'mp3'
            END
        )
    FROM (
        SELECT
            g AS id,
            CASE
                WHEN g <= 9000 THEN 1 + ((g - 1) % 2000)
                ELSE 4 * (1 + ((g - 9001) % 500))
            END AS artist_id
        FROM generate_series(1, 10000) AS g
    ) AS albums
    """,
    """
    INSERT INTO tracks (id, album_id, title, path, isrc, mbid, confidence, extra)
    SELECT
        g,
        1 + ((g - 1) % 10000),
        'Track ' || lpad(g::text, 6, '0'),
        '/music/' || lpad(((1 + ((g - 1) % 10000)) / 1000)::text, 2, '0')
            || '/track-' || g || '.flac',
        'US' || lpad(g::text, 10, '0'),
        'mbid-track-' || g,
        CASE
            WHEN g <= 500 THEN 0.5
            WHEN g <= 1000 THEN 0.8
            ELSE 1.0
        END,
        jsonb_build_object(
            'quality',
            CASE
                WHEN g % 3 = 0 THEN 'flac'
                WHEN g % 3 = 1 THEN 'aac'
                ELSE 'mp3'
            END,
            'disc_number', 1,
            'track_number', ((g - 1) % 10) + 1,
            'plex_rating_key', 'rk-' || g,
            'plex_rating_key_aliases', jsonb_build_array('rk-alias-' || g)
        )
    FROM generate_series(1, 100000) AS g
    """,
    """
    INSERT INTO listens (
        id, user_id, server_account_id, listened_at, started_at, duration_ms,
        played_ms, source, client, artist_name, track_name, release_name,
        recording_mbid, artist_mbids, release_mbid, isrc, tidal_id,
        plex_rating_key, track_id, artist_id, match_status, sources, extra
    )
    SELECT
        b.id,
        CASE WHEN b.id % 20 = 0 THEN NULL ELSE 1 + (b.id % 3) END,
        CASE WHEN b.id % 20 = 0 THEN 900 ELSE NULL END,
        now() - (((b.id::bigint * 7919) % __LISTEN_SPAN_SECONDS__) * interval '1 second'),
        NULL,
        180000 + (b.id % 60000),
        180000 + (b.id % 60000),
        CASE WHEN b.id % 7 = 0 THEN 'plex_history' ELSE 'plex_webhook' END,
        CASE WHEN b.id % 2 = 0 THEN 'plexamp' ELSE 'plex' END,
        'Artist ' || lpad(b.artist_id::text, 4, '0'),
        'Track ' || lpad(b.track_id::text, 6, '0'),
        'Album ' || lpad(b.album_id::text, 5, '0'),
        'mbid-track-' || b.track_id,
        jsonb_build_array('mbid-artist-' || b.artist_id),
        'mbid-album-' || b.album_id,
        'US' || lpad(b.track_id::text, 10, '0'),
        (2000000 + b.album_id)::text,
        b.track_id::text,
        b.track_id,
        b.artist_id,
        CASE WHEN b.id % 20 = 0 THEN 'unmatched' ELSE 'matched' END,
        '["plex"]'::jsonb,
        '{}'::jsonb
    FROM (
        SELECT
            g AS id,
            track_id,
            1 + ((track_id - 1) % 10000) AS album_id,
            1 + ((1 + ((track_id - 1) % 10000) - 1) % 2000) AS artist_id
        FROM (
            SELECT g, 1 + ((g * 53) % 100000) AS track_id
            FROM generate_series(1, 1000000) AS g
        ) AS tracks
    ) AS b
    """,
    # Move every play of artists 1-15 into the current calendar month so the
    # new-artists query has a small but non-empty result.
    """
    UPDATE listens
    SET listened_at = date_trunc('month', now()) + (
        (id % GREATEST(
            1,
            floor(extract(epoch FROM (now() - date_trunc('month', now())))))::bigint
        ) * interval '1 second'
    )
    WHERE artist_id <= 15
    """,
    """
    INSERT INTO listen_observations (listen_id, source, event_key, observed_at, created_at)
    SELECT
        id,
        source,
        'bench-listen:' || id,
        listened_at,
        listened_at
    FROM listens
    """,
    """
    WITH scopes AS (
        SELECT 1 AS user_id
        UNION ALL SELECT 2
        UNION ALL SELECT 3
        UNION ALL SELECT NULL
    )
    INSERT INTO recommendations (
        user_id, artist_key, name, artist_mbid, tidal_id, aliases, image,
        genres, top_tracks, tidal_url, score, raw_score, sources, reasons,
        explanation, computed_at
    )
    SELECT
        s.user_id,
        'mbid:rec-' || coalesce(s.user_id::text, 'household') || '-' || n,
        'Recommended ' || coalesce(s.user_id::text, 'household') || ' ' || n,
        'mbid-rec-' || coalesce(s.user_id::text, 'household') || '-' || n,
        NULL,
        '[]'::jsonb,
        NULL,
        '["indie rock"]'::jsonb,
        jsonb_build_array(
            jsonb_build_object(
                'title', 'Pick ' || n || ' track',
                'url', 'https://example.invalid/track/' || n
            )
        ),
        'https://example.invalid/artist/' || n,
        95 - (n % 30),
        (95 - (n % 30)) / 100.0,
        '["listenbrainz"]'::jsonb,
        '[]'::jsonb,
        'Because you listen to similar artists',
        now() - interval '10 minutes'
    FROM scopes AS s
    CROSS JOIN generate_series(1, 300) AS n
    """,
    """
    INSERT INTO review_items (
        id, kind, status, album_id, track_id, field, current, proposed,
        source, candidates, recommended_track_id, dedupe_key, created_at
    )
    SELECT
        g,
        CASE WHEN g % 2 = 0 THEN 'drift' ELSE 'duplicate' END,
        'open',
        1 + ((g * 13) % 10000),
        1 + ((g * 17) % 100000),
        CASE WHEN g % 2 = 0 THEN 'title' ELSE NULL END,
        jsonb_build_object('value', 'old-' || g),
        jsonb_build_object('value', 'new-' || g),
        CASE WHEN g % 2 = 0 THEN 'musicbrainz' ELSE NULL END,
        '[]'::jsonb,
        CASE WHEN g % 2 = 1 THEN 1 + ((g * 19) % 100000) ELSE NULL END,
        'bench-review-' || g,
        now() - (g * interval '1 hour')
    FROM generate_series(1, 200) AS g
    """,
    """
    WITH jobs_src AS (
        SELECT
            g AS id,
            CASE
                WHEN g % 10 < 7 THEN 'download'
                WHEN g % 10 = 7 THEN 'import'
                WHEN g % 10 = 8 THEN 'discovery_refresh'
                ELSE 'metadata'
            END AS kind,
            CASE WHEN g % 16 = 0 THEN NULL ELSE 1 + (g % 3) END AS user_id,
            (ARRAY[
                'done', 'failed', 'queued', 'running', 'pending_approval',
                'paused', 'cancelled', 'rejected'
            ])[1 + (g % 8)] AS status,
            1 + ((g * 31) % 10000) AS album_id,
            now() - (g * interval '5 minutes') AS created_at
        FROM generate_series(1, 5000) AS g
    )
    INSERT INTO jobs (
        id, kind, user_id, status, priority, payload, extra, progress, error,
        attempts, started_at, finished_at, claim_token, heartbeat_at, next_run,
        created_at
    )
    SELECT
        id,
        kind,
        user_id,
        status,
        5,
        CASE kind
            WHEN 'download' THEN jsonb_build_object(
                'tidal_id', (2000000 + album_id)::text
            )
            WHEN 'discovery_refresh' THEN jsonb_build_object(
                'scope', CASE WHEN user_id IS NULL THEN 'household' ELSE 'user' END,
                'user_id', user_id
            )
            ELSE '{}'::jsonb
        END,
        jsonb_build_object('warnings', '[]'::jsonb),
        CASE
            WHEN status = 'done' THEN 100
            WHEN status = 'running' THEN 55
            WHEN status = 'failed' THEN 50
            ELSE 0
        END,
        CASE
            WHEN status = 'failed' THEN 'Download failed: provider error'
            ELSE NULL
        END,
        CASE
            WHEN status IN ('done', 'failed', 'running') THEN 1
            ELSE 0
        END,
        CASE
            WHEN status IN ('done', 'failed', 'running') THEN created_at + interval '1 minute'
            ELSE NULL
        END,
        CASE
            WHEN status IN ('done', 'failed') THEN created_at + interval '5 minutes'
            ELSE NULL
        END,
        CASE WHEN status = 'running' THEN 'bench-claim-' || id ELSE NULL END,
        CASE WHEN status = 'running' THEN now() ELSE NULL END,
        CASE WHEN status = 'queued' THEN now() ELSE created_at END,
        created_at
    FROM jobs_src
    """,
    """
    INSERT INTO job_runs (
        id, job_id, attempt, claim_token, status, error, started_at, finished_at
    )
    SELECT
        id,
        id,
        1,
        'bench-run-' || id,
        CASE
            WHEN status = 'done' THEN 'done'
            WHEN status = 'failed' THEN 'failed'
            ELSE 'running'
        END,
        error,
        coalesce(started_at, created_at),
        finished_at
    FROM jobs
    """,
    """
    INSERT INTO releases (
        id, artist_id, title, kind, release_date, source, mbid, tidal_id,
        status, extra
    )
    SELECT
        g,
        4 * (1 + ((g - 1) % 500)),
        'Release ' || lpad(g::text, 4, '0'),
        CASE
            WHEN g % 11 = 0 THEN 'ep'
            WHEN g % 13 = 0 THEN 'single'
            ELSE 'album'
        END,
        CASE
            WHEN g <= 300 THEN date_trunc('month', current_date)::date + (g % 27)
            ELSE current_date + (((g * 7) % 361) - 90)
        END,
        CASE WHEN g % 2 = 0 THEN 'tidal' ELSE 'musicbrainz' END,
        'mbid-release-' || g,
        'rel-' || g,
        'announced',
        '{}'::jsonb
    FROM generate_series(1, 3000) AS g
    """,
    """
    INSERT INTO now_playing (
        id, user_id, server_account_id, source, player_key, client, artist,
        track, release, rating_key, cover, state, position_ms, duration_ms,
        updated_at
    )
    VALUES
        (
            1, 1, 111, 'plex_webhook', 'bench-player-1', 'plexamp', 'Artist 0004',
            'Track 000001', 'Album 00001', 't1', NULL, 'playing', 1000, 240000,
            now() - interval '10 seconds'
        ),
        (
            2, 2, 222, 'plex_webhook', 'bench-player-2', 'plex', 'Artist 0008',
            'Track 000002', 'Album 00002', 't2', NULL, 'paused', 2000, 200000,
            now() - interval '20 seconds'
        )
    """,
)


_SEQUENCE_TABLES = (
    "users",
    "app_state",
    "artists",
    "albums",
    "tracks",
    "listens",
    "listen_observations",
    "recommendations",
    "review_items",
    "jobs",
    "job_runs",
    "releases",
    "now_playing",
)


def _sync_sequences(conn: psycopg.Connection[object]) -> None:
    for table in _SEQUENCE_TABLES:
        conn.execute(
            f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
            f"COALESCE((SELECT max(id) FROM {table}), 1) + 1, false)"
        )


def seed_bench(
    database_url: str,
    listen_span_seconds: int = DEFAULT_LISTEN_SPAN_SECONDS,
) -> SeedResult:
    """Run migrations, seed the benchmark dataset and return session tokens."""
    run_migrations(database_url)

    admin_token = generate_token(32)
    member_token = generate_token(32)
    password_hash = hash_password(ADMIN_PASSWORD)

    started = time.perf_counter()
    with psycopg.connect(database_url) as conn:
        conn.execute("SET synchronous_commit = off")
        conn.execute(_SEED_SQL[0], (ADMIN_USERNAME, password_hash))
        for index, statement in enumerate(_SEED_SQL[1:], start=1):
            if index == _LISTENS_SQL_INDEX:
                conn.execute(
                    statement.replace(
                        "__LISTEN_SPAN_SECONDS__", str(listen_span_seconds)
                    )
                )
            else:
                conn.execute(statement)
        conn.execute(
            "INSERT INTO sessions (user_id, token_hash, created_at, last_seen_at, expires_at) "
            "VALUES (1, %s, now(), now(), now() + interval '30 days'), "
            "(2, %s, now(), now(), now() + interval '30 days')",
            (hash_token(admin_token), hash_token(member_token)),
        )
        _sync_sequences(conn)
        conn.commit()
        conn.autocommit = True
        conn.execute("VACUUM (ANALYZE)")
    elapsed = time.perf_counter() - started
    return SeedResult(
        database_url=database_url,
        admin_token=admin_token,
        member_token=member_token,
        admin_id=1,
        member_id=2,
        elapsed_seconds=elapsed,
    )


def main() -> None:
    create_bench_database()
    url = _url_with_db(admin_database_url(), BENCH_DATABASE)
    result = seed_bench(url)
    print(f"Seeded {BENCH_DATABASE} in {result.elapsed_seconds:.1f}s")


if __name__ == "__main__":
    main()
