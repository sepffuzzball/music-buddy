"""Tests for listening stats, recent history and now-playing queries (SCR-06, SCR-07)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import (
    bootstrap_login,
    complete_plex_callback,
    get_csrf,
    start_plex,
)
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import extract, func, select
from sqlalchemy.orm import Session

from musicbuddy.api import stats as api_stats
from musicbuddy.core import settings_store
from musicbuddy.db.listening import Listen, NowPlaying
from musicbuddy.db.models import User
from musicbuddy.db.music import Album, Artist
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.listening import stats as listening_stats
from musicbuddy.main import create_app
from musicbuddy.providers.plex import (
    FakePlexImageProvider,
    PlexImage,
    PlexProviderError,
)
from musicbuddy.providers.plex import PlexAccount as PlexProviderAccount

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


def add_user(db: Session, name: str = "Listener", role: str = "member") -> User:
    user = User(
        name=name,
        role=role,
        theme="system",
        auth_source="bootstrap",
        username=name.lower(),
    )
    db.add(user)
    db.flush()
    return user


def add_listen(
    db: Session,
    *,
    user_id: int | None,
    listened_at: datetime,
    artist: str = "Artist",
    track: str = "Track",
    release: str | None = None,
    duration_ms: int | None = 200_000,
    match_status: str = "matched",
    source: str = "plex_webhook",
    client: str = "plexamp",
) -> Listen:
    row = Listen(
        user_id=user_id,
        server_account_id=None,
        listened_at=listened_at,
        duration_ms=duration_ms,
        played_ms=None,
        source=source,
        client=client,
        artist_name=artist,
        track_name=track,
        release_name=release,
        artist_mbids=[],
        match_status=match_status,
        sources=[source],
        extra={},
    )
    db.add(row)
    db.flush()
    return row


def test_stats_aggregates_with_fixed_timezone_and_ranges(db: Session) -> None:
    alice = add_user(db, "Alice")
    bob = add_user(db, "Bob")

    # Fixed times across requested rolling ranges (now is 2026-12-18 12:00 UTC).
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 17, 15, 30, tzinfo=UTC),
        artist="Alpha",
        track="Song One",
        release="Record One",
        duration_ms=200_000,
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 17, 16, 30, tzinfo=UTC),
        artist="Alpha",
        track="Song One",
        release="Record One",
        duration_ms=100_000,
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 15, 3, 30, tzinfo=UTC),
        artist="Alpha",
        track="Song Two",
        release="Record One",
        duration_ms=50_000,
    )
    add_listen(
        db,
        user_id=bob.id,
        listened_at=datetime(2026, 12, 12, 15, 0, tzinfo=UTC),
        artist="Beta",
        track="Other Song",
        release=None,
        duration_ms=300_000,
    )
    add_listen(
        db,
        user_id=None,
        listened_at=datetime(2026, 12, 15, 3, 30, tzinfo=UTC),
        artist="Gamma",
        track="Guest Song",
        release="Guest Record",
        duration_ms=100_000,
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2025, 11, 1, 10, 0, tzinfo=UTC),
        artist="Old Artist",
        track="Old Song",
        duration_ms=50_000,
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 18, 13, 0, tzinfo=UTC),
        artist="Future Artist",
        track="Future Song",
        duration_ms=50_000,
    )

    week = listening_stats.compute_stats(
        db,
        user_id=int(alice.id),
        household=False,
        range_="week",
        timezone="America/New_York",
        now=NOW,
    )
    assert week["total_plays"] == 3
    assert week["total_ms"] == 350_000
    assert week["top_artists"] == [{"name": "Alpha", "artist_id": None, "plays": 3}]
    assert week["top_albums"] == [
        {"title": "Record One", "artist": "Alpha", "plays": 3, "cover": None}
    ]
    assert week["top_tracks"] == [
        {"title": "Song One", "artist": "Alpha", "plays": 2},
        {"title": "Song Two", "artist": "Alpha", "plays": 1},
    ]
    assert week["by_hour"][10] == 1
    assert week["by_hour"][11] == 1
    assert week["by_hour"][22] == 1
    assert sum(week["by_hour"]) == 3
    assert week["by_weekday"][3] == 2  # Thursday: 10:30 and 11:30 local
    assert week["by_weekday"][0] == 1  # Monday: Dec 14 22:30 local
    assert sum(week["by_weekday"]) == 3

    month = listening_stats.compute_stats(
        db,
        user_id=int(alice.id),
        household=False,
        range_="month",
        timezone="America/New_York",
        now=NOW,
    )
    assert month["total_plays"] == 3

    year = listening_stats.compute_stats(
        db,
        user_id=int(alice.id),
        household=False,
        range_="year",
        timezone="America/New_York",
        now=NOW,
    )
    assert year["total_plays"] == 3

    all_time = listening_stats.compute_stats(
        db,
        user_id=int(alice.id),
        household=False,
        range_="all",
        timezone="America/New_York",
        now=NOW,
    )
    assert all_time["total_plays"] == 4
    assert all_time["total_ms"] == 400_000
    assert "Old Artist" in {row["name"] for row in all_time["top_artists"]}

    household_week = listening_stats.compute_stats(
        db,
        user_id=None,
        household=True,
        range_="week",
        timezone="America/New_York",
        now=NOW,
    )
    assert household_week["total_plays"] == 5
    household_names = {row["name"] for row in household_week["top_artists"]}
    assert {"Alpha", "Gamma", "Beta"}.issubset(household_names)
    assert "Future Artist" not in household_names


def test_stats_range_boundaries_are_rolling_days(db: Session) -> None:
    user = add_user(db)
    for days, artist in (
        (1, "Day One"),
        (8, "Day Eight"),
        (31, "Day ThirtyOne"),
        (366, "Day ThreeSixtySix"),
    ):
        add_listen(
            db,
            user_id=user.id,
            listened_at=NOW - timedelta(days=days),
            artist=artist,
        )

    def plays(range_: str) -> int:
        result = listening_stats.compute_stats(
            db,
            user_id=int(user.id),
            household=False,
            range_=range_,
            timezone="UTC",
            now=NOW,
        )
        return int(result["total_plays"])

    assert plays("week") == 1
    assert plays("month") == 2
    assert plays("year") == 3
    assert plays("all") == 4
    assert listening_stats.range_since("week", NOW) == NOW - timedelta(days=7)
    assert listening_stats.range_since("month", NOW) == NOW - timedelta(days=30)
    assert listening_stats.range_since("year", NOW) == NOW - timedelta(days=365)
    assert listening_stats.range_since("all", NOW) is None


def _legacy_compute_stats(
    db: Session,
    *,
    user_id: int | None,
    household: bool,
    range_: str,
    timezone: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Pre-optimization implementation kept as an oracle for equivalence tests."""
    current = listening_stats._as_utc(now if now is not None else datetime.now(UTC))
    since = listening_stats.range_since(range_, current)
    scope_filters = listening_stats._scope_filters(
        user_id=user_id, household=household
    )
    filters: list[Any] = [Listen.listened_at <= current]
    if since is not None:
        filters.append(Listen.listened_at >= since)
    filters.extend(scope_filters)

    total_plays, total_ms = db.execute(
        select(
            func.count().label("plays"),
            func.coalesce(
                func.sum(func.coalesce(Listen.duration_ms, 0)), 0
            ).label("ms"),
        ).where(*filters)
    ).one()

    artist_rows = db.execute(
        select(
            Listen.artist_name.label("name"),
            Listen.artist_id.label("artist_id"),
            func.count().label("plays"),
        )
        .where(*filters)
        .group_by(Listen.artist_name, Listen.artist_id)
        .order_by(func.count().desc(), Listen.artist_name.asc())
        .limit(listening_stats.TOP_LIMIT)
    ).all()
    missing_names = [
        str(row.name) for row in artist_rows if row.artist_id is None
    ]
    name_lookup = listening_stats._resolve_artist_ids(db, missing_names)
    top_artists = []
    for row in artist_rows:
        artist_id = row.artist_id
        if artist_id is None:
            artist_id = name_lookup.get(str(row.name).lower())
        top_artists.append(
            {
                "name": str(row.name),
                "artist_id": int(artist_id) if artist_id is not None else None,
                "plays": int(row.plays),
            }
        )

    album_rows = db.execute(
        select(
            Listen.release_name.label("title"),
            Listen.artist_name.label("artist"),
            func.count().label("plays"),
        )
        .where(
            *filters,
            Listen.release_name.isnot(None),
            Listen.release_name != "",
        )
        .group_by(Listen.release_name, Listen.artist_name)
        .order_by(
            func.count().desc(),
            Listen.release_name.asc(),
            Listen.artist_name.asc(),
        )
        .limit(listening_stats.TOP_LIMIT)
    ).all()
    cover_lookup = listening_stats._album_covers(
        db,
        [(str(row.title), str(row.artist)) for row in album_rows],
    )
    top_albums = [
        {
            "title": str(row.title),
            "artist": str(row.artist),
            "plays": int(row.plays),
            "cover": cover_lookup.get(
                (str(row.title).lower(), str(row.artist).lower())
            ),
        }
        for row in album_rows
    ]

    track_rows = db.execute(
        select(
            Listen.track_name.label("title"),
            Listen.artist_name.label("artist"),
            func.count().label("plays"),
        )
        .where(*filters)
        .group_by(Listen.track_name, Listen.artist_name)
        .order_by(
            func.count().desc(),
            Listen.track_name.asc(),
            Listen.artist_name.asc(),
        )
        .limit(listening_stats.TOP_LIMIT)
    ).all()
    top_tracks = [
        {
            "title": str(row.title),
            "artist": str(row.artist),
            "plays": int(row.plays),
        }
        for row in track_rows
    ]

    local_time = func.timezone(timezone, Listen.listened_at)
    hour_expr = extract("hour", local_time)
    weekday_expr = extract("isodow", local_time)
    by_hour = [0] * 24
    for hour_raw, plays_raw in db.execute(
        select(hour_expr, func.count())
        .where(*filters)
        .group_by(hour_expr)
    ).all():
        index = int(hour_raw)
        if 0 <= index < 24:
            by_hour[index] += int(plays_raw or 0)
    by_weekday = [0] * 7
    for weekday_raw, plays_raw in db.execute(
        select(weekday_expr, func.count())
        .where(*filters)
        .group_by(weekday_expr)
    ).all():
        index = int(weekday_raw) - 1
        if 0 <= index < 7:
            by_weekday[index] += int(plays_raw or 0)

    month_start, month_end = listening_stats._month_bounds(current, timezone)
    scope_only: list[Any] = [Listen.listened_at <= current]
    scope_only.extend(scope_filters)
    first_expr = func.min(Listen.listened_at)
    new_rows = db.execute(
        select(
            Listen.artist_name.label("name"),
            first_expr.label("first_played"),
        )
        .where(*scope_only)
        .group_by(Listen.artist_name)
        .having(first_expr >= month_start)
        .having(first_expr < month_end)
        .order_by(first_expr.desc())
    ).all()
    new_artists = [
        {"name": str(row.name), "first_played": row.first_played}
        for row in new_rows
    ]

    return {
        "top_artists": top_artists,
        "top_albums": top_albums,
        "top_tracks": top_tracks,
        "by_hour": by_hour,
        "by_weekday": by_weekday,
        "new_artists": new_artists,
        "total_plays": int(total_plays or 0),
        "total_ms": int(total_ms or 0),
    }


def _normalized_stats(result: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(result)
    normalized["new_artists"] = [
        {
            "name": row["name"],
            "first_played": listening_stats._as_utc(row["first_played"]),
        }
        for row in result["new_artists"]
    ]
    return normalized


def test_stats_optimized_matches_legacy_implementation(db: Session) -> None:
    alice = add_user(db, "Alice")
    bob = add_user(db, "Bob")
    covered_artist = Artist(name="Covered Artist", monitored=False)
    fallback_artist = Artist(name="Fallback Singer", monitored=False)
    mixed_artist = Artist(name="Mixed Name", monitored=False)
    shared_artist_one = Artist(name="Shared Name", monitored=False)
    shared_artist_two = Artist(name="Shared Name", monitored=False)
    db.add_all(
        [
            covered_artist,
            fallback_artist,
            mixed_artist,
            shared_artist_one,
            shared_artist_two,
        ]
    )
    db.flush()
    covered_album = Album(
        artist_id=int(covered_artist.id), title="Covered Album", kind="album"
    )
    covered_album.cover = "https://images.example/cover.jpg"
    db.add(covered_album)
    db.flush()

    covered_listen = add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 17, 15, 30, tzinfo=UTC),
        artist="Covered Artist",
        track="Song One",
        release="Covered Album",
        duration_ms=200_000,
    )
    covered_listen.artist_id = int(covered_artist.id)
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 17, 16, 30, tzinfo=UTC),
        artist="Covered Artist",
        track="Song One",
        release="Covered Album",
        duration_ms=100_000,
    ).artist_id = int(covered_artist.id)
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 15, 3, 30, tzinfo=UTC),
        artist="Covered Artist",
        track="Song Two",
        release="Covered Album",
        duration_ms=50_000,
    ).artist_id = int(covered_artist.id)
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 17, 18, 0, tzinfo=UTC),
        artist="Fallback Singer",
        track="Fallback Tune",
        release="",
        duration_ms=None,
    )
    add_listen(
        db,
        user_id=bob.id,
        listened_at=datetime(2026, 12, 12, 15, 0, tzinfo=UTC),
        artist="Beta",
        track="Other Song",
        release=None,
        duration_ms=300_000,
    )
    add_listen(
        db,
        user_id=None,
        listened_at=datetime(2026, 12, 15, 3, 30, tzinfo=UTC),
        artist="Gamma",
        track="Guest Song",
        release="Guest Record",
        duration_ms=100_000,
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
        artist="Old Artist",
        track="Old Song",
        release="Old Record",
        duration_ms=50_000,
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 5, 12, 0, tzinfo=UTC),
        artist="Old Artist",
        track="Old Song",
        release="Old Record",
        duration_ms=50_000,
    )
    add_listen(
        db,
        user_id=bob.id,
        listened_at=datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
        artist="Shared Prior",
        track="Shared Song",
        release="Shared Record",
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
        artist="Shared Prior",
        track="Shared Song",
        release="Shared Record",
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
        artist="Fresh Artist",
        track="Fresh Song",
        release="Fresh EP",
        duration_ms=None,
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2025, 11, 1, 10, 0, tzinfo=UTC),
        artist="Ancient Artist",
        track="Ancient Song",
        release="Ancient Record",
        duration_ms=50_000,
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 18, 13, 0, tzinfo=UTC),
        artist="Future Artist",
        track="Future Song",
        release="Future Record",
        duration_ms=50_000,
    )
    # More than TOP_LIMIT artists and tracks, with plays that produce ties.
    for index in range(1, 13):
        add_listen(
            db,
            user_id=alice.id,
            listened_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
            + timedelta(minutes=index),
            artist=f"Tie Artist {index:02d}",
            track="Tie Song",
            release="Tie Record",
            duration_ms=10_000 * index,
        )
        add_listen(
            db,
            user_id=alice.id,
            listened_at=datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
            + timedelta(minutes=index),
            artist="Tie Album Artist",
            track=f"Tie Track {index:02d}",
            release=f"Tie Album {index % 3:02d}",
            duration_ms=1_000,
        )
    db.flush()

    # Mixed matched/unmatched listens for one name, and two distinct artist ids
    # sharing another name. Top artists must group by (artist_name, artist_id).
    for offset in range(8):
        add_listen(
            db,
            user_id=alice.id,
            listened_at=datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
            + timedelta(minutes=offset),
            artist="Mixed Name",
            track="Mixed Song",
            release="Mixed Album",
        ).artist_id = int(mixed_artist.id)
    for offset in range(4):
        add_listen(
            db,
            user_id=alice.id,
            listened_at=datetime(2026, 12, 16, 2, 0, tzinfo=UTC)
            + timedelta(minutes=offset),
            artist="Mixed Name",
            track="Mixed Song",
            release="Mixed Album",
        )
    for offset in range(7):
        add_listen(
            db,
            user_id=alice.id,
            listened_at=datetime(2026, 12, 16, 3, 0, tzinfo=UTC)
            + timedelta(minutes=offset),
            artist="Shared Name",
            track="Shared Hit",
            release="Shared Album",
        ).artist_id = int(shared_artist_one.id)
    for offset in range(5):
        add_listen(
            db,
            user_id=alice.id,
            listened_at=datetime(2026, 12, 16, 4, 0, tzinfo=UTC)
            + timedelta(minutes=offset),
            artist="Shared Name",
            track="Shared Hit",
            release="Shared Album",
        ).artist_id = int(shared_artist_two.id)
    db.flush()

    parity = listening_stats.compute_stats(
        db,
        user_id=int(alice.id),
        household=False,
        range_="week",
        timezone="UTC",
        now=NOW,
    )
    assert [
        row for row in parity["top_artists"] if row["name"] == "Mixed Name"
    ] == [
        {"name": "Mixed Name", "artist_id": int(mixed_artist.id), "plays": 8},
        {"name": "Mixed Name", "artist_id": int(mixed_artist.id), "plays": 4},
    ]
    assert [
        row for row in parity["top_artists"] if row["name"] == "Shared Name"
    ] == [
        {"name": "Shared Name", "artist_id": int(shared_artist_one.id), "plays": 7},
        {"name": "Shared Name", "artist_id": int(shared_artist_two.id), "plays": 5},
    ]

    for household in (False, True):
        for range_ in ("week", "month", "year", "all"):
            for timezone in ("UTC", "America/New_York"):
                expected = _legacy_compute_stats(
                    db,
                    user_id=None if household else int(alice.id),
                    household=household,
                    range_=range_,
                    timezone=timezone,
                    now=NOW,
                )
                actual = listening_stats.compute_stats(
                    db,
                    user_id=None if household else int(alice.id),
                    household=household,
                    range_=range_,
                    timezone=timezone,
                    now=NOW,
                )
                assert _normalized_stats(actual) == _normalized_stats(expected), (
                    household,
                    range_,
                    timezone,
                )


def test_stats_new_artists_use_scope_and_local_calendar_month(db: Session) -> None:
    alice = add_user(db, "Alice")
    bob = add_user(db, "Bob")

    # 2026-12-01 06:00 UTC is 01:00 Dec 1 in New York; 04:30 UTC is Nov 30 local.
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 1, 6, 0, tzinfo=UTC),
        artist="Local December",
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 1, 4, 30, tzinfo=UTC),
        artist="Local November",
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
        artist="Old Artist",
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 5, 12, 0, tzinfo=UTC),
        artist="Old Artist",
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
        artist="Fresh Artist",
    )
    add_listen(
        db,
        user_id=bob.id,
        listened_at=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
        artist="Bob Artist",
    )
    add_listen(
        db,
        user_id=None,
        listened_at=datetime(2026, 12, 4, 12, 0, tzinfo=UTC),
        artist="Guest Artist",
    )

    me = listening_stats.compute_stats(
        db,
        user_id=int(alice.id),
        household=False,
        range_="week",
        timezone="America/New_York",
        now=NOW,
    )
    names = [row["name"] for row in me["new_artists"]]
    assert names == ["Fresh Artist", "Local December"]

    household = listening_stats.compute_stats(
        db,
        user_id=None,
        household=True,
        range_="week",
        timezone="America/New_York",
        now=NOW,
    )
    household_names = {row["name"] for row in household["new_artists"]}
    assert household_names == {
        "Fresh Artist",
        "Local December",
        "Bob Artist",
        "Guest Artist",
    }


def test_stats_top_artists_artist_id_and_album_covers(db: Session) -> None:
    user = add_user(db)
    artist = Artist(name="Covered Artist", monitored=False)
    db.add(artist)
    db.flush()
    album = Album(artist_id=int(artist.id), title="Covered Album", kind="album")
    album.cover = "https://images.example/cover.jpg"
    db.add(album)
    db.flush()

    add_listen(
        db,
        user_id=user.id,
        listened_at=NOW - timedelta(hours=1),
        artist="Covered Artist",
        track="Covered Track",
        release="Covered Album",
    )
    # No artist_id on the listen row: fallback lookup by case-insensitive name.
    db.flush()
    result = listening_stats.compute_stats(
        db,
        user_id=int(user.id),
        household=False,
        range_="week",
        timezone="UTC",
        now=NOW,
    )
    assert result["top_artists"][0]["artist_id"] == int(artist.id)
    assert result["top_albums"][0]["cover"] == "https://images.example/cover.jpg"


def test_recent_listens_scope_household_and_matched_flag(db: Session) -> None:
    alice = add_user(db, "Alice")
    bob = add_user(db, "Bob")
    older = add_listen(
        db,
        user_id=alice.id,
        listened_at=NOW - timedelta(hours=2),
        artist="Older",
        track="Older Track",
        match_status="matched",
    )
    unattributed = add_listen(
        db,
        user_id=None,
        listened_at=NOW - timedelta(minutes=30),
        artist="Unattributed",
        track="Guest Track",
        match_status="pending",
    )
    newest = add_listen(
        db,
        user_id=bob.id,
        listened_at=NOW - timedelta(minutes=5),
        artist="Newest",
        track="Bob Track",
    )
    add_listen(
        db,
        user_id=alice.id,
        listened_at=NOW + timedelta(minutes=5),
        artist="Future",
        track="Future Track",
    )

    mine = listening_stats.recent_listens(
        db,
        user_id=int(alice.id),
        household=False,
        limit=50,
        now=NOW,
    )
    assert [item["id"] for item in mine] == [int(older.id)]
    assert mine[0]["user"] == {"id": int(alice.id), "name": "Alice"}
    assert mine[0]["matched"] is True

    household = listening_stats.recent_listens(
        db,
        user_id=None,
        household=True,
        limit=50,
        now=NOW,
    )
    assert [item["id"] for item in household] == [
        int(newest.id),
        int(unattributed.id),
        int(older.id),
    ]
    assert [item["artist"] for item in household] == [
        "Newest",
        "Unattributed",
        "Older",
    ]
    assert household[1]["user"] is None
    assert household[1]["matched"] is False
    assert all(item["artist"] != "Future" for item in household)


def test_now_playing_drops_stale_and_orders_playing_first(db: Session) -> None:
    user = add_user(db, "Alice")
    current = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    stale = NowPlaying(
        user_id=user.id,
        server_account_id=None,
        source="plex_webhook",
        player_key="old",
        client="plexamp",
        artist="Old",
        track="Old Track",
        state="playing",
        position_ms=1000,
        duration_ms=200_000,
        updated_at=current - timedelta(minutes=31),
    )
    paused = NowPlaying(
        user_id=user.id,
        server_account_id=None,
        source="plex_webhook",
        player_key="paused",
        client="plexamp",
        artist="Paused Artist",
        track="Paused Track",
        state="paused",
        position_ms=2000,
        duration_ms=200_000,
        updated_at=current - timedelta(minutes=5),
    )
    playing = NowPlaying(
        user_id=None,
        server_account_id=None,
        source="listenbrainz",
        player_key="playing",
        client="music_assistant",
        artist="Playing Artist",
        track="Playing Track",
        release="Playing Album",
        cover="https://images.example/now.jpg",
        state="playing",
        position_ms=3000,
        duration_ms=None,
        updated_at=current - timedelta(minutes=10),
    )
    db.add_all([stale, paused, playing])
    db.flush()

    items = listening_stats.now_playing_items(db, now=current)
    assert [item["player"] for item in items] == ["playing", "paused"]
    assert items[0]["user"] is None
    assert items[0]["state"] == "playing"
    assert items[0]["position_ms"] == 3000
    assert items[0]["duration_ms"] is None
    assert items[1]["user"] == {"id": int(user.id), "name": "Alice"}


def test_now_playing_cover_serialization(db: Session) -> None:
    current = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)

    def make(player_key: str, cover: str, minutes: int) -> NowPlaying:
        return NowPlaying(
            user_id=None,
            server_account_id=None,
            source="plex_webhook",
            player_key=player_key,
            client="plexamp",
            artist="Artist",
            track=player_key,
            cover=cover,
            state="playing",
            position_ms=0,
            duration_ms=200_000,
            updated_at=current - timedelta(minutes=minutes),
        )

    rows = {
        "relative": make(
            "relative", "/library/metadata/1/thumb/2", 1
        ),
        "relative-query": make(
            "relative-query", "/library/metadata/1/thumb/2?width=300", 2
        ),
        "same-host": make(
            "same-host",
            "http://plex.test:32400/library/metadata/3/art/4"
            "?X-Plex-Token=stored-secret-token",
            3,
        ),
        "external": make(
            "external",
            "https://resources.tidal.com/images/now.jpg",
            4,
        ),
        "external-query": make(
            "external-query",
            "https://resources.tidal.com/images/now.jpg?width=300",
            5,
        ),
        "external-other": make(
            "external-other", "https://images.example/now.jpg", 6
        ),
        "http-lan": make(
            "http-lan",
            "http://192.168.1.10:32400/library/metadata/5/thumb/6",
            7,
        ),
        "userinfo": make(
            "userinfo",
            "https://user@resources.tidal.com/images/now.jpg",
            8,
        ),
        "invalid": make("invalid", "/other/thumb/5", 9),
    }
    db.add_all(list(rows.values()))
    db.flush()

    items = listening_stats.now_playing_items(
        db, now=current, plex_url="http://plex.test:32400"
    )
    by_player = {item["player"]: item for item in items}
    assert by_player["relative"]["cover"] == (
        f"/api/now-playing/{rows['relative'].id}/cover"
    )
    assert by_player["relative-query"]["cover"] is None
    assert by_player["same-host"]["cover"] == (
        f"/api/now-playing/{rows['same-host'].id}/cover"
    )
    assert by_player["external"]["cover"] == (
        "https://resources.tidal.com/images/now.jpg"
    )
    assert by_player["external-query"]["cover"] is None
    assert by_player["external-other"]["cover"] is None
    assert by_player["http-lan"]["cover"] is None
    assert by_player["userinfo"]["cover"] is None
    assert by_player["invalid"]["cover"] is None
    assert "stored-secret-token" not in str(items)


def _bootstrap_admin(client: TestClient) -> tuple[int, str]:
    response = bootstrap_login(client)
    assert response.status_code == 200, response.text
    session = client.get("/api/session").json()
    return int(session["user"]["id"]), get_csrf(client)


def _member_client(app: Any, fake_provider: Any) -> tuple[TestClient, int]:
    member_client = TestClient(app)
    _, auth = start_plex(member_client)
    callback = complete_plex_callback(
        member_client,
        fake_provider,
        auth,
        PlexProviderAccount(id=222, username="Member"),
    )
    assert callback.status_code == 302
    session = member_client.get("/api/session").json()
    return member_client, int(session["user"]["id"])


def test_stats_api_defaults_scopes_and_errors(
    client: TestClient,
    app: Any,
    fake_provider: Any,
) -> None:
    admin_id, _ = _bootstrap_admin(client)
    with app.state.session_factory() as db:
        member = add_user(db, "Member User")
        with_now = datetime.now(UTC)
        add_listen(
            db,
            user_id=admin_id,
            listened_at=with_now - timedelta(hours=1),
            artist="Admin Artist",
            track="Admin Track",
        )
        add_listen(
            db,
            user_id=int(member.id),
            listened_at=with_now - timedelta(hours=2),
            artist="Member Artist",
            track="Member Track",
        )
        add_listen(
            db,
            user_id=None,
            listened_at=with_now - timedelta(hours=3),
            artist="Guest Artist",
            track="Guest Track",
        )
        db.commit()
        member_id = int(member.id)

    default = client.get("/api/stats")
    assert default.status_code == 200, default.text
    body = default.json()
    assert body["total_plays"] == 1
    assert len(body["by_hour"]) == 24
    assert len(body["by_weekday"]) == 7
    assert body["top_artists"][0]["name"] == "Admin Artist"

    household = client.get("/api/stats?scope=household&range=week")
    assert household.status_code == 200
    assert household.json()["total_plays"] == 3

    scoped = client.get(f"/api/stats?scope=user&user_id={member_id}")
    assert scoped.status_code == 200
    assert scoped.json()["total_plays"] == 1
    assert scoped.json()["top_artists"][0]["name"] == "Member Artist"

    missing = client.get("/api/stats?scope=user")
    assert missing.status_code == 422
    assert missing.json()["detail"] == "user_id is required with scope=user"

    unknown = client.get("/api/stats?scope=user&user_id=99999")
    assert unknown.status_code == 404
    assert unknown.json()["detail"] == "User not found"

    invalid_scope = client.get("/api/stats?scope=everyone")
    assert invalid_scope.status_code == 422

    member_client, _ = _member_client(app, fake_provider)
    forbidden = member_client.get("/api/stats?scope=user&user_id=1")
    assert forbidden.status_code == 403
    assert forbidden.json()["detail"] == "Admins only"
    member_household = member_client.get("/api/stats?scope=household")
    assert member_household.status_code == 200


def test_stats_api_timezone_param_and_default(
    client: TestClient, app: Any
) -> None:
    admin_id, _ = _bootstrap_admin(client)
    with app.state.session_factory() as db:
        # Fixed winter date: 2026-01-15 is a Thursday.
        add_listen(
            db,
            user_id=admin_id,
            listened_at=datetime(2026, 1, 15, 13, 0, tzinfo=UTC),
            artist="Midday Artist",
            track="Midday Track",
        )
        add_listen(
            db,
            user_id=admin_id,
            listened_at=datetime(2026, 1, 15, 4, 30, tzinfo=UTC),
            artist="Late Artist",
            track="Late Track",
        )
        db.commit()

    # The default app setting is UTC: both listens land on Thursday.
    default = client.get("/api/stats?range=all")
    assert default.status_code == 200, default.text
    default_body = default.json()
    assert default_body["by_hour"][13] == 1
    assert default_body["by_hour"][4] == 1
    assert sum(default_body["by_hour"]) == 2
    assert default_body["by_weekday"][3] == 2
    assert sum(default_body["by_weekday"]) == 2

    utc = client.get("/api/stats?range=all&tz=UTC")
    assert utc.status_code == 200
    assert utc.json()["by_hour"] == default_body["by_hour"]
    assert utc.json()["by_weekday"] == default_body["by_weekday"]

    # America/New_York in January is UTC-5: 13:00 -> 08:00 Thursday, while
    # 04:30 on Thursday is 23:30 Wednesday (weekday shifts across midnight).
    new_york = client.get("/api/stats?range=all&tz=America/New_York")
    assert new_york.status_code == 200, new_york.text
    new_york_body = new_york.json()
    assert new_york_body["by_hour"][8] == 1
    assert new_york_body["by_hour"][23] == 1
    assert sum(new_york_body["by_hour"]) == 2
    assert new_york_body["by_weekday"][3] == 1
    assert new_york_body["by_weekday"][2] == 1
    assert sum(new_york_body["by_weekday"]) == 2

    for bad_tz in ("Not/AZone", "A" * 65, ""):
        invalid = client.get(f"/api/stats?range=all&tz={bad_tz}")
        assert invalid.status_code == 422
        assert invalid.json() == {"detail": "Unknown time zone."}

    # With no tz param, the server's AppSettings.timezone applies.
    with app.state.session_factory() as db:
        settings_store.update(db, {"timezone": "America/New_York"})
    fallback = client.get("/api/stats?range=all")
    assert fallback.status_code == 200
    fallback_body = fallback.json()
    assert fallback_body["by_hour"][8] == 1
    assert fallback_body["by_hour"][23] == 1
    assert fallback_body["by_weekday"][3] == 1
    assert fallback_body["by_weekday"][2] == 1

    # An explicit tz still overrides the app setting.
    override = client.get("/api/stats?range=all&tz=UTC")
    assert override.status_code == 200
    assert override.json()["by_hour"][13] == 1
    assert override.json()["by_weekday"][3] == 2


def test_non_utc_buckets_match_plain_timezone_conversion(db: Session) -> None:
    alice = add_user(db, "Alice")
    # Cover both 2026 DST transitions for New York (Mar 8, Nov 1), the
    # 30-minute DST transitions for Lord Howe (Apr 5, Oct 4), and ordinary
    # days. Include minutes off the quarter hour to exercise bucketing.
    days = [
        datetime(2026, 3, 7, tzinfo=UTC),
        datetime(2026, 3, 8, tzinfo=UTC),
        datetime(2026, 3, 9, tzinfo=UTC),
        datetime(2026, 4, 4, tzinfo=UTC),
        datetime(2026, 4, 5, tzinfo=UTC),
        datetime(2026, 4, 6, tzinfo=UTC),
        datetime(2026, 6, 15, tzinfo=UTC),
        datetime(2026, 10, 3, tzinfo=UTC),
        datetime(2026, 10, 4, tzinfo=UTC),
        datetime(2026, 10, 5, tzinfo=UTC),
        datetime(2026, 10, 31, tzinfo=UTC),
        datetime(2026, 11, 1, tzinfo=UTC),
        datetime(2026, 11, 2, tzinfo=UTC),
    ]
    for day in days:
        for hour in range(24):
            for minute in (0, 7, 30, 45):
                add_listen(
                    db,
                    user_id=int(alice.id),
                    listened_at=day + timedelta(hours=hour, minutes=minute),
                    artist="Zone Artist",
                    track="Zone Track",
                    duration_ms=1_000 + ((hour * 101 + minute * 7) % 240_000),
                )

    # A 20-year New York history exercising many DST transitions and the
    # pre-2007 US transition rules, plus monthly samples across the span.
    for year in range(2005, 2027):
        for month in range(1, 13):
            monthly = datetime(year, month, 15, tzinfo=UTC)
            for hour in (2, 7, 23):
                add_listen(
                    db,
                    user_id=int(alice.id),
                    listened_at=monthly + timedelta(hours=hour, minutes=13),
                    artist="Long Zone Artist",
                    track="Long Zone Track",
                    duration_ms=2_000 + ((year + month + hour) * 53),
                )
        transition_days: list[tuple[int, int]] = []
        for day in range(8, 15):
            transition_days.append((3, day))
        for day in range(1, 8):
            transition_days.append((11, day))
        if year <= 2006:
            for day in range(2, 9):
                transition_days.append((4, day))
            for day in range(29, 32):
                transition_days.append((10, day))
        for month, day in transition_days:
            base = datetime(year, month, day, tzinfo=UTC)
            for hour in (2, 7, 23):
                add_listen(
                    db,
                    user_id=int(alice.id),
                    listened_at=base + timedelta(hours=hour, minutes=37),
                    artist="Long Zone Artist",
                    track="Long Zone Track",
                    duration_ms=3_000 + ((year + month + day + hour) * 29),
                )

    def plain_buckets(timezone: str) -> tuple[list[int], list[int], int, int]:
        local = func.timezone(timezone, Listen.listened_at)
        hour_expr = extract("hour", local)
        dow_expr = extract("isodow", local)
        rows = db.execute(
            select(
                hour_expr,
                dow_expr,
                func.count(),
                func.coalesce(
                    func.sum(func.coalesce(Listen.duration_ms, 0)), 0
                ),
            )
            .where(Listen.listened_at <= NOW)
            .group_by(hour_expr, dow_expr)
        ).all()
        by_hour = [0] * 24
        by_weekday = [0] * 7
        total_plays = 0
        total_ms = 0
        for hour_raw, dow_raw, plays_raw, ms_raw in rows:
            plays = int(plays_raw or 0)
            total_plays += plays
            total_ms += int(ms_raw or 0)
            by_hour[int(hour_raw)] += plays
            by_weekday[int(dow_raw) - 1] += plays
        return by_hour, by_weekday, total_plays, total_ms

    for timezone in (
        "America/New_York",
        "Asia/Kolkata",
        "Asia/Kathmandu",
        "Australia/Lord_Howe",
        "UTC",
    ):
        expected_hours, expected_weekdays, expected_plays, expected_ms = (
            plain_buckets(timezone)
        )
        actual = listening_stats.compute_stats(
            db,
            user_id=None,
            household=True,
            range_="all",
            timezone=timezone,
            now=NOW,
        )
        assert actual["by_hour"] == expected_hours, timezone
        assert actual["by_weekday"] == expected_weekdays, timezone
        assert actual["total_plays"] == expected_plays, timezone
        assert actual["total_ms"] == expected_ms, timezone
        assert sum(actual["by_hour"]) == expected_plays, timezone
        assert sum(actual["by_weekday"]) == expected_plays, timezone


def test_recent_and_now_playing_api(client: TestClient, app: Any) -> None:
    admin_id, _ = _bootstrap_admin(client)
    with app.state.session_factory() as db:
        now = datetime.now(UTC)
        add_listen(
            db,
            user_id=admin_id,
            listened_at=now - timedelta(minutes=2),
            artist="Admin Song",
            track="Track A",
            match_status="matched",
        )
        add_listen(
            db,
            user_id=None,
            listened_at=now - timedelta(minutes=1),
            artist="Guest Song",
            track="Track B",
            match_status="pending",
        )
        db.add_all(
            [
                NowPlaying(
                    user_id=None,
                    server_account_id=None,
                    source="plex_webhook",
                    player_key="stale",
                    client="plexamp",
                    artist="Stale",
                    track="Stale Track",
                    state="playing",
                    position_ms=0,
                    duration_ms=100_000,
                    updated_at=now - timedelta(minutes=45),
                ),
                NowPlaying(
                    user_id=admin_id,
                    server_account_id=None,
                    source="plex_webhook",
                    player_key="live",
                    client="plexamp",
                    artist="Live",
                    track="Live Track",
                    state="playing",
                    position_ms=5000,
                    duration_ms=180_000,
                    updated_at=now - timedelta(minutes=1),
                ),
            ]
        )
        db.commit()

    household = client.get("/api/listens/recent?scope=household&limit=1")
    assert household.status_code == 200, household.text
    items = household.json()["items"]
    assert len(items) == 1
    assert items[0]["user"] is None
    assert items[0]["matched"] is False

    mine = client.get("/api/listens/recent")
    assert mine.status_code == 200
    mine_items = mine.json()["items"]
    assert len(mine_items) == 1
    assert mine_items[0]["artist"] == "Admin Song"
    assert mine_items[0]["matched"] is True
    assert mine_items[0]["user"] == {"id": admin_id, "name": "boss"}

    now_playing = client.get("/api/now-playing")
    assert now_playing.status_code == 200, now_playing.text
    playing_items = now_playing.json()["items"]
    assert [item["player"] for item in playing_items] == ["live"]
    assert playing_items[0]["position_ms"] == 5000
    assert playing_items[0]["duration_ms"] == 180_000


def _now_playing_row(
    *,
    player_key: str,
    cover: str | None,
    updated_at: datetime | None = None,
) -> NowPlaying:
    return NowPlaying(
        user_id=None,
        server_account_id=None,
        source="plex_webhook",
        player_key=player_key,
        client="plexamp",
        artist="Artist",
        track="Track",
        cover=cover,
        state="playing",
        position_ms=0,
        duration_ms=200_000,
        updated_at=updated_at or datetime.now(UTC),
    )


def test_now_playing_cover_route_requires_plex_url(
    client: TestClient, app: Any
) -> None:
    _bootstrap_admin(client)
    with app.state.session_factory() as db:
        row = _now_playing_row(
            player_key="no-url", cover="/library/metadata/1/thumb/2"
        )
        db.add(row)
        db.commit()
        row_id = int(row.id)

    response = client.get(f"/api/now-playing/{row_id}/cover")
    assert response.status_code == 404


def test_now_playing_cover_route_with_fake_cache_and_errors(
    settings_factory: Any, fake_provider: Any
) -> None:
    settings = settings_factory(
        plex_url="http://plex.test:32400",
        plex_token="super-secret-token",
    )
    fake_image = FakePlexImageProvider()
    app = create_app(
        settings,
        plex_provider=fake_provider,
        plex_image_provider=fake_image,
    )
    with TestClient(app) as client:
        _bootstrap_admin(client)
        with app.state.session_factory() as db:
            valid = _now_playing_row(
                player_key="valid",
                cover=(
                    "http://plex.test:32400/library/metadata/1/thumb/2"
                    "?X-Plex-Token=stored-secret-token"
                ),
            )
            invalid = _now_playing_row(
                player_key="invalid", cover="/media/metadata/1/thumb/2"
            )
            failing = _now_playing_row(
                player_key="failing",
                cover="/library/metadata/9/thumb/9",
            )
            db.add_all([valid, invalid, failing])
            db.commit()
            valid_id = int(valid.id)
            invalid_id = int(invalid.id)
            failing_id = int(failing.id)

        response = client.get(f"/api/now-playing/{valid_id}/cover")
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "image/png"
        assert response.headers["cache-control"] == "private, max-age=300"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.content == fake_image.data
        assert fake_image.paths == ["/library/metadata/1/thumb/2"]
        assert "super-secret-token" not in response.content.decode("latin-1")
        assert "super-secret-token" not in str(response.headers)
        assert "stored-secret-token" not in response.content.decode("latin-1")
        assert "stored-secret-token" not in str(response.headers)

        cached = client.get(f"/api/now-playing/{valid_id}/cover")
        assert cached.status_code == 200
        assert fake_image.paths == ["/library/metadata/1/thumb/2"]

        missing = client.get("/api/now-playing/999999/cover")
        assert missing.status_code == 404
        invalid_response = client.get(f"/api/now-playing/{invalid_id}/cover")
        assert invalid_response.status_code == 404

        fake_image.error = PlexProviderError("Plex unavailable")
        failed = client.get(f"/api/now-playing/{failing_id}/cover")
        assert failed.status_code == 502
        assert failed.json() == {"detail": "Couldn't load artwork from Plex."}

        fake_image.error = None
        member_client, _ = _member_client(app, fake_provider)
        member_response = member_client.get(f"/api/now-playing/{valid_id}/cover")
        assert member_response.status_code == 200


def test_cover_cache_enforces_byte_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_stats, "COVER_CACHE_MAX_BYTES", 8)
    cache = api_stats._CoverCache()
    cache.set("a", PlexImage(data=b"12345", content_type="image/png"))
    cache.set("b", PlexImage(data=b"67890", content_type="image/png"))
    assert cache.get("a") is None
    assert cache.get("b") is not None


def test_cover_cache_enforces_entry_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_stats, "COVER_CACHE_LIMIT", 2)
    cache = api_stats._CoverCache()
    cache.set("a", PlexImage(data=b"a", content_type="image/png"))
    cache.set("b", PlexImage(data=b"b", content_type="image/png"))
    cache.set("c", PlexImage(data=b"c", content_type="image/png"))
    assert cache.get("a") is None
    assert cache.get("b") is not None
    assert cache.get("c") is not None


async def test_cover_cache_coalesces_concurrent_misses(
    settings_factory: Any, fake_provider: Any
) -> None:
    class SlowImageProvider(FakePlexImageProvider):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def fetch_image(self, path: str) -> PlexImage:
            self.calls += 1
            await asyncio.sleep(0.02)
            return await super().fetch_image(path)

    fake_image = SlowImageProvider()
    settings = settings_factory(
        plex_url="http://plex.test:32400",
        plex_token="secret-token",
    )
    app = create_app(
        settings,
        plex_provider=fake_provider,
        plex_image_provider=fake_image,
    )
    with app.state.session_factory() as db:
        row = _now_playing_row(
            player_key="coalesce", cover="/library/metadata/1/thumb/2"
        )
        db.add(row)
        db.commit()
        row_id = int(row.id)
    request = SimpleNamespace(app=app)

    async def call() -> Any:
        with app.state.session_factory() as db:
            return await api_stats.get_now_playing_cover(
                row_id, request, db, None
            )

    first, second = await asyncio.gather(call(), call())
    assert first.body == fake_image.data
    assert second.body == fake_image.data
    assert fake_image.calls == 1


async def test_cover_cache_cancelled_follower_keeps_fetch_for_leader(
    settings_factory: Any, fake_provider: Any
) -> None:
    class GatedImageProvider(FakePlexImageProvider):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def fetch_image(self, path: str) -> PlexImage:
            self.calls += 1
            self.started.set()
            await self.release.wait()
            return await super().fetch_image(path)

    fake_image = GatedImageProvider()
    settings = settings_factory(
        plex_url="http://plex.test:32400",
        plex_token="secret-token",
    )
    app = create_app(
        settings,
        plex_provider=fake_provider,
        plex_image_provider=fake_image,
    )
    with app.state.session_factory() as db:
        row = _now_playing_row(
            player_key="coalesce-cancel",
            cover="/library/metadata/1/thumb/2",
        )
        db.add(row)
        db.commit()
        row_id = int(row.id)
    request = SimpleNamespace(app=app)

    async def call() -> Any:
        with app.state.session_factory() as db:
            return await api_stats.get_now_playing_cover(
                row_id, request, db, None
            )

    leader = asyncio.create_task(call())
    await fake_image.started.wait()
    cancelled = asyncio.create_task(call())
    other = asyncio.create_task(call())
    await asyncio.sleep(0.01)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    fake_image.release.set()
    first, second = await asyncio.gather(leader, other)
    assert first.body == fake_image.data
    assert second.body == fake_image.data
    assert fake_image.calls == 1


async def test_cover_cache_coalesces_concurrent_errors(
    settings_factory: Any, fake_provider: Any
) -> None:
    class FailingImageProvider(FakePlexImageProvider):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def fetch_image(self, path: str) -> PlexImage:
            self.calls += 1
            await asyncio.sleep(0.02)
            self.paths.append(path)
            raise PlexProviderError("Plex unavailable")

    fake_image = FailingImageProvider()
    settings = settings_factory(
        plex_url="http://plex.test:32400",
        plex_token="secret-token",
    )
    app = create_app(
        settings,
        plex_provider=fake_provider,
        plex_image_provider=fake_image,
    )
    with app.state.session_factory() as db:
        row = _now_playing_row(
            player_key="coalesce-error", cover="/library/metadata/1/thumb/2"
        )
        db.add(row)
        db.commit()
        row_id = int(row.id)
    request = SimpleNamespace(app=app)

    async def call() -> Any:
        with app.state.session_factory() as db:
            try:
                await api_stats.get_now_playing_cover(
                    row_id, request, db, None
                )
            except HTTPException as exc:
                return exc
        raise AssertionError("expected HTTPException")

    results = await asyncio.gather(*(call() for _ in range(5)))
    assert all(
        isinstance(result, HTTPException)
        and result.status_code == 502
        and result.detail == "Couldn't load artwork from Plex."
        for result in results
    )
    assert fake_image.calls == 1
    assert fake_image.paths == ["/library/metadata/1/thumb/2"]

    again = await call()
    assert isinstance(again, HTTPException)
    assert again.status_code == 502
    assert fake_image.calls == 2
