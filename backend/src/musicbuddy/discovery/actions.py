"""Shared discovery feed actions (DIS-06, DIS-07, USR-04, RATE-06)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import delete, literal_column, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from musicbuddy.core import approvals, quota
from musicbuddy.core.config import Settings
from musicbuddy.core.security import utcnow
from musicbuddy.core.settings_store import load as load_settings
from musicbuddy.db.discovery import DiscoveryFeedback, Recommendation
from musicbuddy.db.models import User
from musicbuddy.db.music import Artist
from musicbuddy.discovery.sources import DiscoveryProviders
from musicbuddy.jobs.dispatch import request_job
from musicbuddy.jobs.registry import PRIORITY
from musicbuddy.listening.rules import normalize_text

_NORMALIZED_NAME_SQL = (
    "btrim(regexp_replace(regexp_replace(lower(artists.name), "
    "'[^[:alnum:][:space:]]|_', ' ', 'g'), '[[:space:]]+', ' ', 'g'))"
)


class ArtistIdentityConflict(RuntimeError):
    """The recommendation's MBID and TIDAL id match two different artists."""

    def __init__(self, artist_ids: tuple[int, int]) -> None:
        self.artist_ids = artist_ids
        super().__init__(
            "Artist matches two different library entries: "
            f"{artist_ids[0]}, {artist_ids[1]}"
        )


def _find_artist_by_column(db: Session, column: Any, value: str) -> Artist | None:
    return db.scalar(
        select(Artist).where(column == value).order_by(Artist.id).limit(1)
    )


def _find_artist_by_name(db: Session, normalized: str) -> Artist | None:
    rows = db.scalars(
        select(Artist)
        .where(literal_column(_NORMALIZED_NAME_SQL) == normalized)
        .order_by(Artist.id)
        .limit(2)
    ).all()
    if len(rows) != 1:
        return None
    return rows[0]


def _artist_conflicts(artist: Artist, mbid: str | None, tidal_id: str | None) -> bool:
    if mbid and artist.mbid and artist.mbid != mbid:
        return True
    if tidal_id and artist.tidal_id and artist.tidal_id != tidal_id:
        return True
    return False


def _fill_artist_ids(artist: Artist, mbid: str | None, tidal_id: str | None) -> None:
    if mbid and not artist.mbid:
        artist.mbid = mbid
    if tidal_id and not artist.tidal_id:
        artist.tidal_id = tidal_id


def _lock_artist_resolve(db: Session, key: str) -> None:
    db.execute(
        text(
            "SELECT pg_advisory_xact_lock("
            "hashtext('artist_resolve'), hashtext(:key))"
        ),
        {"key": key},
    )


def _lookup_artist_ids(
    db: Session, mbid: str | None, tidal_id: str | None
) -> tuple[Artist | None, Artist | None]:
    mbid_artist = (
        _find_artist_by_column(db, Artist.mbid, mbid) if mbid else None
    )
    tidal_artist = (
        _find_artist_by_column(db, Artist.tidal_id, tidal_id)
        if tidal_id
        else None
    )
    return mbid_artist, tidal_artist


def _apply_artist_ids(
    db: Session,
    user: User,
    artist: Artist,
    mbid: str | None,
    tidal_id: str | None,
) -> None:
    if tidal_id and not artist.tidal_id:
        # Lock and re-read just the identity so a manual link committed after
        # lookup is not overwritten by _fill_artist_ids.
        db.refresh(artist, attribute_names=["tidal_id"], with_for_update=True)
    _fill_artist_ids(artist, mbid, tidal_id)
    if artist.owner_id is None:
        artist.owner_id = int(user.id)
    db.flush()


def _ensure_distinct_identity_rows(
    mbid_artist: Artist | None, tidal_artist: Artist | None
) -> None:
    if (
        mbid_artist is not None
        and tidal_artist is not None
        and int(mbid_artist.id) != int(tidal_artist.id)
    ):
        raise ArtistIdentityConflict(
            (int(mbid_artist.id), int(tidal_artist.id))
        )


def _resolve_tidal_id(rec: Recommendation, providers: DiscoveryProviders) -> str | None:
    if rec.tidal_id:
        return rec.tidal_id
    if providers.catalog is None:
        return None
    return providers.catalog.resolve_artist(rec.name, rec.artist_mbid)


def _find_or_create_artist(
    db: Session,
    user: User,
    rec: Recommendation,
    providers: DiscoveryProviders,
) -> Artist:
    tidal_id = _resolve_tidal_id(rec, providers)
    name = rec.name.strip() or rec.artist_key
    mbid = rec.artist_mbid.strip() if rec.artist_mbid else None
    normalized = normalize_text(name)
    lock_keys: set[str] = set()
    if mbid:
        lock_keys.add(f"mbid:{mbid}")
    if tidal_id:
        lock_keys.add(f"tidal:{tidal_id}")
    name_key = normalized or name.casefold()
    if name_key:
        lock_keys.add(f"name:{name_key}")
    for key in sorted(lock_keys):
        _lock_artist_resolve(db, key)

    mbid_artist, tidal_artist = _lookup_artist_ids(db, mbid, tidal_id)
    _ensure_distinct_identity_rows(mbid_artist, tidal_artist)
    artist: Artist | None = mbid_artist or tidal_artist
    if artist is None and normalized:
        candidate = _find_artist_by_name(db, normalized)
        if candidate is not None and not _artist_conflicts(candidate, mbid, tidal_id):
            artist = candidate

    if artist is None:
        artist = Artist(
            name=name[:255],
            mbid=mbid,
            tidal_id=tidal_id,
            monitored=False,
            policy="all",
            owner_id=int(user.id),
            extra={},
        )
        try:
            with db.begin_nested():
                db.add(artist)
                db.flush()
        except IntegrityError:
            db.expire_all()
            mbid_artist, tidal_artist = _lookup_artist_ids(db, mbid, tidal_id)
            _ensure_distinct_identity_rows(mbid_artist, tidal_artist)
            existing = mbid_artist or tidal_artist
            if existing is None:
                raise
            artist = existing
            _apply_artist_ids(db, user, artist, mbid, tidal_id)
        return artist

    _apply_artist_ids(db, user, artist, mbid, tidal_id)
    return artist


def add_and_monitor(
    db: Session,
    settings: Settings,
    user: User,
    rec: Recommendation,
    providers: DiscoveryProviders,
) -> dict[str, Any]:
    """Add an artist and send it through the normal monitor activation path."""
    del settings
    artist = _find_or_create_artist(db, user, rec, providers)
    status, _identifier = approvals.request_activation(db, user, artist)
    db.flush()
    return {
        "status": "monitoring" if status == "monitored" else status,
        "artist_id": int(artist.id),
    }


def grab_album(
    db: Session,
    settings: Settings,
    user: User,
    rec: Recommendation,
    providers: DiscoveryProviders,
    *,
    auto: bool = False,
) -> dict[str, Any]:
    """Grab one artist's most popular album through the manual download path."""
    del settings
    artist = _find_or_create_artist(db, user, rec, providers)
    artist_id = int(artist.id)
    album: dict[str, Any] | None = None
    if providers.catalog is not None and artist.tidal_id:
        album = providers.catalog.top_album(artist.tidal_id)
    if not album:
        return {"status": "no_album", "artist_id": artist_id, "job_id": None}
    album_tidal_id = str(album.get("tidal_id") or "").strip()
    if not album_tidal_id:
        return {"status": "no_album", "artist_id": artist_id, "job_id": None}

    quota.check_bytes(db, user)
    priority = PRIORITY["discovery"] if auto else PRIORITY["manual"]
    needs_approval = user.role != "admin" and bool(user.needs_approval)
    job, _created = request_job(
        db,
        "download",
        {"tidal_id": album_tidal_id},
        owner_id=int(user.id),
        priority=priority,
        needs_approval=needs_approval,
    )
    status = "pending_approval" if job.status == "pending_approval" else "queued"
    db.flush()
    return {
        "status": status,
        "artist_id": artist_id,
        "job_id": int(job.id),
    }


def _feedback_row(
    db: Session,
    user: User,
    rec: Recommendation,
) -> DiscoveryFeedback:
    row = db.scalar(
        select(DiscoveryFeedback).where(
            DiscoveryFeedback.user_id == user.id,
            DiscoveryFeedback.artist_key == rec.artist_key,
        )
    )
    if row is None:
        row = DiscoveryFeedback(
            user_id=int(user.id),
            artist_key=rec.artist_key,
            artist_mbid=rec.artist_mbid,
            name=rec.name,
            kind="dismissed",
            until=None,
        )
        db.add(row)
    else:
        row.artist_mbid = rec.artist_mbid
        row.name = rec.name
    return row


def dismiss(db: Session, user: User, rec: Recommendation) -> None:
    """Mark an artist as not interested for this person."""
    row = _feedback_row(db, user, rec)
    row.kind = "dismissed"
    row.until = None
    db.flush()


def snooze(
    db: Session,
    user: User,
    rec: Recommendation,
    days: int | None = None,
) -> None:
    """Hide an artist for this person for the given number of days."""
    if days is None:
        days = load_settings(db).discovery.snooze_days
    row = _feedback_row(db, user, rec)
    row.kind = "snoozed"
    row.until = utcnow() + timedelta(days=max(0, int(days)))
    db.flush()


def undo_feedback(db: Session, user: User, artist_key: str) -> None:
    """Remove dismissed or snoozed feedback for an artist."""
    db.execute(
        delete(DiscoveryFeedback).where(
            DiscoveryFeedback.user_id == user.id,
            DiscoveryFeedback.artist_key == artist_key,
        )
    )
    db.flush()


__all__ = [
    "ArtistIdentityConflict",
    "add_and_monitor",
    "dismiss",
    "grab_album",
    "snooze",
    "undo_feedback",
]
