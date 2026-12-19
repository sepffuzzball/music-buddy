"""Listening statistics, recent history and now-playing queries (SCR-06, SCR-07, INT-18)."""

from __future__ import annotations

import heapq
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from sqlalchemy import SmallInteger, case, cast, extract, func, literal_column, select, text
from sqlalchemy.orm import Session, aliased

from musicbuddy.core.fetch import ARTWORK_HOSTS
from musicbuddy.core.security import utcnow
from musicbuddy.db.listening import Listen, NowPlaying
from musicbuddy.db.models import User
from musicbuddy.db.music import Album, Artist
from musicbuddy.providers.plex import plex_image_path

RANGES = ("week", "month", "year", "all")
RANGE_DAYS = {"week": 7, "month": 30, "year": 365}
NOW_PLAYING_MAX_AGE = timedelta(minutes=30)
TOP_LIMIT = 10


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def range_since(range_: str, now: datetime) -> datetime | None:
    if range_ not in RANGES:
        raise ValueError(f"Unknown stats range: {range_!r}")
    if range_ == "all":
        return None
    return _as_utc(now) - timedelta(days=RANGE_DAYS[range_])


def _scope_filters(
    *, user_id: int | None, household: bool
) -> list[Any]:
    if household:
        return []
    if user_id is None:
        raise ValueError("user_id is required for a user-scoped query")
    return [Listen.user_id == user_id]


def _month_bounds(now: datetime, timezone_name: str) -> tuple[datetime, datetime]:
    zone = ZoneInfo(timezone_name)
    local_now = _as_utc(now).astimezone(zone)
    start_local = local_now.replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    if start_local.month == 12:
        next_local = start_local.replace(year=start_local.year + 1, month=1)
    else:
        next_local = start_local.replace(month=start_local.month + 1)
    return start_local.astimezone(UTC), next_local.astimezone(UTC)


def _resolve_artist_ids(db: Session, names: list[str]) -> dict[str, int]:
    if not names:
        return {}
    lowered = {name.lower() for name in names}
    rows = db.execute(
        select(Artist.id, Artist.name).where(
            func.lower(Artist.name).in_(sorted(lowered))
        )
    ).all()
    lookup: dict[str, int] = {}
    for artist_id, name in rows:
        if isinstance(name, str):
            lookup.setdefault(name.lower(), int(artist_id))
    return lookup


def _album_covers(
    db: Session, pairs: list[tuple[str, str]]
) -> dict[tuple[str, str], str | None]:
    if not pairs:
        return {}
    wanted_titles = {title.lower() for title, _ in pairs}
    rows = db.execute(
        select(Album.title, Artist.name, Album.cover)
        .join(Artist, Album.artist_id == Artist.id)
        .where(func.lower(Album.title).in_(sorted(wanted_titles)))
    ).all()
    covers: dict[tuple[str, str], str | None] = {}
    for title, artist, cover in rows:
        if not isinstance(title, str) or not isinstance(artist, str):
            continue
        key = (title.lower(), artist.lower())
        if key not in covers or (covers[key] is None and cover is not None):
            covers[key] = cover if isinstance(cover, str) else None
    return covers


def _set_local_settings(db: Session, settings: dict[str, str]) -> None:
    if not settings:
        return
    args = ", ".join(
        f"set_config('{name}', :{name}, true)" for name in settings
    )
    db.execute(text(f"SELECT {args}"), settings)


def compute_stats(
    db: Session,
    *,
    user_id: int | None,
    household: bool,
    range_: str,
    timezone: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute listening stats with aggregates executed in PostgreSQL."""
    # Parameterized stats queries rely on range selectivity. Keep PostgreSQL
    # from switching to a generic plan after psycopg prepares the statements,
    # and prefer ordered index-only aggregation (which can run in parallel for
    # the plain group-by) over hash or sequential plans. For the year range,
    # limiting parallel workers makes the planner aggregate partially in
    # workers instead of merging every grouped row in the leader.
    _set_local_settings(
        db,
        {
            "plan_cache_mode": "force_custom_plan",
            "enable_hashagg": "off",
            "enable_seqscan": "off",
            "enable_bitmapscan": "off",
            "max_parallel_workers_per_gather": (
                "2" if range_ == "year" else "8"
            ),
            "parallel_setup_cost": "0",
            "parallel_tuple_cost": "0",
            "min_parallel_table_scan_size": "8MB",
            "min_parallel_index_scan_size": "512kB",
        },
    )
    current = _as_utc(now if now is not None else utcnow())
    since = range_since(range_, current)
    scope_filters = _scope_filters(user_id=user_id, household=household)
    filters: list[Any] = [Listen.listened_at <= current]
    if since is not None:
        filters.append(Listen.listened_at >= since)
    filters.extend(scope_filters)

    month_start, _ = _month_bounds(current, timezone)

    # One ordered index-only scan produces per-track counts. The query returns
    # rows sorted by (artist, release, track), so artist totals and album totals
    # are accumulated as contiguous runs without extra dicts. Track counts use a
    # dict because the same track can appear on multiple releases.
    rollup_stmt = (
        select(
            Listen.artist_name.label("artist_name"),
            Listen.release_name.label("release_name"),
            Listen.track_name.label("track_name"),
            func.count().label("plays"),
        )
        .where(*filters)
        .group_by(Listen.artist_name, Listen.release_name, Listen.track_name)
        .order_by(Listen.artist_name, Listen.release_name, Listen.track_name)
    )
    connection = db.connection()
    compiled = rollup_stmt.compile(dialect=connection.dialect)
    raw_connection: Any = connection.connection

    artist_name_plays: dict[str, int] = {}
    album_candidates: list[tuple[int, str, str]] = []
    track_plays: dict[tuple[str, str], int] = {}
    album_append = album_candidates.append
    track_get = track_plays.get

    cur_artist: str | None = None
    cur_release: str | None = None
    has_album = False
    artist_plays = 0
    album_plays = 0

    with raw_connection.cursor() as cursor:
        cursor.execute(str(compiled), compiled.params)
        rollup_rows = cursor.fetchall()

    for artist_name, release_raw, track_name, plays in rollup_rows:
        if artist_name != cur_artist:
            if cur_artist is not None:
                artist_name_plays[cur_artist] = artist_plays
                if has_album and cur_release is not None:
                    album_append((-album_plays, cur_release, cur_artist))
            cur_artist = artist_name
            cur_release = release_raw
            has_album = bool(release_raw)
            artist_plays = 0
            album_plays = 0
        elif release_raw != cur_release:
            if cur_artist is not None and has_album and cur_release is not None:
                album_append((-album_plays, cur_release, cur_artist))
            cur_release = release_raw
            has_album = bool(release_raw)
            album_plays = 0

        artist_plays += plays
        if has_album:
            album_plays += plays
        key = (track_name, artist_name)
        track_plays[key] = track_get(key, 0) + plays

    if cur_artist is not None:
        artist_name_plays[cur_artist] = artist_plays
        if has_album and cur_release is not None:
            album_append((-album_plays, cur_release, cur_artist))

    # Top artists are grouped by (artist_name, artist_id) like the legacy query.
    # The narrow stats indexes do not carry artist_id, so resolve it only for
    # candidate artist names, adding more names until no remaining name could
    # enter the top list. Candidate names are queried in rank order.
    artist_entries: list[tuple[int, str, int | None]] = []
    ordered_artist_names = sorted(
        artist_name_plays,
        key=lambda name: (-artist_name_plays[name], name),
    )
    offset = 0
    while offset < len(ordered_artist_names):
        if len(artist_entries) >= TOP_LIMIT:
            threshold = -artist_entries[TOP_LIMIT - 1][0]
            worst_name = artist_entries[TOP_LIMIT - 1][1]
            next_name = ordered_artist_names[offset]
            next_total = artist_name_plays[next_name]
            if next_total < threshold or (
                next_total == threshold and next_name >= worst_name
            ):
                break
        batch = ordered_artist_names[offset : offset + TOP_LIMIT]
        offset += len(batch)
        rows = db.execute(
            select(
                Listen.artist_name.label("artist_name"),
                Listen.artist_id.label("artist_id"),
                func.count().label("plays"),
            )
            .where(*filters, Listen.artist_name.in_(batch))
            .group_by(Listen.artist_name, Listen.artist_id)
        ).all()
        for row_name, row_artist_id, row_plays in rows:
            artist_entries.append(
                (
                    -int(row_plays),
                    str(row_name),
                    int(row_artist_id) if row_artist_id is not None else None,
                )
            )
        artist_entries = heapq.nsmallest(
            TOP_LIMIT,
            artist_entries,
            key=lambda entry: (
                entry[0],
                entry[1],
                entry[2] is None,
                entry[2] if entry[2] is not None else 0,
            ),
        )

    top_artist_entries = artist_entries
    unresolved = [
        artist_name
        for _, artist_name, artist_id in top_artist_entries
        if artist_id is None
    ]
    name_lookup = _resolve_artist_ids(db, unresolved)
    top_artists = []
    for neg_plays, artist_name, artist_id in top_artist_entries:
        resolved_id = artist_id
        if resolved_id is None:
            resolved_id = name_lookup.get(artist_name.lower())
        top_artists.append(
            {
                "name": artist_name,
                "artist_id": resolved_id,
                "plays": -neg_plays,
            }
        )

    top_album_entries = heapq.nsmallest(TOP_LIMIT, album_candidates)
    cover_lookup = _album_covers(
        db, [(title, artist) for _, title, artist in top_album_entries]
    )
    top_albums = [
        {
            "title": title,
            "artist": artist,
            "plays": -neg_plays,
            "cover": cover_lookup.get((title.lower(), artist.lower())),
        }
        for neg_plays, title, artist in top_album_entries
    ]

    top_track_entries = heapq.nsmallest(
        TOP_LIMIT,
        ((-plays, title, artist) for (title, artist), plays in track_plays.items()),
    )
    top_tracks = [
        {
            "title": title,
            "artist": artist,
            "plays": -neg_plays,
        }
        for neg_plays, title, artist in top_track_entries
    ]

    # Hour and weekday buckets in the configured timezone (Monday = 0), together
    # with the totals, in one pass. Short rolling ranges are much cheaper with
    # a bitmap scan and hash aggregate; longer ranges prefer the ordered scan.
    if range_ in ("week", "month"):
        _set_local_settings(
            db,
            {
                "enable_hashagg": "on",
                "enable_bitmapscan": "on",
                "enable_indexonlyscan": "off",
            },
        )
    else:
        _set_local_settings(
            db,
            {
                "max_parallel_workers_per_gather": "8",
                "min_parallel_table_scan_size": "0",
                "min_parallel_index_scan_size": "0",
            },
        )
    if timezone == "UTC":
        local_time = func.timezone(literal_column("'UTC'"), Listen.listened_at)
        hour_expr: Any = cast(extract("hour", local_time), SmallInteger)
        weekday_expr: Any = cast(extract("isodow", local_time), SmallInteger)
    else:
        local_time = func.timezone(timezone, Listen.listened_at)
        hour_expr = extract("hour", local_time)
        weekday_expr = extract("isodow", local_time)
    bucket_rows = db.execute(
        select(
            hour_expr,
            weekday_expr,
            func.count(),
            func.coalesce(
                func.sum(func.coalesce(Listen.duration_ms, 0)), 0
            ),
        )
        .where(*filters)
        .group_by(hour_expr, weekday_expr)
    ).all()
    by_hour = [0] * 24
    by_weekday = [0] * 7
    total_plays = 0
    total_ms = 0
    for hour_raw, isodow_raw, plays_raw, ms_raw in bucket_rows:
        plays = int(plays_raw or 0)
        total_plays += plays
        total_ms += int(ms_raw or 0)
        hour_index = int(hour_raw)
        if 0 <= hour_index < 24:
            by_hour[hour_index] += plays
        weekday_index = int(isodow_raw) - 1
        if 0 <= weekday_index < 7:
            by_weekday[weekday_index] += plays

    # New artists: aggregate the current-month plays first (materialized CTE)
    # so the anti-join runs once per artist rather than once per listen. This is
    # independent of the selected stats range.
    _set_local_settings(
        db,
        {
            "enable_hashagg": "on",
            "enable_bitmapscan": "off",
            "enable_indexonlyscan": "on",
            "min_parallel_table_scan_size": "8MB",
            "min_parallel_index_scan_size": "512kB",
        },
    )
    month_filters: list[Any] = [
        Listen.listened_at >= month_start,
        Listen.listened_at <= current,
        *scope_filters,
    ]
    month_artists = (
        select(
            Listen.artist_name,
            func.min(Listen.listened_at).label("first_played"),
        )
        .where(*month_filters)
        .group_by(Listen.artist_name)
        .cte("month_artists")
        .prefix_with("MATERIALIZED")
    )
    prior = aliased(Listen)
    prior_conditions: list[Any] = [
        prior.artist_name == month_artists.c.artist_name,
        prior.listened_at < month_start,
    ]
    if not household:
        prior_conditions.append(prior.user_id == user_id)
    prior_exists = select(1).where(*prior_conditions).exists()
    new_rows = db.execute(
        select(month_artists.c.artist_name, month_artists.c.first_played)
        .where(~prior_exists)
        .order_by(month_artists.c.first_played.desc())
    ).all()
    new_artists = [
        {"name": str(row.artist_name), "first_played": row.first_played}
        for row in new_rows
    ]

    return {
        "top_artists": top_artists,
        "top_albums": top_albums,
        "top_tracks": top_tracks,
        "by_hour": by_hour,
        "by_weekday": by_weekday,
        "new_artists": new_artists,
        "total_plays": total_plays,
        "total_ms": total_ms,
    }


def recent_listens(
    db: Session,
    *,
    user_id: int | None,
    household: bool,
    limit: int = 50,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    current = _as_utc(now if now is not None else utcnow())
    filters = [Listen.listened_at <= current, *_scope_filters(
        user_id=user_id, household=household
    )]
    rows = db.execute(
        select(Listen, User)
        .outerjoin(User, User.id == Listen.user_id)
        .where(*filters)
        .order_by(Listen.listened_at.desc(), Listen.id.desc())
        .limit(limit)
    ).all()
    items: list[dict[str, Any]] = []
    for listen, user in rows:
        items.append(
            {
                "id": int(listen.id),
                "user": (
                    {"id": int(user.id), "name": str(user.name)}
                    if user is not None
                    else None
                ),
                "artist": str(listen.artist_name),
                "track": str(listen.track_name),
                "release": listen.release_name,
                "listened_at": listen.listened_at,
                "source": str(listen.source),
                "client": str(listen.client),
                "matched": str(listen.match_status or "") == "matched",
            }
        )
    return items


def _artwork_host_allowed(host: str) -> bool:
    normalized = host.lower().rstrip(".")
    for allowed in ARTWORK_HOSTS:
        candidate = str(allowed).strip().lower().rstrip(".")
        if candidate and (
            normalized == candidate or normalized.endswith("." + candidate)
        ):
            return True
    return False


def _now_playing_cover(row: NowPlaying, plex_url: str) -> str | None:
    raw = row.cover
    if not isinstance(raw, str) or not raw.strip():
        return None
    if plex_image_path(raw, plex_url) is not None:
        return f"/api/now-playing/{row.id}/cover"
    value = raw.strip()
    if "?" in value:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme.lower() != "https" or not parts.netloc:
        return None
    if (
        parts.username is not None
        or parts.password is not None
        or "@" in parts.netloc
    ):
        return None
    if not _artwork_host_allowed(parts.hostname or ""):
        return None
    return value


def now_playing_items(
    db: Session,
    *,
    now: datetime | None = None,
    max_age: timedelta = NOW_PLAYING_MAX_AGE,
    plex_url: str = "",
) -> list[dict[str, Any]]:
    current = _as_utc(now if now is not None else utcnow())
    cutoff = current - max_age
    order = case((NowPlaying.state == "playing", 0), else_=1)
    rows = db.execute(
        select(NowPlaying, User)
        .outerjoin(User, User.id == NowPlaying.user_id)
        .where(NowPlaying.updated_at >= cutoff)
        .order_by(order, NowPlaying.updated_at.desc(), NowPlaying.id.desc())
    ).all()
    items: list[dict[str, Any]] = []
    for row, user in rows:
        items.append(
            {
                "user": (
                    {"id": int(user.id), "name": str(user.name)}
                    if user is not None
                    else None
                ),
                "artist": str(row.artist),
                "track": str(row.track),
                "release": row.release,
                "cover": _now_playing_cover(row, plex_url),
                "state": str(row.state),
                "position_ms": int(row.position_ms or 0),
                "duration_ms": row.duration_ms,
                "client": str(row.client),
                "player": row.player_key,
                "updated_at": row.updated_at,
            }
        )
    return items


__all__ = [
    "NOW_PLAYING_MAX_AGE",
    "RANGES",
    "RANGE_DAYS",
    "TOP_LIMIT",
    "compute_stats",
    "now_playing_items",
    "range_since",
    "recent_listens",
]
