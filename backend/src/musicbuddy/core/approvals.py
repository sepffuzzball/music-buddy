"""Single service for artist activation, approvals and quota charges (USR-04, USR-05)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from musicbuddy.core import quota
from musicbuddy.core.security import utcnow
from musicbuddy.db.models import User
from musicbuddy.db.music import Artist, Job
from musicbuddy.jobs.dispatch import enqueue
from musicbuddy.jobs.registry import PRIORITY

PENDING_APPROVAL = "pending_approval"
MONITOR_ARTIST_KIND = "monitor_artist"
DOWNLOAD_KIND = "download"


class NotPendingApproval(Exception):
    """Raised when an approval job is no longer awaiting a decision."""


class ArtistConflict(Exception):
    """Raised when deferred artist changes can no longer be applied."""


def lock_artist_identity(db: Session, name: str, tidal_id: str) -> None:
    """Serialize artist additions by normalized name, then TIDAL id."""
    db.execute(
        text(
            "SELECT pg_advisory_xact_lock("
            "hashtext('artist_add'), hashtext(lower(:name)))"
        ),
        {"name": name.strip()},
    )
    db.execute(
        text(
            "SELECT pg_advisory_xact_lock("
            "hashtext('artist_add_tidal'), hashtext(:tidal_id))"
        ),
        {"tidal_id": tidal_id},
    )


def is_artist_tidal_unique_violation(exc: IntegrityError) -> bool:
    original = getattr(exc, "orig", None)
    sqlstate = getattr(original, "sqlstate", None)
    if sqlstate is None:
        sqlstate = getattr(original, "pgcode", None)
    if sqlstate != "23505":
        return False
    diag = getattr(original, "diag", None)
    return getattr(diag, "constraint_name", None) == "uq_artists_tidal_id"


def _payload_artist_id(payload: object) -> int | None:
    if not isinstance(payload, dict):
        return None
    raw = payload.get("artist_id")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return None


def _set_monitored_at(artist: Artist, now: datetime) -> None:
    extra: dict[str, Any] = dict(artist.extra) if isinstance(artist.extra, dict) else {}
    extra["monitored_at"] = now.isoformat()
    artist.extra = extra


def _queue_sync(db: Session, user_id: int, artist_id: int) -> Job:
    return enqueue(
        db,
        "discography_sync",
        user_id,
        {"artist_id": artist_id},
        priority=PRIORITY["backfill"],
    )


def _pending_activation_job(
    db: Session,
    user_id: int,
    artist_id: int,
    details: dict[str, Any] | None = None,
) -> Job:
    payload = {"artist_id": artist_id}
    existing = db.scalar(
        select(Job)
        .where(
            Job.kind == MONITOR_ARTIST_KIND,
            Job.user_id == user_id,
            Job.status == PENDING_APPROVAL,
            Job.payload == payload,
        )
        .order_by(Job.id.asc())
        .limit(1)
    )
    if existing is not None:
        if details is not None:
            extra = dict(existing.extra) if isinstance(existing.extra, dict) else {}
            extra["artist_add"] = dict(details)
            existing.extra = extra
        return existing
    extra = {"artist_add": dict(details)} if details is not None else {}
    job = Job(
        kind=MONITOR_ARTIST_KIND,
        user_id=user_id,
        status=PENDING_APPROVAL,
        priority=PRIORITY["manual"],
        payload=dict(payload),
        extra=extra,
        progress=0,
        attempts=0,
        next_run=utcnow(),
    )
    db.add(job)
    db.flush()
    return job


def _lock_artist(db: Session, artist_id: int) -> Artist | None:
    return db.execute(
        select(Artist)
        .where(Artist.id == artist_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _lock_job(db: Session, job_id: int) -> Job | None:
    return db.execute(
        select(Job)
        .where(Job.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _lock_pending_job(db: Session, job_id: int) -> Job:
    job = _lock_job(db, job_id)
    if job is None:
        raise LookupError("Approval not found")
    if job.status != PENDING_APPROVAL:
        raise NotPendingApproval("Not pending approval")
    return job


def _pending_artist_add(job: Job) -> dict[str, Any] | None:
    extra = job.extra if isinstance(job.extra, dict) else {}
    raw = extra.get("artist_add")
    return raw if isinstance(raw, dict) else None


def _apply_pending_artist_add(
    db: Session, artist: Artist, details: dict[str, Any]
) -> None:
    raw_tidal_id = details.get("tidal_id")
    if not isinstance(raw_tidal_id, str) or not raw_tidal_id.strip():
        return
    tidal_id = raw_tidal_id.strip()
    if artist.tidal_id is not None and artist.tidal_id != tidal_id:
        raise ArtistConflict("Artist is already linked to a different TIDAL artist")
    if artist.tidal_id is None:
        other = db.scalar(
            select(Artist)
            .where(Artist.tidal_id == tidal_id, Artist.id != artist.id)
            .limit(1)
        )
        if other is not None:
            raise ArtistConflict("Artist is already linked to a different TIDAL artist")
        try:
            with db.begin_nested():
                artist.tidal_id = tidal_id
                db.flush()
        except IntegrityError as exc:
            db.expire_all()
            raise ArtistConflict(
                "Artist is already linked to a different TIDAL artist"
            ) from exc
    if not bool(artist.monitored):
        raw_policy = details.get("policy")
        if isinstance(raw_policy, str) and raw_policy:
            artist.policy = raw_policy
        raw_types = details.get("release_types")
        if isinstance(raw_types, list):
            deduped: list[str] = []
            for item in raw_types:
                if isinstance(item, str) and item not in deduped:
                    deduped.append(item)
            artist.release_types = deduped


def request_activation(
    db: Session,
    user: User,
    artist: Artist,
    pending_details: dict[str, Any] | None = None,
    *,
    queue_sync: bool = True,
) -> tuple[str, int]:
    """Monitor an artist now or queue a pending approval for a member."""
    db.flush()
    artist_id = int(artist.id)
    quota.lock_user(db, int(user.id))
    locked_artist = _lock_artist(db, artist_id)
    if locked_artist is not None:
        artist = locked_artist

    if user.role == "admin":
        if not bool(artist.monitored):
            artist.monitored = True
            _set_monitored_at(artist, utcnow())
        if queue_sync:
            _queue_sync(db, int(user.id), artist_id)
        db.flush()
        return ("monitored", artist_id)

    if bool(artist.monitored):
        return ("monitored", artist_id)

    if bool(user.needs_approval):
        job = _pending_activation_job(db, int(user.id), artist_id, pending_details)
        return (PENDING_APPROVAL, int(job.id))

    quota.reserve_activation(db, user, artist_id)
    artist.monitored = True
    _set_monitored_at(artist, utcnow())
    if queue_sync:
        _queue_sync(db, int(user.id), artist_id)
    db.flush()
    return ("monitored", artist_id)


def _requester(db: Session, admin: User, job: Job) -> User:
    if job.user_id is None:
        return admin
    requester = db.get(User, int(job.user_id))
    return requester if requester is not None else admin


def approve(db: Session, admin: User, job: Job) -> None:
    """Approve a pending job, locking user -> artist -> job."""
    kind = str(job.kind or "").strip().lower()
    requester = _requester(db, admin, job)
    now = utcnow()
    job_id = int(job.id)

    quota.lock_user(db, int(requester.id))

    if kind == DOWNLOAD_KIND:
        quota.check_bytes(db, requester)
        locked_job = _lock_pending_job(db, job_id)
        locked_job.status = "queued"
        locked_job.finished_at = None
        locked_job.error = None
        locked_job.claim_token = None
        locked_job.next_run = now
    elif kind == MONITOR_ARTIST_KIND:
        artist_id = _payload_artist_id(job.payload)
        if artist_id is None:
            raise LookupError("Artist not found")
        details = _pending_artist_add(job)
        if details is not None:
            raw_name = details.get("name")
            raw_tidal_id = details.get("tidal_id")
            if isinstance(raw_tidal_id, str) and raw_tidal_id.strip():
                lock_artist_identity(
                    db,
                    raw_name if isinstance(raw_name, str) else "",
                    raw_tidal_id.strip(),
                )
        artist = _lock_artist(db, artist_id)
        if artist is None:
            raise LookupError("Artist not found")
        locked_job = _lock_pending_job(db, job_id)
        if details is not None:
            _apply_pending_artist_add(db, artist, details)
        if not bool(artist.monitored):
            quota.reserve_activation(db, requester, int(artist.id))
            artist.monitored = True
            _set_monitored_at(artist, now)
            _queue_sync(db, int(requester.id), int(artist.id))
        locked_job.status = "done"
        locked_job.progress = 100
        locked_job.finished_at = now
        locked_job.error = None
        locked_job.claim_token = None
    else:
        locked_job = _lock_pending_job(db, job_id)
        locked_job.status = "queued"
        locked_job.finished_at = None
        locked_job.error = None
        locked_job.claim_token = None
        locked_job.next_run = now

    db.flush()


def reject(db: Session, admin: User, job: Job) -> None:
    """Reject a pending approval as a terminal transition, rechecking state under lock."""
    kind = str(job.kind or "").strip().lower()
    requester = _requester(db, admin, job)
    job_id = int(job.id)
    quota.lock_user(db, int(requester.id))
    if kind == MONITOR_ARTIST_KIND:
        artist_id = _payload_artist_id(job.payload)
        if artist_id is not None:
            _lock_artist(db, artist_id)
    locked_job = _lock_pending_job(db, job_id)
    locked_job.status = "rejected"
    locked_job.finished_at = utcnow()
    locked_job.claim_token = None
    db.flush()


__all__ = [
    "ArtistConflict",
    "NotPendingApproval",
    "approve",
    "is_artist_tidal_unique_violation",
    "lock_artist_identity",
    "reject",
    "request_activation",
]
