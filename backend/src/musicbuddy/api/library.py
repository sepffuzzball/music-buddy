"""Secure library, review, download request and job API routes."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from musicbuddy.api import access, import_review, tidal
from musicbuddy.api.auth import verify_mutation
from musicbuddy.api.monitor import MonitorPolicy, ReleaseType
from musicbuddy.core import approvals, quota
from musicbuddy.core.artwork import album_cover_url, load_local_art
from musicbuddy.core.security import utcnow
from musicbuddy.db.models import User
from musicbuddy.db.music import REVIEW_THRESHOLD, Album, Artist, Job, JobRun, Track
from musicbuddy.jobs.dispatch import enqueue, request_job
from musicbuddy.jobs.registry import PRIORITY

router = APIRouter()

MAX_LIBRARY_LIMIT = 200
MAX_TIDAL_ID_LENGTH = 32
MAX_JOB_ERROR_LENGTH = 500

QUEUED_STATUSES = frozenset({"queued", "pending", "todo"})
RUNNING_STATUSES = frozenset({"running", "active", "in_progress", "doing"})
PAUSED_STATUSES = frozenset({"paused"})
FAILED_STATUSES = frozenset({"failed", "error"})
CANCELLED_STATUSES = frozenset({"cancelled", "canceled", "aborted"})
DONE_STATUSES = frozenset({"done", "completed", "succeeded"})
TERMINAL_STATUSES = FAILED_STATUSES | CANCELLED_STATUSES | DONE_STATUSES
IMPORT_RETRY_DETAIL = "Upload the file again to retry this import."
RESYNC_RETRY_DETAIL = "Start a new re-sync from the artist page"


class IdOut(BaseModel):
    id: int


class CreatedOut(BaseModel):
    id: int
    status: str


class ArtistOut(BaseModel):
    id: int
    name: str
    tidal_id: str | None
    monitored: bool
    policy: str


class AlbumOut(BaseModel):
    id: int
    title: str
    artist: str
    artist_id: int
    tidal_id: str | None
    cover: str | None
    date: str | None
    kind: str
    status: str
    tracks: int
    quality: str


class ReviewOut(BaseModel):
    id: int
    title: str
    artist: str
    album: str
    confidence: float


class LibraryOut(BaseModel):
    artists: list[ArtistOut]
    albums: list[AlbumOut]
    review: list[ReviewOut]
    review_total: int
    total: int


class JobOut(BaseModel):
    id: int
    kind: str
    title: str
    status: str
    progress: int
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    attempts: int
    priority: int
    warnings: list[str]


class JobsOut(BaseModel):
    jobs: list[JobOut]
    downloads_enabled: bool
    total: int
    kinds: list[str]


class JobRunOut(BaseModel):
    attempt: int
    status: str
    error: str | None
    started_at: datetime
    finished_at: datetime | None


class JobRunsOut(BaseModel):
    items: list[JobRunOut]


class ArtistIn(BaseModel):
    tidal_id: str = Field(min_length=1, max_length=MAX_TIDAL_ID_LENGTH, pattern=r"^\d+$")
    name: str = Field(min_length=1, max_length=255)
    policy: MonitorPolicy | None = None
    release_types: list[ReleaseType] | None = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Name is required")
        return stripped


class ReviewIn(BaseModel):
    mbid: UUID


class ReviewFileOut(BaseModel):
    path: str
    version: str


class RecycleIn(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    version: str = Field(min_length=1, max_length=128)


class DownloadIn(BaseModel):
    tidal_id: str = Field(min_length=1, max_length=MAX_TIDAL_ID_LENGTH, pattern=r"^\d+$")


JobAction = Literal["pause", "resume", "retry", "cancel"]


def _contains(column: Any, term: str) -> ColumnElement[bool]:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    condition: ColumnElement[bool] = column.ilike(f"%{escaped}%", escape="\\")
    return condition


def _search_term(q: str | None) -> str | None:
    if q is None:
        return None
    term = q.strip()
    return term or None


def _id_text(value: object) -> str | None:
    if value is None:
        return None
    return str(value)


def _date_text(value: date | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _album_quality(album: Album) -> str:
    extra = album.extra
    if isinstance(extra, dict):
        quality = extra.get("quality")
        if isinstance(quality, str):
            stripped = quality.strip()
            if stripped:
                return stripped
    return "unknown"


def album_out(album: Album, artist_name: str, track_count: int) -> AlbumOut:
    return AlbumOut(
        id=album.id,
        title=album.title,
        artist=artist_name,
        artist_id=album.artist_id,
        tidal_id=_id_text(album.tidal_id),
        cover=album_cover_url(album),
        date=_date_text(album.release_date),
        kind=album.kind,
        status=album.status,
        tracks=track_count,
        quality=_album_quality(album),
    )


def _payload_tidal_id(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    raw = payload.get("tidal_id")
    if not isinstance(raw, str):
        return None
    if not raw or len(raw) > MAX_TIDAL_ID_LENGTH or not raw.isdigit():
        return None
    return raw


def _normalize_status(status: object) -> str:
    return str(status or "").strip().lower()


def _invalid_job_state_detail(status: str) -> str:
    if status == "rejected":
        return "An admin rejected this request."
    if status == "pending_approval":
        return "This request is waiting for admin approval."
    return "Invalid job state"


def _public_error(error: str | None) -> str | None:
    if error is None:
        return None
    text = " ".join(error.split())
    if not text:
        return None
    return text[:MAX_JOB_ERROR_LENGTH]


def _generic_job_title(kind: str) -> str:
    label = kind.replace("_", " ").strip()
    if not label:
        return "Job"
    return label[:1].upper() + label[1:]


@router.get("/api/library", response_model=LibraryOut)
def get_library(
    q: str | None = None,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1),
    db: Session = Depends(access.database),
    _current: User = Depends(access.user),
) -> LibraryOut:
    term = _search_term(q)
    page_limit = min(limit, MAX_LIBRARY_LIMIT)

    artist_stmt = select(Artist)
    if term is not None:
        artist_stmt = artist_stmt.where(_contains(Artist.name, term))
    artist_stmt = artist_stmt.order_by(func.lower(Artist.name), Artist.id).offset(offset).limit(
        page_limit
    )
    artists = db.scalars(artist_stmt).all()

    album_conditions: list[ColumnElement[bool]] = []
    if term is not None:
        album_conditions.append(
            or_(_contains(Album.title, term), _contains(Artist.name, term))
        )
    total_raw = db.scalar(
        select(func.count(Album.id))
        .join(Artist, Album.artist_id == Artist.id)
        .where(*album_conditions)
    )
    total = int(total_raw or 0)

    album_stmt = (
        select(Album, Artist.name)
        .join(Artist, Album.artist_id == Artist.id)
        .where(*album_conditions)
        .order_by(func.lower(Album.title), Album.id)
        .offset(offset)
        .limit(page_limit)
    )
    album_rows = db.execute(album_stmt).all()
    album_ids = [album.id for album, _artist_name in album_rows]
    track_counts: dict[int, int] = {}
    if album_ids:
        count_rows = db.execute(
            select(Track.album_id, func.count(Track.id))
            .where(Track.album_id.in_(album_ids))
            .group_by(Track.album_id)
        ).all()
        track_counts = {int(album_id): int(count) for album_id, count in count_rows}

    album_items = [
        album_out(album, artist_name, track_counts.get(album.id, 0))
        for album, artist_name in album_rows
    ]

    review_conditions: list[ColumnElement[bool]] = [
        Track.confidence < REVIEW_THRESHOLD,
        import_review.visible_review_condition(),
    ]
    if term is not None:
        review_conditions.append(
            or_(
                _contains(Track.title, term),
                _contains(Album.title, term),
                _contains(Artist.name, term),
            )
        )
    review_total_raw = db.scalar(
        select(func.count(Track.id))
        .join(Album, Track.album_id == Album.id)
        .join(Artist, Album.artist_id == Artist.id)
        .where(*review_conditions)
    )
    review_total = int(review_total_raw or 0)

    review_rows = db.execute(
        select(Track, Album.title, Artist.name)
        .join(Album, Track.album_id == Album.id)
        .join(Artist, Album.artist_id == Artist.id)
        .where(*review_conditions)
        .order_by(Track.confidence, Track.id)
        .offset(offset)
        .limit(page_limit)
    ).all()

    return LibraryOut(
        artists=[
            ArtistOut(
                id=artist.id,
                name=artist.name,
                tidal_id=_id_text(artist.tidal_id),
                monitored=bool(artist.monitored),
                policy=artist.policy,
            )
            for artist in artists
        ],
        albums=album_items,
        review=[
            ReviewOut(
                id=track.id,
                title=track.title,
                artist=artist_name,
                album=album_title,
                confidence=float(track.confidence),
            )
            for track, album_title, artist_name in review_rows
        ],
        review_total=review_total,
        total=total,
    )


@router.get("/api/library/albums/{album_id}/cover")
def get_album_cover(
    album_id: int,
    request: Request,
    db: Session = Depends(access.database),
    _current: User = Depends(access.user),
) -> Response:
    album = db.get(Album, album_id)
    if album is None:
        raise HTTPException(status_code=404, detail="Album not found")
    extra = album.extra if isinstance(album.extra, dict) else {}
    local_art = extra.get("local_art")
    if not isinstance(local_art, dict) or not local_art:
        raise HTTPException(status_code=404, detail="Cover not found")
    library_root = Path(request.app.state.settings.library_path)
    loaded = load_local_art(library_root, album, local_art)
    if loaded is None:
        raise HTTPException(status_code=404, detail="Cover not found")
    data, content_type = loaded
    etag = f'"{hashlib.sha1(data).hexdigest()}"'
    headers = {
        "Cache-Control": "private, max-age=86400",
        "ETag": etag,
        "X-Content-Type-Options": "nosniff",
    }
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return Response(content=data, media_type=content_type, headers=headers)


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    for raw in header.split(","):
        candidate = raw.strip()
        if candidate == "*":
            return True
        if candidate.removeprefix("W/") == etag:
            return True
    return False


@router.post(
    "/api/library/import",
    response_model=IdOut,
    dependencies=[Depends(verify_mutation)],
)
def start_library_import(
    db: Session = Depends(access.database),
    current: User = Depends(access.admin),
) -> IdOut:
    job = enqueue(db, "import", current.id, {})
    db.flush()
    return IdOut(id=int(job.id))


@router.patch(
    "/api/library/review/{track_id}",
    response_model=IdOut,
    dependencies=[Depends(verify_mutation)],
)
def resolve_review(
    track_id: int,
    payload: ReviewIn,
    db: Session = Depends(access.database),
    _current: User = Depends(access.admin),
) -> IdOut:
    try:
        track = import_review.lock_review_track(db, track_id)
        import_review.ensure_review_eligible(track)
        import_review.apply_manual_match(track, str(payload.mbid))
    except import_review.ReviewTrackMissing as exc:
        raise HTTPException(
            status_code=404, detail=import_review.TRACK_NOT_FOUND_DETAIL
        ) from exc
    except import_review.ReviewConflict as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    return IdOut(id=track.id)


@router.post(
    "/api/library/review/{track_id}/ignore",
    response_model=IdOut,
    dependencies=[Depends(verify_mutation)],
)
def ignore_review(
    track_id: int,
    db: Session = Depends(access.database),
    _current: User = Depends(access.admin),
) -> IdOut:
    try:
        track = import_review.lock_review_track(db, track_id)
        import_review.ensure_review_eligible(track)
        import_review.apply_ignore(track)
    except import_review.ReviewTrackMissing as exc:
        raise HTTPException(
            status_code=404, detail=import_review.TRACK_NOT_FOUND_DETAIL
        ) from exc
    except import_review.ReviewConflict as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    return IdOut(id=track.id)


@router.get("/api/library/review/{track_id}/file", response_model=ReviewFileOut)
def get_review_file(
    track_id: int,
    request: Request,
    response: Response,
    db: Session = Depends(access.database),
    _current: User = Depends(access.admin),
) -> ReviewFileOut:
    try:
        track = import_review.load_review_track(db, track_id)
        import_review.ensure_review_eligible(track)
        path, version = import_review.preview_review_file(
            Path(request.app.state.settings.library_path), track
        )
    except import_review.ReviewTrackMissing as exc:
        raise HTTPException(
            status_code=404, detail=import_review.TRACK_NOT_FOUND_DETAIL
        ) from exc
    except import_review.ReviewConflict as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    response.headers["Cache-Control"] = "no-store"
    return ReviewFileOut(path=path, version=version)


@router.post(
    "/api/library/review/{track_id}/recycle",
    response_model=IdOut,
    dependencies=[Depends(verify_mutation)],
)
def recycle_review_file(
    track_id: int,
    payload: RecycleIn,
    request: Request,
    db: Session = Depends(access.database),
    current: User = Depends(access.admin),
) -> IdOut:
    try:
        track = import_review.lock_review_track(db, track_id)
        import_review.ensure_review_eligible(track)
        recycled_id = import_review.recycle_review_track(
            db,
            Path(request.app.state.settings.library_path),
            track,
            payload.path,
            payload.version,
            resolved_by=int(current.id),
        )
    except import_review.ReviewTrackMissing as exc:
        raise HTTPException(
            status_code=404, detail=import_review.TRACK_NOT_FOUND_DETAIL
        ) from exc
    except import_review.ReviewConflict as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    return IdOut(id=recycled_id)


def _canonical_artist_name(
    request: Request, db: Session, tidal_id: str
) -> str:
    settings = request.app.state.settings
    provider = tidal._source_provider(
        request, db, settings, max_wait=tidal.WEB_SOURCE_MAX_WAIT_SECONDS
    )
    details = tidal._provider_operation(lambda: provider.artist_details(tidal_id))
    if details is None:
        raise HTTPException(status_code=404, detail="Artist not found")
    if not isinstance(details, Mapping):
        raise HTTPException(status_code=502, detail="TIDAL is unavailable")
    raw_name = details.get("name")
    name = str(raw_name).strip() if raw_name is not None else ""
    if not name:
        raise HTTPException(status_code=502, detail="TIDAL is unavailable")
    return name


def _dedupe_release_types(values: Sequence[str]) -> list[str]:
    deduped: list[str] = []
    for item in values:
        if item not in deduped:
            deduped.append(item)
    return deduped


@router.post(
    "/api/library/artists",
    response_model=CreatedOut,
    dependencies=[Depends(verify_mutation)],
)
def add_artist(
    payload: ArtistIn,
    request: Request,
    response: Response,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> CreatedOut:
    canonical_name = _canonical_artist_name(request, db, payload.tidal_id)
    if current.role != "admin":
        quota.lock_user(db, int(current.id))
    approvals.lock_artist_identity(db, canonical_name, payload.tidal_id)

    existing = db.execute(
        select(Artist)
        .where(Artist.tidal_id == payload.tidal_id)
        .order_by(Artist.id)
        .limit(1)
        .with_for_update()
    ).scalar_one_or_none()
    target_existed = existing is not None
    if existing is not None:
        artist = existing
    else:
        same_name = db.scalars(
            select(Artist)
            .where(
                Artist.tidal_id.is_(None),
                func.lower(func.trim(Artist.name)) == canonical_name.lower(),
            )
            .order_by(Artist.id)
            .with_for_update()
        ).all()
        if len(same_name) == 1:
            artist = same_name[0]
            target_existed = True
        elif len(same_name) > 1:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Several library artists are named {canonical_name}. "
                    "An admin can use Match on TIDAL on the correct row in "
                    "Library > Artists."
                ),
            )
        else:
            artist = Artist(
                name=canonical_name,
                tidal_id=payload.tidal_id,
                monitored=False,
                policy=payload.policy if payload.policy is not None else "all",
                owner_id=current.id,
                extra={},
            )
            if payload.release_types is not None:
                artist.release_types = _dedupe_release_types(payload.release_types)
            try:
                with db.begin_nested():
                    db.add(artist)
                    db.flush()
            except IntegrityError:
                db.expire_all()
                raced = db.execute(
                    select(Artist)
                    .where(Artist.tidal_id == payload.tidal_id)
                    .order_by(Artist.id)
                    .limit(1)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                ).scalar_one_or_none()
                if raced is None:
                    raise
                artist = raced
                target_existed = True
            else:
                target_existed = False

    pending_member = current.role != "admin" and bool(current.needs_approval)
    pending_details: dict[str, Any] | None = None
    if pending_member and target_existed and not bool(artist.monitored):
        pending_details = {
            "link_artist_id": int(artist.id),
            "tidal_id": payload.tidal_id,
            "name": canonical_name,
            "policy": payload.policy,
            "release_types": (
                _dedupe_release_types(payload.release_types)
                if payload.release_types is not None
                else None
            ),
        }
    else:
        if artist.tidal_id is None:
            try:
                with db.begin_nested():
                    artist.tidal_id = payload.tidal_id
                    db.flush()
            except IntegrityError:
                db.expire_all()
                raced = db.execute(
                    select(Artist)
                    .where(Artist.tidal_id == payload.tidal_id)
                    .order_by(Artist.id)
                    .limit(1)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                ).scalar_one_or_none()
                if raced is None:
                    raise
                artist = raced
        if not bool(artist.monitored):
            if payload.policy is not None:
                artist.policy = payload.policy
            if payload.release_types is not None:
                artist.release_types = _dedupe_release_types(payload.release_types)
        if pending_member and not bool(artist.monitored):
            pending_details = {
                "link_artist_id": (
                    int(artist.id) if target_existed else None
                ),
                "tidal_id": payload.tidal_id,
                "name": canonical_name,
                "policy": payload.policy,
                "release_types": (
                    _dedupe_release_types(payload.release_types)
                    if payload.release_types is not None
                    else None
                ),
            }

    try:
        status, identifier = approvals.request_activation(
            db, current, artist, pending_details
        )
    except quota.QuotaExceeded as exc:
        raise HTTPException(
            status_code=429, detail="Weekly artist quota reached"
        ) from exc

    if status == "pending_approval":
        response.status_code = 202
    return CreatedOut(id=identifier, status=status)


@router.post(
    "/api/downloads",
    response_model=CreatedOut,
    dependencies=[Depends(verify_mutation)],
)
def request_download(
    payload: DownloadIn,
    request: Request,
    response: Response,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> CreatedOut:
    settings = request.app.state.settings
    if not settings.downloads_enabled:
        raise HTTPException(status_code=409, detail="Downloads are not enabled")

    try:
        quota.check_bytes(db, current)
    except quota.QuotaExceeded as exc:
        raise HTTPException(
            status_code=429, detail="Weekly download quota reached"
        ) from exc

    needs_approval = current.role != "admin" and bool(current.needs_approval)
    job, _created = request_job(
        db,
        "download",
        {"tidal_id": payload.tidal_id},
        owner_id=int(current.id),
        priority=PRIORITY["manual"],
        needs_approval=needs_approval,
    )
    status = "pending_approval" if job.status == "pending_approval" else "queued"
    if status == "pending_approval":
        response.status_code = 202
    db.flush()
    return CreatedOut(id=int(job.id), status=status)


@router.get("/api/jobs", response_model=JobsOut)
def list_jobs(
    request: Request,
    kind: str | None = Query(default=None, min_length=1, max_length=64, pattern=r"\S"),
    limit: int | None = Query(default=None, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> JobsOut:
    visibility_conditions: list[ColumnElement[bool]] = []
    if current.role != "admin":
        visibility_conditions.append(Job.user_id == current.id)

    kinds = sorted(
        str(job_kind)
        for job_kind in db.scalars(
            select(Job.kind)
            .where(*visibility_conditions)
            .distinct()
            .order_by(Job.kind)
        ).all()
    )

    filter_conditions = list(visibility_conditions)
    if kind is not None:
        filter_conditions.append(Job.kind == kind)

    total_raw = db.scalar(select(func.count(Job.id)).where(*filter_conditions))
    total = int(total_raw or 0)

    stmt = (
        select(Job)
        .where(*filter_conditions)
        .order_by(Job.created_at.desc(), Job.id.desc())
        .offset(offset)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    jobs = db.scalars(stmt).all()

    tidal_ids: set[str] = set()
    for job in jobs:
        if job.kind == "download":
            tidal_id = _payload_tidal_id(job.payload)
            if tidal_id is not None:
                tidal_ids.add(tidal_id)

    album_titles: dict[str, str] = {}
    if tidal_ids:
        rows = db.execute(
            select(Album.tidal_id, Album.title)
            .where(Album.tidal_id.in_(tidal_ids))
            .order_by(Album.id)
        ).all()
        for album_tidal_id, title in rows:
            if album_tidal_id is not None:
                album_titles.setdefault(str(album_tidal_id), title)

    job_items: list[JobOut] = []
    for job in jobs:
        if job.kind == "import":
            title = "Library import"
        elif job.kind == "download":
            tidal_id = _payload_tidal_id(job.payload)
            title = album_titles.get(tidal_id, "Download") if tidal_id is not None else "Download"
        elif job.kind == "artist_match":
            title = "Match artists on TIDAL"
            if isinstance(job.extra, dict):
                matched = job.extra.get("matched")
                checked = job.extra.get("checked")
                if (
                    isinstance(matched, int)
                    and not isinstance(matched, bool)
                    and isinstance(checked, int)
                    and not isinstance(checked, bool)
                ):
                    title = f"{title} ({matched} matched / {checked} checked)"
        else:
            title = _generic_job_title(job.kind)
        warnings: list[str] = []
        if isinstance(job.extra, dict):
            raw_warnings = job.extra.get("warnings")
            if isinstance(raw_warnings, list):
                warnings = [str(item) for item in raw_warnings if item is not None]
        job_items.append(
            JobOut(
                id=job.id,
                kind=job.kind,
                title=title,
                status=job.status,
                progress=int(job.progress),
                error=_public_error(job.error),
                created_at=job.created_at,
                started_at=job.started_at,
                finished_at=job.finished_at,
                attempts=int(job.attempts),
                priority=int(job.priority),
                warnings=warnings,
            )
        )

    settings = request.app.state.settings
    return JobsOut(
        jobs=job_items,
        downloads_enabled=bool(settings.downloads_enabled),
        total=total,
        kinds=kinds,
    )


@router.get("/api/jobs/{job_id}/runs", response_model=JobRunsOut)
def get_job_runs(
    job_id: int,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> JobRunsOut:
    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if current.role != "admin" and job.user_id != current.id:
        raise HTTPException(status_code=403, detail="Forbidden")

    runs = db.scalars(
        select(JobRun)
        .where(JobRun.job_id == job_id)
        .order_by(JobRun.started_at.asc(), JobRun.id.asc())
    ).all()
    return JobRunsOut(
        items=[
            JobRunOut(
                attempt=int(run.attempt),
                status=run.status,
                error=run.error,
                started_at=run.started_at,
                finished_at=run.finished_at,
            )
            for run in runs
        ]
    )


@router.post(
    "/api/jobs/{job_id}/{action}",
    response_model=IdOut,
    dependencies=[Depends(verify_mutation)],
)
def change_job_state(
    job_id: int,
    action: JobAction,
    request: Request,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> IdOut:
    probe = db.get(Job, job_id)
    if probe is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if current.role != "admin" and probe.user_id != current.id:
        raise HTTPException(status_code=403, detail="Forbidden")

    # Lock order is user -> artist -> job: download retries reserve quota under
    # the user lock before taking the job row lock.
    if action == "retry" and probe.kind == "download" and probe.user_id is not None:
        quota.lock_user(db, int(probe.user_id))

    job = db.execute(
        select(Job)
        .where(Job.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if current.role != "admin" and job.user_id != current.id:
        raise HTTPException(status_code=403, detail="Forbidden")

    status = _normalize_status(job.status)
    if action == "pause":
        if status not in QUEUED_STATUSES | RUNNING_STATUSES:
            raise HTTPException(
                status_code=409, detail=_invalid_job_state_detail(status)
            )
        # A running job keeps its progress and payload; the worker finishes its current write.
        job.status = "paused"
    elif action == "resume":
        if job.kind == "artist_resync" and status in FAILED_STATUSES | CANCELLED_STATUSES:
            raise HTTPException(status_code=409, detail=RESYNC_RETRY_DETAIL)
        if status not in PAUSED_STATUSES:
            raise HTTPException(
                status_code=409, detail=_invalid_job_state_detail(status)
            )
        job.status = "queued"
        job.next_run = utcnow()
        job.claim_token = None
    elif action == "retry":
        if job.kind == "artist_resync" and status in FAILED_STATUSES | CANCELLED_STATUSES:
            raise HTTPException(status_code=409, detail=RESYNC_RETRY_DETAIL)
        if job.kind == "listen_import" and status in TERMINAL_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=IMPORT_RETRY_DETAIL,
            )
        if status not in FAILED_STATUSES | CANCELLED_STATUSES:
            raise HTTPException(
                status_code=409, detail=_invalid_job_state_detail(status)
            )
        settings = request.app.state.settings
        if job.kind == "download":
            if not settings.downloads_enabled:
                raise HTTPException(status_code=409, detail="Downloads are not enabled")
            owner = db.get(User, job.user_id) if job.user_id is not None else None
            try:
                quota.check_bytes(db, owner)
            except quota.QuotaExceeded as exc:
                raise HTTPException(
                    status_code=429, detail="Weekly download quota reached"
                ) from exc
        extra = job.extra if isinstance(job.extra, dict) else {}
        job.extra = {key: value for key, value in extra.items() if key != "warnings"}
        job.status = "queued"
        job.error = None
        job.progress = 0
        job.attempts = 0
        job.started_at = None
        job.finished_at = None
        job.claim_token = None
        job.next_run = utcnow()
    else:
        if status not in QUEUED_STATUSES | RUNNING_STATUSES | PAUSED_STATUSES:
            raise HTTPException(
                status_code=409, detail=_invalid_job_state_detail(status)
            )
        job.status = "cancelled"
        job.finished_at = utcnow()
        if job.kind == "listen_import" and status in (
            QUEUED_STATUSES | PAUSED_STATUSES
        ):
            db.flush()
            db.commit()
            from musicbuddy.jobs.relay import cleanup_import_file

            cleanup_import_file(job)

    return IdOut(id=job.id)
