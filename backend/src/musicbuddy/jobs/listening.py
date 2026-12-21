"""Listening history, Plex account sync, library mapping and listen matching jobs."""

from __future__ import annotations

import posixpath
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, literal_column, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from musicbuddy.core.config import Settings
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.db.listening import Listen, PlexAccount
from musicbuddy.db.models import User
from musicbuddy.db.music import Album, Artist, Job, SchedulerRun, Track
from musicbuddy.jobs.control import checkpoint
from musicbuddy.jobs.dispatch import enqueue
from musicbuddy.jobs.registry import PRIORITY
from musicbuddy.listening import record, rules
from musicbuddy.listening.record import ListenInput, attribute_account, record_listen
from musicbuddy.providers.plex import history as plex_history
from musicbuddy.providers.plex import library as plex_library
from musicbuddy.providers.plex.history import PlexHistoryProvider, history_provider_for
from musicbuddy.providers.plex.library import (
    _normalize_plex_path,
    _path_within,
    library_provider_for,
)
from musicbuddy.providers.plex.library import (
    list_tracks as _default_list_tracks,
)

PLEX_HISTORY_CURSOR = "plex_history_cursor"
HISTORY_OVERLAP = timedelta(hours=1)
POLL_BATCH_SIZE = 200
LIBRARY_MAP_BATCH_SIZE = 200
LISTEN_MATCH_BATCH_SIZE = 500
STALE_MATCH_RECONSIDER_BATCH_SIZE = 500
MAX_MATCH_ATTEMPTS = 3

# Exposed for tests that inject providers or a track listing without touching
# the provider modules.
list_tracks = _default_list_tracks
_DEFAULT_HISTORY_PROVIDER_FOR = history_provider_for
_DEFAULT_LIBRARY_PROVIDER_FOR = library_provider_for
_DEFAULT_PLEX_LIST_TRACKS = plex_library.list_tracks


class ListeningJobError(RuntimeError):
    """Raised when a listening job kind is unknown."""


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _bounded_int_or_none(value: Any, *, minimum: int) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, float):
        if not value.is_integer():
            return None
        parsed = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text or not text.isdigit():
            return None
        parsed = int(text)
    else:
        return None
    if parsed < minimum:
        return None
    return parsed


def _positive_int_or_none(value: Any) -> int | None:
    return _bounded_int_or_none(value, minimum=1)


def _server_account_int_or_none(value: Any) -> int | None:
    return _bounded_int_or_none(value, minimum=0)


def _clip(value: Any, limit: int = 512) -> str:
    text = "" if value is None else str(value)
    if len(text) > limit:
        return text[:limit]
    return text


def _record_warning(job: Job, message: str) -> None:
    text = str(message or "").strip().splitlines()[0] if str(message or "").strip() else ""
    if not text:
        return
    if len(text) > 500:
        text = text[:497] + "..."
    extra = dict(job.extra) if isinstance(job.extra, dict) else {}
    warnings = extra.get("warnings")
    items = list(warnings) if isinstance(warnings, list) else []
    if text not in items:
        items.append(text)
    extra["warnings"] = items
    job.extra = extra


def _warn_unconfigured(db: Session, job: Job, kind: str) -> None:
    _record_warning(job, f"Plex is not configured; skipping {kind}")
    db.commit()


def _warn_blocked(db: Session, job: Job, exc: ProviderBlocked) -> None:
    _record_warning(job, f"Plex provider blocked until {_as_utc(exc.until).isoformat()}")
    db.commit()


def _parse_guids(guids: list[str]) -> tuple[str | None, str | None]:
    recording_mbid: str | None = None
    isrc: str | None = None
    for raw in guids:
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text:
            continue
        lowered = text.casefold()
        if lowered.startswith("mbid://") and recording_mbid is None:
            recording_mbid = text[len("mbid://") :].strip("/") or None
        elif lowered.startswith("isrc://") and isrc is None:
            isrc = text[len("isrc://") :].strip("/") or None
        elif "musicbrainz.org/recording/" in lowered and recording_mbid is None:
            marker = "musicbrainz.org/recording/"
            recording_mbid = text[lowered.index(marker) + len(marker) :].strip("/") or None
    return recording_mbid, isrc


def _history_provider(settings: Settings) -> PlexHistoryProvider | None:
    resolver = history_provider_for
    if resolver is _DEFAULT_HISTORY_PROVIDER_FOR:
        resolver = plex_history.history_provider_for
    return resolver(settings)


def _library_provider(settings: Settings) -> Any:
    resolver = library_provider_for
    if resolver is _DEFAULT_LIBRARY_PROVIDER_FOR:
        resolver = plex_library.library_provider_for
    return resolver(settings)


def _listen_from_history(item: dict[str, Any]) -> ListenInput | None:
    raw_viewed_at = item.get("viewed_at")
    if not isinstance(raw_viewed_at, datetime):
        return None
    account_id = _int_or_none(item.get("account_id"))
    rating_key_raw = item.get("rating_key")
    rating_key = (
        str(rating_key_raw).strip() if rating_key_raw not in (None, "") else None
    )
    duration_ms = _int_or_none(item.get("duration_ms"))
    if duration_ms is not None and duration_ms < 0:
        duration_ms = None
    guids_raw = item.get("guids")
    guids = [str(value) for value in guids_raw] if isinstance(guids_raw, list) else []
    recording_mbid, isrc = _parse_guids(guids)
    album_raw = item.get("album")
    album = _clip(album_raw) if album_raw not in (None, "") else None
    history_key_raw = item.get("history_key")
    history_key = (
        str(history_key_raw).strip() if history_key_raw not in (None, "") else ""
    )
    machine_identifier = str(
        item.get("machine_identifier") or item.get("server_machine_id") or ""
    ).strip()
    viewed_timestamp = int(_as_utc(raw_viewed_at).timestamp())
    if history_key:
        if machine_identifier:
            event_key = f"plexhist:{machine_identifier}:{history_key}"
        else:
            event_key = f"plexhist:{history_key}"
    else:
        account_key = account_id if account_id is not None else 0
        event_key = f"plexhist:{account_key}:{rating_key or ''}:{viewed_timestamp}"
    return ListenInput(
        user_id=None,
        server_account_id=account_id,
        source="plex_history",
        client="plex",
        listened_at=_as_utc(raw_viewed_at),
        played_ms=None,
        artist_name=_clip(item.get("artist")),
        track_name=_clip(item.get("title")),
        release_name=album,
        duration_ms=duration_ms,
        recording_mbid=recording_mbid,
        isrc=isrc,
        plex_rating_key=rating_key,
        event_key=event_key,
        extra={},
    )


def _cursor_value(row: SchedulerRun | None) -> datetime | None:
    if row is None or row.last_run is None:
        return None
    return _as_utc(row.last_run)


def _save_cursor(db: Session, value: datetime) -> SchedulerRun:
    row = db.get(SchedulerRun, PLEX_HISTORY_CURSOR)
    if row is None:
        row = SchedulerRun(name=PLEX_HISTORY_CURSOR, last_run=value)
        db.add(row)
    else:
        existing = _cursor_value(row)
        if existing is not None and existing >= value:
            return row
        row.last_run = value
    return row


def _handle_plex_poll(db: Session, job: Job, settings: Settings) -> None:
    provider = _history_provider(settings)
    if provider is None:
        _warn_unconfigured(db, job, "plex_poll")
        return
    cursor_row = db.get(SchedulerRun, PLEX_HISTORY_CURSOR)
    cursor = _cursor_value(cursor_row)
    since = cursor - HISTORY_OVERLAP if cursor is not None else None
    try:
        raw_items = provider.history(since)
    except ProviderBlocked as exc:
        _warn_blocked(db, job, exc)
        return
    items: list[tuple[datetime, dict[str, Any]]] = []
    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        raw_viewed_at = item.get("viewed_at")
        if not isinstance(raw_viewed_at, datetime):
            continue
        items.append((_as_utc(raw_viewed_at), item))
    items.sort(key=lambda pair: (pair[0], str(pair[1].get("rating_key") or "")))

    latest = cursor
    for start in range(0, len(items), POLL_BATCH_SIZE):
        batch = items[start : start + POLL_BATCH_SIZE]
        for viewed_at, item in batch:
            listen_input = _listen_from_history(item)
            if listen_input is None:
                continue
            record_listen(db, listen_input)
            if latest is None or viewed_at > latest:
                latest = viewed_at
        db.flush()
        if latest is not None:
            _save_cursor(db, latest)
        checkpoint(db, job)

    enqueue(db, "listen_match", None, {}, priority=PRIORITY["backfill"])
    db.commit()


def _plex_user_map(home_users: list[dict[str, Any]]) -> dict[str, list[int]]:
    by_name: dict[str, list[int]] = {}
    for user in home_users:
        if not isinstance(user, dict):
            continue
        plex_id = _positive_int_or_none(user.get("plex_account_id"))
        if plex_id is None:
            continue
        keys: list[str] = []
        for field in ("name", "username"):
            key = str(user.get(field) or "").strip().casefold()
            if key and key not in keys:
                keys.append(key)
        for key in keys:
            bucket = by_name.setdefault(key, [])
            if plex_id not in bucket:
                bucket.append(plex_id)
    return by_name


def _plex_profile_names(
    home_users: list[dict[str, Any]],
    owner_plex_id: int | None,
    owner_info: Any,
) -> dict[int, tuple[str, str, str | None]]:
    profiles: dict[int, tuple[str, str, str | None]] = {}

    def remember(
        plex_id: int | None,
        raw_name: Any,
        raw_username: Any,
        raw_thumb: Any,
    ) -> None:
        if plex_id is None:
            return
        name = str(raw_name).strip() if raw_name not in (None, "") else ""
        username = (
            str(raw_username).strip() if raw_username not in (None, "") else ""
        )
        thumb = str(raw_thumb).strip() if raw_thumb not in (None, "") else ""
        current_name, current_username, current_thumb = profiles.get(
            plex_id, ("", "", None)
        )
        profiles[plex_id] = (
            current_name or name,
            current_username or username,
            current_thumb or (thumb or None),
        )

    for user in home_users or []:
        if not isinstance(user, dict):
            continue
        remember(
            _positive_int_or_none(user.get("plex_account_id")),
            user.get("name"),
            user.get("username"),
            user.get("thumb"),
        )
    if isinstance(owner_info, dict):
        remember(
            owner_plex_id,
            owner_info.get("name"),
            owner_info.get("username"),
            owner_info.get("thumb"),
        )
    else:
        remember(owner_plex_id, None, None, None)
    return profiles


def _handle_plex_accounts_sync(db: Session, job: Job, settings: Settings) -> None:
    provider = _history_provider(settings)
    if provider is None:
        _warn_unconfigured(db, job, "plex_accounts_sync")
        return
    try:
        system_accounts = provider.system_accounts()
        home_users = provider.home_users()
        owner_resolver = getattr(provider, "owner", None)
        owner_info = owner_resolver() if callable(owner_resolver) else None
    except ProviderBlocked as exc:
        _warn_blocked(db, job, exc)
        return

    owner_plex_id = (
        _positive_int_or_none(owner_info.get("plex_account_id"))
        if isinstance(owner_info, dict)
        else None
    )
    profiles = _plex_profile_names(home_users or [], owner_plex_id, owner_info)
    for plex_id in sorted(profiles):
        name, username, thumb = profiles[plex_id]
        display_name = name or username or str(plex_id)
        stmt = (
            pg_insert(User)
            .values(
                name=_clip(display_name, 255),
                role="member",
                theme="system",
                auth_source="plex",
                username=None,
                password_hash=None,
                plex_account_id=plex_id,
                plex_token_encrypted=None,
                plex_thumb=thumb,
                disabled=False,
            )
            .on_conflict_do_nothing(index_elements=[User.plex_account_id])
        )
        db.execute(stmt)
        if thumb is not None:
            db.execute(
                update(User)
                .where(User.plex_account_id == plex_id)
                .values(plex_thumb=thumb, updated_at=User.updated_at)
            )
    db.commit()

    users_by_name = _plex_user_map(home_users or [])
    for entry in system_accounts or []:
        if not isinstance(entry, dict):
            continue
        server_account_id = _server_account_int_or_none(entry.get("id"))
        if server_account_id is None:
            continue
        name = str(entry.get("name") or "").strip() or str(server_account_id)
        record.lock_account(db, server_account_id)
        account = db.scalar(
            select(PlexAccount)
            .where(PlexAccount.server_account_id == server_account_id)
            .execution_options(populate_existing=True)
        )
        if account is not None and (account.mapping or "auto") == "manual":
            db.commit()
            continue
        if account is None:
            account = PlexAccount(
                server_account_id=server_account_id,
                name=name,
                plex_account_id=None,
                user_id=None,
                mapping="auto",
            )
            db.add(account)
        else:
            if account.name != name:
                account.name = name
            if account.user_id is not None:
                db.commit()
                continue
        if server_account_id == 0:
            account.plex_account_id = None
            db.commit()
            continue
        if server_account_id == 1:
            plex_account_id = owner_plex_id
        else:
            candidates = users_by_name.get(name.casefold(), [])
            if len(candidates) == 1:
                plex_account_id = candidates[0]
            else:
                plex_account_id = None
                if len(candidates) > 1:
                    _record_warning(
                        job,
                        f"Ambiguous Plex account mapping for server account "
                        f"{server_account_id} ({name}): matched multiple plex.tv users",
                    )
                else:
                    _record_warning(
                        job,
                        f"No plex.tv user matched Plex account "
                        f"{server_account_id} ({name})",
                    )
        account.plex_account_id = plex_account_id
        if plex_account_id is not None:
            user = db.scalars(
                select(User)
                .where(
                    User.plex_account_id == plex_account_id,
                    User.disabled.is_(False),
                )
                .order_by(User.id)
            ).first()
            if user is not None:
                attribute_account(db, server_account_id, user.id)
        db.commit()
    db.commit()


def _translate_plex_path(plex_path: str, settings: Settings) -> str | None:
    normalized = _normalize_plex_path(plex_path)
    if not normalized:
        return None
    plex_root = (
        _normalize_plex_path(settings.plex_library_path)
        if settings.plex_library_path.strip()
        else ""
    )
    library_root = (
        _normalize_plex_path(settings.library_path)
        if settings.library_path.strip()
        else ""
    )
    relative: str | None = None
    if plex_root and _path_within(normalized, plex_root):
        relative = posixpath.relpath(normalized, plex_root)
    elif library_root and _path_within(normalized, library_root):
        relative = posixpath.relpath(normalized, library_root)
    elif not plex_root and not library_root:
        relative = normalized.lstrip("/")
    if not relative:
        return None
    normalized_relative = posixpath.normpath(relative).lstrip("/")
    if not normalized_relative or normalized_relative == ".":
        return None
    if normalized_relative == ".." or normalized_relative.startswith("../"):
        return None
    return normalized_relative


def _iter_plex_tracks(settings: Settings, provider: Any) -> Iterator[dict[str, Any]]:
    if list_tracks is not _default_list_tracks:
        yield from list_tracks(settings)
        return
    if plex_library.list_tracks is not _DEFAULT_PLEX_LIST_TRACKS:
        yield from plex_library.list_tracks(settings)
        return
    yield from provider.list_tracks()


def _handle_plex_library_map(db: Session, job: Job, settings: Settings) -> None:
    provider = _library_provider(settings)
    if provider is None:
        _warn_unconfigured(db, job, "plex_library_map")
        return
    processed = 0
    try:
        for entry in _iter_plex_tracks(settings, provider):
            if not isinstance(entry, dict):
                continue
            processed += 1
            rating_key_raw = entry.get("rating_key")
            file_path = entry.get("file")
            if rating_key_raw in (None, "") or not isinstance(file_path, str):
                continue
            relative = _translate_plex_path(file_path, settings)
            if relative is None:
                continue
            track = db.scalar(select(Track).where(Track.path == relative))
            if track is None:
                continue
            extra = dict(track.extra) if isinstance(track.extra, dict) else {}
            rating_key = str(rating_key_raw)
            if extra.get("plex_rating_key") != rating_key:
                extra["plex_rating_key"] = rating_key
                track.extra = extra
            if processed % LIBRARY_MAP_BATCH_SIZE == 0:
                db.flush()
                checkpoint(db, job)
    except ProviderBlocked as exc:
        _warn_blocked(db, job, exc)
        return
    db.flush()
    db.commit()


def _track_indexes(
    db: Session,
) -> tuple[
    dict[tuple[str, str], tuple[int, int]],
    dict[tuple[str, str, str], tuple[int, int]],
    dict[str, int],
]:
    track_index: dict[tuple[str, str], tuple[int, int]] = {}
    album_track_index: dict[tuple[str, str, str], tuple[int, int]] = {}
    rows = db.execute(
        select(Track.id, Track.title, Album.title, Artist.id, Artist.name)
        .join(Album, Album.id == Track.album_id)
        .join(Artist, Artist.id == Album.artist_id)
        .order_by(Track.id)
    ).all()
    for track_id, track_title, album_title, artist_id, artist_name in rows:
        artist_key = rules.normalize_text(str(artist_name or ""))
        title_key = rules.normalize_text(str(track_title or ""))
        album_key = rules.normalize_text(str(album_title or ""))
        if not artist_key or not title_key:
            continue
        value = (int(track_id), int(artist_id))
        track_index.setdefault((artist_key, title_key), value)
        if album_key:
            album_track_index.setdefault((artist_key, title_key, album_key), value)
    artist_index: dict[str, int] = {}
    artist_rows = db.execute(select(Artist.id, Artist.name).order_by(Artist.id)).all()
    for artist_id, artist_name in artist_rows:
        key = rules.normalize_text(str(artist_name or ""))
        if key:
            artist_index.setdefault(key, int(artist_id))
    return track_index, album_track_index, artist_index


def _lookup_track(
    db: Session,
    *,
    plex_rating_key: str | None,
    recording_mbid: str | None,
    isrc: str | None,
) -> tuple[int, int] | None:
    def fetch(condition: Any) -> tuple[int, int] | None:
        row = db.execute(
            select(Track.id, Album.artist_id)
            .join(Album, Album.id == Track.album_id)
            .where(condition)
            .order_by(Track.id)
            .limit(1)
        ).first()
        if row is None:
            return None
        return (int(row[0]), int(row[1]))

    key = (plex_rating_key or "").strip()
    if key:
        found = fetch(
            Track.extra.op("->>", return_type=JSONB)(
                literal_column("'plex_rating_key'")
            )
            == key
        )
        if found is not None:
            return found
        found = fetch(
            Track.extra.op("->", return_type=JSONB)(
                literal_column("'plex_rating_key_aliases'")
            ).contains([key])
        )
        if found is not None:
            return found
    mbid = (recording_mbid or "").strip()
    if mbid:
        found = fetch(func.lower(Track.mbid) == mbid.casefold())
        if found is not None:
            return found
    code = (isrc or "").strip()
    if code:
        found = fetch(func.upper(Track.isrc) == code.upper())
        if found is not None:
            return found
    return None


def _match_listen(
    db: Session,
    listen: Listen,
    track_index: dict[tuple[str, str], tuple[int, int]],
    album_track_index: dict[tuple[str, str, str], tuple[int, int]],
    artist_index: dict[str, int],
    catalog_rev: str | None,
) -> None:
    found: tuple[int, int] | None = None
    if listen.track_id is not None:
        row = db.execute(
            select(Track.id, Album.artist_id)
            .join(Album, Album.id == Track.album_id)
            .where(Track.id == listen.track_id)
            .limit(1)
        ).first()
        if row is not None:
            found = (int(row[0]), int(row[1]))
    if found is None:
        found = _lookup_track(
            db,
            plex_rating_key=listen.plex_rating_key,
            recording_mbid=listen.recording_mbid,
            isrc=listen.isrc,
        )
    if found is None:
        artist_key = rules.normalize_text(str(listen.artist_name or ""))
        title_key = rules.normalize_text(str(listen.track_name or ""))
        if artist_key and title_key:
            release_key = rules.normalize_text(str(listen.release_name or ""))
            if release_key:
                found = album_track_index.get((artist_key, title_key, release_key))
            else:
                found = track_index.get((artist_key, title_key))

    if found is not None:
        track_id, artist_id = found
        listen.track_id = track_id
        listen.artist_id = artist_id
        listen.match_status = "matched"
        extra = dict(listen.extra) if isinstance(listen.extra, dict) else {}
        extra["last_match_at"] = _as_utc(utcnow()).isoformat()
        extra["match_catalog_rev"] = catalog_rev
        listen.extra = extra
        return

    artist_key = rules.normalize_text(str(listen.artist_name or ""))
    matched_artist = artist_index.get(artist_key) if artist_key else None
    if matched_artist is not None:
        listen.artist_id = matched_artist
    extra = dict(listen.extra) if isinstance(listen.extra, dict) else {}
    attempts = _int_or_none(extra.get("match_attempts")) or 0
    attempts += 1
    extra["match_attempts"] = attempts
    extra["last_match_at"] = _as_utc(utcnow()).isoformat()
    extra["match_catalog_rev"] = catalog_rev
    listen.extra = extra
    if attempts >= MAX_MATCH_ATTEMPTS:
        listen.match_status = "unmatched"


def _catalog_revision(db: Session) -> str | None:
    stamps: list[datetime] = []
    created_max = db.scalar(select(func.max(Track.created_at)))
    if created_max is not None:
        stamps.append(_as_utc(created_max))
    updated_column = getattr(Track, "updated_at", None)
    if updated_column is not None:
        updated_max = db.scalar(select(func.max(updated_column)))
        if updated_max is not None:
            stamps.append(_as_utc(updated_max))
    if not stamps:
        return None
    return max(stamps).isoformat()


def _reset_unmatched_candidates(db: Session, candidates: list[Listen]) -> None:
    for listen in candidates:
        extra = dict(listen.extra) if isinstance(listen.extra, dict) else {}
        extra["match_attempts"] = 0
        listen.extra = extra
        listen.match_status = "pending"
    if candidates:
        db.flush()


def _reconsider_unmatched(db: Session) -> None:
    current_rev = _catalog_revision(db)
    if current_rev is not None:
        revision_candidates = db.scalars(
            select(Listen)
            .where(
                Listen.match_status == "unmatched",
                or_(
                    Listen.extra["match_catalog_rev"].astext.is_(None),
                    Listen.extra["match_catalog_rev"].astext < current_rev,
                ),
            )
            .order_by(Listen.listened_at, Listen.id)
        ).all()
        _reset_unmatched_candidates(db, list(revision_candidates))

    stale_before = _as_utc(utcnow() - timedelta(hours=24)).isoformat()
    stale_candidates = db.scalars(
        select(Listen)
        .where(
            Listen.match_status == "unmatched",
            Listen.extra["last_match_at"].astext.is_not(None),
            Listen.extra["last_match_at"].astext < stale_before,
        )
        .order_by(
            Listen.extra["last_match_at"].astext,
            Listen.listened_at,
            Listen.id,
        )
        .limit(STALE_MATCH_RECONSIDER_BATCH_SIZE)
    ).all()
    _reset_unmatched_candidates(db, list(stale_candidates))


def _handle_listen_match(db: Session, job: Job, settings: Settings) -> None:
    del settings
    _reconsider_unmatched(db)
    catalog_rev = _catalog_revision(db)
    track_index, album_track_index, artist_index = _track_indexes(db)
    last_listened_at: datetime | None = None
    last_id = 0
    while True:
        filters: list[Any] = [Listen.match_status == "pending"]
        if last_listened_at is not None:
            filters.append(
                or_(
                    Listen.listened_at > last_listened_at,
                    and_(
                        Listen.listened_at == last_listened_at,
                        Listen.id > last_id,
                    ),
                )
            )
        batch = db.scalars(
            select(Listen)
            .where(*filters)
            .order_by(Listen.listened_at, Listen.id)
            .limit(LISTEN_MATCH_BATCH_SIZE)
        ).all()
        if not batch:
            break
        for listen in batch:
            _match_listen(
                db,
                listen,
                track_index,
                album_track_index,
                artist_index,
                catalog_rev,
            )
            last_listened_at = listen.listened_at
            last_id = int(listen.id)
        db.flush()
        checkpoint(db, job)
    db.commit()


def handle(db: Session, job: Job, settings: Settings) -> None:
    """Execute one listening-history job."""
    kind = str(job.kind or "").strip().lower()
    if kind == "plex_poll":
        _handle_plex_poll(db, job, settings)
    elif kind == "plex_accounts_sync":
        _handle_plex_accounts_sync(db, job, settings)
    elif kind == "plex_library_map":
        _handle_plex_library_map(db, job, settings)
    elif kind == "listen_match":
        _handle_listen_match(db, job, settings)
    else:
        raise ListeningJobError(f"Unsupported listening job kind: {job.kind!r}")


__all__ = ["ListeningJobError", "handle"]
