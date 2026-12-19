"""Listen persistence, deduplication and account attribution (SCR-02, SCR-04, SCR-05)."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import exists, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from musicbuddy.core.security import utcnow
from musicbuddy.db.listening import (
    Listen,
    ListenObservation,
    NowPlaying,
    PlexAccount,
    RelayOutbox,
)
from musicbuddy.db.music import Link
from musicbuddy.listening import rules

SOURCES = frozenset(
    {
        "plex_webhook",
        "plex_history",
        "listenbrainz",
        "import_listenbrainz",
        "import_lastfm",
    }
)
CLIENTS = frozenset({"plexamp", "plex", "music_assistant", "other"})
RELAY_TARGETS = ("listenbrainz", "lastfm")
RELAY_SOURCES = frozenset({"plex_webhook", "plex_history", "listenbrainz"})
ATTRIBUTION_BATCH_SIZE = 100
ATTRIBUTION_RELAY_DAYS = 14
MAX_EVENT_KEY_LENGTH = 200
_DEDUPE_SKEW = rules.DEDUPE_SKEW
_LISTEN_LOOKBACK = timedelta(milliseconds=rules.MAX_LISTEN_MS) + _DEDUPE_SKEW


def _is_aware(value: datetime) -> bool:
    return value.tzinfo is not None and value.utcoffset() is not None


@dataclass
class ListenInput:
    """Fields for a listen before persistence."""

    user_id: int | None
    server_account_id: int | None
    source: str
    client: str
    listened_at: datetime
    artist_name: str
    track_name: str
    started_at: datetime | None = None
    duration_ms: int | None = None
    played_ms: int | None = None
    release_name: str | None = None
    recording_mbid: str | None = None
    artist_mbids: list[str] = field(default_factory=list)
    release_mbid: str | None = None
    isrc: str | None = None
    tidal_id: str | None = None
    plex_rating_key: str | None = None
    event_key: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.source not in SOURCES:
            raise ValueError(f"unknown listen source: {self.source!r}")
        if self.client not in CLIENTS:
            raise ValueError(f"unknown listen client: {self.client!r}")
        for name, value in (
            ("artist_name", self.artist_name),
            ("track_name", self.track_name),
            ("release_name", self.release_name),
        ):
            if value is not None and len(value) > 512:
                raise ValueError(f"{name} longer than 512 characters")
        if not _is_aware(self.listened_at):
            raise ValueError("listened_at must be timezone-aware")
        if self.started_at is not None and not _is_aware(self.started_at):
            raise ValueError("started_at must be timezone-aware")
        if self.duration_ms is not None and self.duration_ms < 0:
            raise ValueError("duration_ms must not be negative")
        if self.played_ms is not None and self.played_ms < 0:
            raise ValueError("played_ms must not be negative")
        self.artist_mbids = [str(value) for value in self.artist_mbids if value]
        self.extra = dict(self.extra)


def _row_id_count(row: Listen) -> int:
    total = 0
    for value in (
        row.recording_mbid,
        row.isrc,
        row.tidal_id,
        row.plex_rating_key,
        row.release_mbid,
    ):
        if value and value.strip():
            total += 1
    if row.artist_mbids:
        total += 1
    return total


def _same_owner(listen: ListenInput, user_id: int | None) -> Any:
    if user_id is not None:
        return Listen.user_id == user_id
    if listen.server_account_id is not None:
        return Listen.user_id.is_(None) & (
            Listen.server_account_id == listen.server_account_id
        )
    return Listen.user_id.is_(None) & Listen.server_account_id.is_(None)


def _row_as_input(row: Listen) -> ListenInput:
    return ListenInput(
        user_id=row.user_id,
        server_account_id=row.server_account_id,
        source=row.source,
        client=row.client,
        listened_at=row.listened_at,
        artist_name=row.artist_name,
        track_name=row.track_name,
        started_at=row.started_at,
        duration_ms=row.duration_ms,
        played_ms=row.played_ms,
        release_name=row.release_name,
        recording_mbid=row.recording_mbid,
        artist_mbids=list(row.artist_mbids or []),
        release_mbid=row.release_mbid,
        isrc=row.isrc,
        tidal_id=row.tidal_id,
        plex_rating_key=row.plex_rating_key,
        extra=dict(row.extra or {}),
    )


def _merge_listen(target: Listen, listen: ListenInput, existing_count: int) -> None:
    for attr in (
        "server_account_id",
        "started_at",
        "duration_ms",
        "played_ms",
        "release_name",
        "recording_mbid",
        "release_mbid",
        "isrc",
        "tidal_id",
        "plex_rating_key",
    ):
        new_value = getattr(listen, attr)
        if getattr(target, attr) in (None, "") and new_value is not None and new_value != "":
            setattr(target, attr, new_value)

    merged_artists = list(target.artist_mbids or [])
    for mbid in listen.artist_mbids:
        if mbid not in merged_artists:
            merged_artists.append(mbid)
    target.artist_mbids = merged_artists

    merged_sources = list(target.sources or [])
    if listen.source not in merged_sources:
        merged_sources.append(listen.source)
    target.sources = merged_sources

    merged_extra = dict(target.extra or {})
    for key, value in listen.extra.items():
        if key not in merged_extra:
            merged_extra[key] = value
    target.extra = merged_extra

    if listen.user_id is not None and target.user_id is None:
        target.user_id = listen.user_id

    if rules.id_count(listen) > existing_count:
        target.artist_name = listen.artist_name
        target.track_name = listen.track_name
        target.listened_at = listen.listened_at
        if listen.release_name is not None:
            target.release_name = listen.release_name
        if listen.started_at is not None:
            target.started_at = listen.started_at
        if listen.duration_ms is not None:
            target.duration_ms = listen.duration_ms


def _lock(db: Session, key: int) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('listens'), :owner)"),
        {"owner": key},
    )


def lock_account(db: Session, server_account_id: int) -> None:
    """Take the per-Plex-account advisory lock (re-entrant within a transaction)."""
    _lock(db, -server_account_id)


def lock_owner(
    db: Session,
    user_id: int | None,
    server_account_id: int | None,
) -> None:
    """Take the listen-owner advisory lock: user, or negative account when unattributed."""
    owner_key = user_id if user_id is not None else -(server_account_id or 0)
    _lock(db, owner_key)


def _stored_event_key(event_key: str) -> str:
    if len(event_key) <= MAX_EVENT_KEY_LENGTH:
        return event_key
    return "h:" + hashlib.sha256(event_key.encode("utf-8")).hexdigest()


def _normalize_history(listen: ListenInput, raw_listened_at: datetime) -> None:
    if listen.source != "plex_history":
        return
    start, _end = rules.history_interval(
        raw_listened_at, listen.duration_ms, listen.played_ms
    )
    listen.listened_at = start
    extra = dict(listen.extra)
    extra["viewed_at"] = raw_listened_at.isoformat()
    listen.extra = extra


def _find_candidate(
    db: Session,
    listen: ListenInput,
    user_id: int | None,
    *,
    exclude_sources: set[str],
) -> Listen | None:
    start, end = rules.listen_interval(
        listen.listened_at, listen.duration_ms, listen.played_ms
    )
    candidates = db.scalars(
        select(Listen)
        .where(
            _same_owner(listen, user_id),
            Listen.listened_at >= start - _LISTEN_LOOKBACK,
            Listen.listened_at <= end + _DEDUPE_SKEW,
        )
        .order_by(Listen.listened_at, Listen.id)
    ).all()
    if not candidates:
        return None

    candidate_ids = [row.id for row in candidates]
    taken = set(
        db.scalars(
            select(ListenObservation.listen_id)
            .where(
                ListenObservation.listen_id.in_(candidate_ids),
                ListenObservation.source.in_(sorted(exclude_sources)),
            )
            .distinct()
        ).all()
    )
    valid: list[Listen] = []
    for candidate in candidates:
        if candidate.id in taken:
            continue
        c_start, c_end = rules.listen_interval(
            candidate.listened_at, candidate.duration_ms, candidate.played_ms
        )
        if not rules.intervals_overlap(start, end, c_start, c_end):
            continue
        if not rules.same_recording(listen, _row_as_input(candidate)):
            continue
        valid.append(candidate)
    if not valid:
        return None
    return min(
        valid,
        key=lambda row: (abs(listen.listened_at - row.listened_at), row.id),
    )


def _has_live_observation(db: Session, listen_id: int) -> bool:
    return bool(
        db.scalar(
            select(
                exists().where(
                    ListenObservation.listen_id == listen_id,
                    ListenObservation.source.in_(sorted(RELAY_SOURCES)),
                )
            )
        )
    )


def _enqueue_relays(
    db: Session,
    listen: Listen,
    *,
    min_listened_at: datetime | None = None,
    incoming_source: str | None = None,
) -> None:
    if listen.id is None or listen.user_id is None:
        return
    if min_listened_at is not None and listen.listened_at < min_listened_at:
        return
    if incoming_source is not None:
        if incoming_source not in RELAY_SOURCES:
            return
    elif not _has_live_observation(db, listen.id):
        return
    keys = [f"relay:{target}:{listen.user_id}" for target in RELAY_TARGETS]
    existing = set(db.scalars(select(Link.key).where(Link.key.in_(keys))).all())
    for target in RELAY_TARGETS:
        if f"relay:{target}:{listen.user_id}" not in existing:
            continue
        stmt = (
            pg_insert(RelayOutbox)
            .values(
                listen_id=listen.id,
                user_id=listen.user_id,
                target=target,
                state="pending",
                attempts=0,
            )
            .on_conflict_do_nothing(index_elements=["listen_id", "target"])
        )
        db.execute(stmt)


def _insert_observation(
    db: Session,
    listen_id: int,
    source: str,
    event_key: str,
    observed_at: datetime,
) -> bool:
    stmt = (
        pg_insert(ListenObservation)
        .values(
            listen_id=listen_id,
            source=source,
            event_key=event_key,
            observed_at=observed_at,
        )
        .on_conflict_do_nothing(index_elements=["source", "event_key"])
        .returning(ListenObservation.id)
    )
    return db.execute(stmt).scalar_one_or_none() is not None


def _existing_observation_listen(
    db: Session, source: str, event_key: str
) -> Listen | None:
    listen_id = db.scalar(
        select(ListenObservation.listen_id).where(
            ListenObservation.source == source,
            ListenObservation.event_key == event_key,
        )
    )
    if listen_id is None:
        return None
    return db.get(Listen, listen_id)


def record_listen(db: Session, listen: ListenInput) -> Listen | None:
    """Persist a counted listen, merging overlapping observations of one recording."""
    if not rules.counts(listen.duration_ms, listen.played_ms):
        return None

    raw_listened_at = listen.listened_at
    observed_at = raw_listened_at
    _normalize_history(listen, raw_listened_at)
    event_key = (
        _stored_event_key(listen.event_key)
        if listen.event_key is not None
        else f"auto:{uuid.uuid4().hex}"
    )

    if listen.server_account_id is not None:
        lock_account(db, listen.server_account_id)
        account = db.scalar(
            select(PlexAccount)
            .where(PlexAccount.server_account_id == listen.server_account_id)
            .execution_options(populate_existing=True)
        )
        if account is not None:
            listen.user_id = account.user_id

    user_id = listen.user_id
    lock_owner(db, user_id, listen.server_account_id)

    if listen.event_key is not None:
        existing = _existing_observation_listen(db, listen.source, event_key)
        if existing is not None:
            _merge_listen(existing, listen, _row_id_count(existing))
            db.flush()
            return existing

    candidate = _find_candidate(
        db, listen, user_id, exclude_sources={listen.source}
    )
    if candidate is not None:
        inserted = _insert_observation(
            db, candidate.id, listen.source, event_key, observed_at
        )
        if not inserted:
            existing = _existing_observation_listen(db, listen.source, event_key)
            if existing is not None:
                _merge_listen(existing, listen, _row_id_count(existing))
                db.flush()
                return existing
        _merge_listen(candidate, listen, _row_id_count(candidate))
        db.flush()
        _enqueue_relays(db, candidate, incoming_source=listen.source)
        return candidate

    row = Listen(
        user_id=user_id,
        server_account_id=listen.server_account_id,
        listened_at=listen.listened_at,
        started_at=listen.started_at,
        duration_ms=listen.duration_ms,
        played_ms=listen.played_ms,
        source=listen.source,
        client=listen.client,
        artist_name=listen.artist_name,
        track_name=listen.track_name,
        release_name=listen.release_name,
        recording_mbid=listen.recording_mbid,
        artist_mbids=list(listen.artist_mbids),
        release_mbid=listen.release_mbid,
        isrc=listen.isrc,
        tidal_id=listen.tidal_id,
        plex_rating_key=listen.plex_rating_key,
        match_status="pending",
        sources=[listen.source],
        extra=dict(listen.extra),
    )
    db.add(row)
    db.flush()
    inserted = _insert_observation(db, row.id, listen.source, event_key, observed_at)
    if not inserted:
        existing = _existing_observation_listen(db, listen.source, event_key)
        if existing is not None:
            db.delete(row)
            db.flush()
            _merge_listen(existing, listen, _row_id_count(existing))
            db.flush()
            return existing
    db.flush()
    _enqueue_relays(db, row, incoming_source=listen.source)
    return row


def _merge_attributed_listen(db: Session, target: Listen, source: Listen) -> None:
    _merge_listen(target, _row_as_input(source), _row_id_count(target))
    merged_sources = list(target.sources or [])
    for name in [source.source, *(source.sources or [])]:
        if name not in merged_sources:
            merged_sources.append(name)
    target.sources = merged_sources
    db.execute(
        update(ListenObservation)
        .where(ListenObservation.listen_id == source.id)
        .values(listen_id=target.id)
    )
    db.delete(source)
    db.flush()


def attribute_account(db: Session, server_account_id: int, user_id: int | None) -> int:
    """Map a Plex server account to a user and backfill unattributed rows."""
    lock_account(db, server_account_id)
    if user_id is not None:
        lock_owner(db, user_id, server_account_id)

    account = db.scalar(
        select(PlexAccount).where(PlexAccount.server_account_id == server_account_id)
    )
    if account is None:
        account = PlexAccount(
            server_account_id=server_account_id,
            name=str(server_account_id),
            user_id=user_id,
        )
        db.add(account)
    else:
        account.user_id = user_id

    updated = 0
    cutoff = utcnow() - timedelta(days=ATTRIBUTION_RELAY_DAYS)
    if user_id is not None:
        while True:
            rows = db.scalars(
                select(Listen)
                .where(
                    Listen.server_account_id == server_account_id,
                    Listen.user_id.is_(None),
                )
                .order_by(Listen.listened_at, Listen.id)
                .limit(ATTRIBUTION_BATCH_SIZE)
            ).all()
            if not rows:
                break
            for row in rows:
                source_names = set(
                    db.scalars(
                        select(ListenObservation.source)
                        .where(ListenObservation.listen_id == row.id)
                        .distinct()
                    ).all()
                ) or {row.source}
                candidate = _find_candidate(
                    db,
                    _row_as_input(row),
                    user_id,
                    exclude_sources=source_names,
                )
                if candidate is not None:
                    _merge_attributed_listen(db, candidate, row)
                    _enqueue_relays(db, candidate, min_listened_at=cutoff)
                else:
                    row.user_id = user_id
                    db.flush()
                    _enqueue_relays(db, row, min_listened_at=cutoff)
                updated += 1
            db.flush()

    for playing in db.scalars(
        select(NowPlaying).where(NowPlaying.server_account_id == server_account_id)
    ).all():
        if playing.user_id != user_id:
            playing.user_id = user_id
            updated += 1

    db.flush()
    return updated


__all__ = [
    "CLIENTS",
    "RELAY_SOURCES",
    "RELAY_TARGETS",
    "SOURCES",
    "ListenInput",
    "attribute_account",
    "lock_account",
    "lock_owner",
    "record_listen",
]
