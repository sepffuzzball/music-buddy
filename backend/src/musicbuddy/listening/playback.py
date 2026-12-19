"""Plex webhook playback state machine (INT-06, INT-07, SCR-03)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from musicbuddy.core.notify import notify
from musicbuddy.db.listening import Listen, NowPlaying, PlaybackSession, PlexAccount
from musicbuddy.listening.record import (
    ListenInput,
    lock_account,
    record_listen,
)

NOW_PLAYING_SOURCE = "plex_webhook"
PLEX_EVENTS = frozenset(
    {
        "media.play",
        "media.pause",
        "media.resume",
        "media.stop",
        "media.scrobble",
    }
)
RECENT_STOP_WINDOW = timedelta(minutes=10)
STALE_PADDING = timedelta(minutes=10)
STALE_MINIMUM = timedelta(minutes=30)
RESTART_OFFSET_MS = 10_000


@dataclass
class PlexEvent:
    """Normalized Plex webhook event."""

    event: str
    server_account_id: int
    account_title: str
    player_uuid: str
    player_title: str
    player_local: bool
    metadata: dict[str, Any] = field(default_factory=dict)
    received_at: datetime = field(default_factory=lambda: datetime.now(UTC))


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _elapsed_ms(start: datetime, end: datetime) -> int:
    return max(0, int((end - start).total_seconds() * 1000))


def _cap_duration(value: int, duration_ms: int | None) -> int:
    capped = max(0, value)
    if duration_ms and duration_ms > 0:
        return min(capped, duration_ms)
    return capped


def _player_key(ev: PlexEvent) -> str:
    return f"{ev.server_account_id}:{ev.player_uuid}"


def _lock_player(db: Session, ev: PlexEvent) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('playback'), hashtext(:player))"),
        {"player": _player_key(ev)},
    )


def _parse_guids(metadata: dict[str, Any]) -> tuple[str | None, str | None]:
    raw = metadata.get("Guid")
    if raw is None:
        raw = metadata.get("guid")
    if raw is None:
        raw = []
    entries = raw if isinstance(raw, list) else [raw]
    recording_mbid: str | None = None
    isrc: str | None = None
    for entry in entries:
        if isinstance(entry, dict):
            value = entry.get("id")
        else:
            value = entry
        if not isinstance(value, str):
            continue
        text = value.strip()
        lowered = text.lower()
        if lowered.startswith("mbid://") and recording_mbid is None:
            recording_mbid = text[len("mbid://") :]
        elif lowered.startswith("isrc://") and isrc is None:
            isrc = text[len("isrc://") :]
    return recording_mbid, isrc


def _client_for(ev: PlexEvent, metadata: dict[str, Any]) -> str:
    product = str(metadata.get("product") or metadata.get("player_product") or "")
    haystack = f"{ev.player_title} {product}".casefold()
    if "plexamp" in haystack:
        return "plexamp"
    return "plex"


def _metadata_fields(
    metadata: dict[str, Any],
) -> tuple[str, str, str | None, str, int | None, int | None, str | None, str | None, str | None]:
    rating_key = str(metadata.get("ratingKey") or metadata.get("rating_key") or "")
    title = str(metadata.get("title") or "")
    artist = str(
        metadata.get("grandparentTitle")
        or metadata.get("originalTitle")
        or metadata.get("artist")
        or ""
    )
    release_raw = metadata.get("parentTitle")
    release = str(release_raw) if release_raw is not None else None
    cover_raw = (
        metadata.get("thumb")
        or metadata.get("parentThumb")
        or metadata.get("grandparentThumb")
    )
    cover = str(cover_raw) if cover_raw is not None else None
    recording_mbid, isrc = _parse_guids(metadata)
    duration_ms = _int_or_none(metadata.get("duration"))
    view_offset = _int_or_none(metadata.get("viewOffset"))
    return (
        rating_key,
        title,
        release,
        artist,
        duration_ms,
        view_offset,
        recording_mbid,
        isrc,
        cover,
    )


def _upsert_plex_account(db: Session, ev: PlexEvent) -> PlexAccount:
    account = db.scalar(
        select(PlexAccount)
        .where(PlexAccount.server_account_id == ev.server_account_id)
        .execution_options(populate_existing=True)
    )
    name = ev.account_title.strip() or f"Account {ev.server_account_id}"
    if account is None:
        account = PlexAccount(
            server_account_id=ev.server_account_id,
            name=name,
            user_id=None,
        )
        db.add(account)
        db.flush()
        return account
    if ev.account_title.strip() and account.name != name:
        account.name = name
        account.updated_at = ev.received_at
    return account


def _notify_admins_account_zero(db: Session) -> None:
    notify(
        db,
        kind="plex_account_zero",
        title="Plex reported account ID 0",
        body=(
            "A Plex webhook arrived with account ID 0, which can happen while guest "
            "access is enabled. Those plays may be stored unattributed."
        ),
        user_id=None,
        dedupe_key="plex_account_zero",
    )


def _open_sessions(db: Session, ev: PlexEvent) -> list[PlaybackSession]:
    return list(
        db.scalars(
            select(PlaybackSession)
            .where(
                PlaybackSession.server_account_id == ev.server_account_id,
                PlaybackSession.player_uuid == ev.player_uuid,
                PlaybackSession.state != "stopped",
            )
            .order_by(PlaybackSession.last_event_at.desc(), PlaybackSession.id.desc())
        ).all()
    )


def _open_for_rating(
    db: Session,
    ev: PlexEvent,
    rating_key: str,
) -> PlaybackSession | None:
    return db.scalar(
        select(PlaybackSession)
        .where(
            PlaybackSession.server_account_id == ev.server_account_id,
            PlaybackSession.player_uuid == ev.player_uuid,
            PlaybackSession.rating_key == rating_key,
            PlaybackSession.state != "stopped",
        )
        .order_by(PlaybackSession.id.desc())
        .limit(1)
    )


def _recent_stopped(
    db: Session,
    ev: PlexEvent,
    rating_key: str,
) -> PlaybackSession | None:
    cutoff = ev.received_at - RECENT_STOP_WINDOW
    return db.scalar(
        select(PlaybackSession)
        .where(
            PlaybackSession.server_account_id == ev.server_account_id,
            PlaybackSession.player_uuid == ev.player_uuid,
            PlaybackSession.rating_key == rating_key,
            PlaybackSession.state == "stopped",
            PlaybackSession.last_event_at >= cutoff,
        )
        .order_by(PlaybackSession.last_event_at.desc(), PlaybackSession.id.desc())
        .limit(1)
    )


def _session_started_at(
    session: PlaybackSession,
    ev: PlexEvent,
    accumulated_ms: int,
) -> datetime:
    metadata = (
        session.session_metadata if isinstance(session.session_metadata, dict) else {}
    )
    raw = metadata.get("_started_at")
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            return parsed
    return ev.received_at - timedelta(milliseconds=accumulated_ms)


def _new_session(
    ev: PlexEvent,
    metadata: dict[str, Any],
    *,
    rating_key: str,
    state: str,
    accumulated_ms: int,
    duration_ms: int | None,
    view_offset: int | None,
    started_at: datetime,
) -> PlaybackSession:
    stored_metadata = dict(metadata)
    stored_metadata["_started_at"] = started_at.isoformat()
    return PlaybackSession(
        server_account_id=ev.server_account_id,
        player_uuid=ev.player_uuid,
        rating_key=rating_key,
        state=state,
        accumulated_ms=accumulated_ms,
        last_event_at=ev.received_at,
        last_offset_ms=view_offset,
        duration_ms=duration_ms,
        scrobbled=False,
        listen_id=None,
        session_metadata=stored_metadata,
        updated_at=ev.received_at,
    )


def _add_elapsed(
    session: PlaybackSession,
    at: datetime,
    duration_ms: int | None = None,
) -> None:
    if session.state == "playing":
        session.accumulated_ms += _elapsed_ms(session.last_event_at, at)
    effective_duration = duration_ms if duration_ms is not None else session.duration_ms
    session.accumulated_ms = _cap_duration(session.accumulated_ms, effective_duration)
    if duration_ms is not None:
        session.duration_ms = duration_ms
    session.last_event_at = at
    session.updated_at = at


def _is_restart(
    session: PlaybackSession,
    event_name: str,
    view_offset: int | None,
) -> bool:
    if event_name != "media.play":
        return False
    if view_offset is None or view_offset >= RESTART_OFFSET_MS:
        return False
    duration_ms = session.duration_ms
    last_offset_ms = session.last_offset_ms
    if duration_ms is None or duration_ms <= 0 or last_offset_ms is None:
        return False
    return last_offset_ms * 10 >= duration_ms * 9


def _is_stale(session: PlaybackSession, at: datetime) -> bool:
    duration_ms = session.duration_ms or 0
    limit = max(timedelta(milliseconds=duration_ms) + STALE_PADDING, STALE_MINIMUM)
    return at - session.last_event_at > limit


def _upsert_now_playing(
    db: Session,
    ev: PlexEvent,
    *,
    account: PlexAccount,
    client: str,
    artist: str,
    track: str,
    release: str | None,
    rating_key: str,
    cover: str | None,
    state: str,
    position_ms: int | None,
    duration_ms: int | None,
) -> None:
    player_key = _player_key(ev)
    row = db.scalar(
        select(NowPlaying).where(
            NowPlaying.source == NOW_PLAYING_SOURCE,
            NowPlaying.player_key == player_key,
        )
    )
    if row is None:
        row = NowPlaying(
            user_id=account.user_id,
            server_account_id=ev.server_account_id,
            source=NOW_PLAYING_SOURCE,
            player_key=player_key,
            client=client,
            artist=artist,
            track=track,
            release=release,
            rating_key=rating_key,
            cover=cover,
            state=state,
            position_ms=position_ms,
            duration_ms=duration_ms,
            updated_at=ev.received_at,
        )
        db.add(row)
        return
    row.user_id = account.user_id
    row.server_account_id = ev.server_account_id
    row.client = client
    row.artist = artist
    row.track = track
    row.release = release
    row.rating_key = rating_key
    row.cover = cover
    row.state = state
    row.position_ms = position_ms
    row.duration_ms = duration_ms
    row.updated_at = ev.received_at


def _delete_now_playing(db: Session, ev: PlexEvent, rating_key: str) -> None:
    player_key = _player_key(ev)
    rows = db.scalars(
        select(NowPlaying).where(
            NowPlaying.source == NOW_PLAYING_SOURCE,
            NowPlaying.player_key == player_key,
            NowPlaying.rating_key == rating_key,
        )
    ).all()
    for row in rows:
        db.delete(row)


def _listen_input(
    ev: PlexEvent,
    *,
    client: str,
    rating_key: str,
    artist: str,
    track: str,
    release: str | None,
    duration_ms: int | None,
    played_ms: int | None,
    recording_mbid: str | None,
    isrc: str | None,
    started_at: datetime,
    event_key: str,
) -> ListenInput:
    return ListenInput(
        user_id=None,
        server_account_id=ev.server_account_id,
        source="plex_webhook",
        client=client,
        listened_at=started_at,
        started_at=started_at,
        duration_ms=duration_ms,
        played_ms=played_ms,
        artist_name=artist,
        track_name=track,
        release_name=release,
        recording_mbid=recording_mbid,
        isrc=isrc,
        plex_rating_key=rating_key or None,
        extra={"event": ev.event},
        event_key=event_key,
    )


def _record_session_listen(
    db: Session,
    ev: PlexEvent,
    session: PlaybackSession,
    *,
    played_ms: int | None,
) -> Listen | None:
    metadata = (
        session.session_metadata if isinstance(session.session_metadata, dict) else {}
    )
    (
        rating_key,
        title,
        release,
        artist,
        duration_ms,
        _view_offset,
        recording_mbid,
        isrc,
        _cover,
    ) = _metadata_fields(metadata)
    return record_listen(
        db,
        _listen_input(
            ev,
            client=_client_for(ev, metadata),
            rating_key=rating_key or session.rating_key,
            artist=artist,
            track=title,
            release=release,
            duration_ms=duration_ms if duration_ms is not None else session.duration_ms,
            played_ms=played_ms,
            recording_mbid=recording_mbid,
            isrc=isrc,
            started_at=_session_started_at(session, ev, session.accumulated_ms),
            event_key=f"plex:{session.server_account_id}:{session.player_uuid}:{session.id}",
        ),
    )


def _stop_session(
    db: Session,
    ev: PlexEvent,
    session: PlaybackSession,
    *,
    duration_ms: int | None = None,
) -> Listen | None:
    _add_elapsed(session, ev.received_at, duration_ms)
    session.state = "stopped"
    session.updated_at = ev.received_at
    listen: Listen | None = None
    if not session.scrobbled:
        listen = _record_session_listen(
            db,
            ev,
            session,
            played_ms=session.accumulated_ms,
        )
        if listen is not None:
            session.listen_id = listen.id
    _delete_now_playing(db, ev, session.rating_key)
    db.flush()
    return listen


def _expire_stale_sessions(
    db: Session,
    ev: PlexEvent,
) -> None:
    for session in _open_sessions(db, ev):
        if not _is_stale(session, ev.received_at):
            continue
        session.state = "stopped"
        session.last_event_at = ev.received_at
        session.updated_at = ev.received_at
        if not session.scrobbled:
            listen = _record_session_listen(
                db,
                ev,
                session,
                played_ms=session.accumulated_ms,
            )
            if listen is not None:
                session.listen_id = listen.id
        _delete_now_playing(db, ev, session.rating_key)
    db.flush()


def handle_plex_event(db: Session, ev: PlexEvent) -> Listen | None:
    """Apply a Plex webhook event to playback sessions, now playing and listens."""
    metadata = dict(ev.metadata or {})
    if str(metadata.get("type") or "").casefold() != "track":
        return None
    if ev.server_account_id == 0:
        _notify_admins_account_zero(db)
        db.flush()
        return None
    if ev.event not in PLEX_EVENTS:
        return None

    lock_account(db, ev.server_account_id)
    _lock_player(db, ev)
    account = _upsert_plex_account(db, ev)
    client = _client_for(ev, metadata)
    (
        rating_key,
        title,
        release,
        artist,
        duration_ms,
        view_offset,
        _recording_mbid,
        _isrc,
        cover,
    ) = _metadata_fields(metadata)

    _expire_stale_sessions(db, ev)

    if ev.event in ("media.play", "media.resume"):
        open_sessions = _open_sessions(db, ev)
        session = next(
            (
                open_session
                for open_session in open_sessions
                if open_session.rating_key == rating_key
            ),
            None,
        )
        for other in open_sessions:
            if other.rating_key != rating_key:
                _stop_session(db, ev, other)
        if session is not None:
            _add_elapsed(session, ev.received_at, duration_ms)
        if session is not None and _is_restart(session, ev.event, view_offset):
            _stop_session(db, ev, session)
            session = None
        if session is None:
            session = _new_session(
                ev,
                metadata,
                rating_key=rating_key,
                state="playing",
                accumulated_ms=0,
                duration_ms=duration_ms,
                view_offset=view_offset,
                started_at=ev.received_at,
            )
            db.add(session)
        else:
            session.state = "playing"
            if view_offset is not None:
                session.last_offset_ms = view_offset
            stored_metadata = dict(session.session_metadata or {})
            stored_metadata.update(metadata)
            session.session_metadata = stored_metadata
            session.updated_at = ev.received_at
        _upsert_now_playing(
            db,
            ev,
            account=account,
            client=client,
            artist=artist,
            track=title,
            release=release,
            rating_key=rating_key,
            cover=cover,
            state="playing",
            position_ms=(
                view_offset if view_offset is not None else session.accumulated_ms
            ),
            duration_ms=duration_ms or session.duration_ms,
        )
        db.flush()
        return None

    if ev.event == "media.pause":
        session = _open_for_rating(db, ev, rating_key)
        if session is None:
            session = _new_session(
                ev,
                metadata,
                rating_key=rating_key,
                state="paused",
                accumulated_ms=0,
                duration_ms=duration_ms,
                view_offset=view_offset,
                started_at=ev.received_at,
            )
            db.add(session)
        else:
            _add_elapsed(session, ev.received_at, duration_ms)
            session.state = "paused"
            if view_offset is not None:
                session.last_offset_ms = view_offset
            session.updated_at = ev.received_at
        _upsert_now_playing(
            db,
            ev,
            account=account,
            client=client,
            artist=artist,
            track=title,
            release=release,
            rating_key=rating_key,
            cover=cover,
            state="paused",
            position_ms=(
                view_offset if view_offset is not None else session.accumulated_ms
            ),
            duration_ms=duration_ms or session.duration_ms,
        )
        db.flush()
        return None

    if ev.event == "media.scrobble":
        session = _open_for_rating(db, ev, rating_key)
        if session is None:
            if _recent_stopped(db, ev, rating_key) is not None:
                return None
            session = _new_session(
                ev,
                metadata,
                rating_key=rating_key,
                state="stopped",
                accumulated_ms=0,
                duration_ms=duration_ms,
                view_offset=view_offset,
                started_at=ev.received_at,
            )
            db.add(session)
            db.flush()
            recorded = _record_session_listen(
                db, ev, session, played_ms=None
            )
            session.scrobbled = True
            if recorded is not None:
                session.listen_id = recorded.id
            session.updated_at = ev.received_at
            db.flush()
            return recorded
        if session.scrobbled:
            return None
        _add_elapsed(session, ev.received_at, duration_ms)
        if view_offset is not None:
            session.last_offset_ms = view_offset
        session.updated_at = ev.received_at
        recorded = _record_session_listen(db, ev, session, played_ms=None)
        session.scrobbled = True
        if recorded is not None:
            session.listen_id = recorded.id
        db.flush()
        return recorded

    # media.stop
    session = _open_for_rating(db, ev, rating_key)
    if session is None:
        if _recent_stopped(db, ev, rating_key) is not None:
            _delete_now_playing(db, ev, rating_key)
            db.flush()
            return None
        session = _new_session(
            ev,
            metadata,
            rating_key=rating_key,
            state="stopped",
            accumulated_ms=0,
            duration_ms=duration_ms,
            view_offset=view_offset,
            started_at=ev.received_at,
        )
        db.add(session)
        _delete_now_playing(db, ev, rating_key)
        db.flush()
        return None
    return _stop_session(db, ev, session, duration_ms=duration_ms)


__all__ = ["NOW_PLAYING_SOURCE", "PLEX_EVENTS", "PlexEvent", "handle_plex_event"]
