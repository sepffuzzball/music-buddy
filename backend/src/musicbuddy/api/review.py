"""Review queue API for metadata drift and duplicate items (META-03)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from musicbuddy.api import access
from musicbuddy.api.auth import verify_mutation
from musicbuddy.core.security import utcnow
from musicbuddy.db.models import User
from musicbuddy.db.music import Album, Artist, ReviewItem, Track
from musicbuddy.jobs import quality as quality_jobs
from musicbuddy.jobs.metadata import ArtworkFetchError, apply_drift
from musicbuddy.library.quality_rules import (
    TrackRef,
    group_is_ambiguous,
    is_compilation,
    tidal_best_quality,
)

router = APIRouter()

ReviewKindFilter = Literal["drift", "duplicate", "all"]
ReviewStatus = Literal["open", "applied", "dismissed"]


class ReviewAlbumOut(BaseModel):
    id: int
    title: str
    artist: str


class ReviewTrackOut(BaseModel):
    id: int
    title: str
    disc: int | None
    number: int | None


class TrackQualityOut(BaseModel):
    codec: str | None
    bit_depth: int | None
    sample_rate: int | None
    bitrate: int | None


class DuplicateCandidateOut(BaseModel):
    track_id: int
    album_id: int
    album_title: str
    artist: str
    disc: int | None
    number: int | None
    title: str
    path: str
    quality: TrackQualityOut
    exists: bool


class ReviewItemOut(BaseModel):
    id: int
    kind: str
    status: str
    album: ReviewAlbumOut | None
    track: ReviewTrackOut | None
    field: str | None
    current: Any
    proposed: Any
    source: str | None
    candidates: list[Any]
    recommended_track_id: int | None
    ambiguous: bool = False
    value_type: str | None = None
    actionable: bool | None = None
    created_at: datetime


class ReviewListOut(BaseModel):
    items: list[ReviewItemOut]
    next_cursor: str | None


class ReviewCountsOut(BaseModel):
    drift: int
    duplicate: int


class ReviewActionIn(BaseModel):
    keep_track_id: int | None = None


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _encode_cursor(item: ReviewItem) -> str:
    payload = json.dumps(
        {"created_at": _as_utc(item.created_at).isoformat(), "id": int(item.id)}
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")


def _decode_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        created_at = datetime.fromisoformat(str(data["created_at"]))
        item_id = int(data["id"])
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc
    return _as_utc(created_at), item_id


_CODEC_ALIASES = {
    "audio/flac": "FLAC",
    "audio/x-flac": "FLAC",
    "flac": "FLAC",
    "audio/mp4": "AAC",
    "audio/x-m4a": "AAC",
    "audio/m4a": "AAC",
    "m4a": "AAC",
    "audio/aac": "AAC",
    "aac": "AAC",
    "audio/mpeg": "MP3",
    "audio/mp3": "MP3",
    "mp3": "MP3",
    "audio/wav": "WAV",
    "audio/x-wav": "WAV",
    "audio/wave": "WAV",
    "wav": "WAV",
    "audio/aiff": "AIFF",
    "audio/x-aiff": "AIFF",
    "aiff": "AIFF",
    "aif": "AIFF",
    "audio/alac": "ALAC",
    "alac": "ALAC",
    "audio/ogg": "OGG",
    "audio/vorbis": "OGG",
    "ogg": "OGG",
    "audio/opus": "OPUS",
    "opus": "OPUS",
    "audio/webm": "WEBM",
    "webm": "WEBM",
}


def _positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _codec_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    key = raw.split(";", 1)[0].strip().lower()
    mapped = _CODEC_ALIASES.get(key)
    if mapped is not None:
        return mapped
    if "/" in key:
        tail = key.split("/", 1)[1].strip()
        return tail.upper() if tail else None
    return key.upper()


def _local_quality(track: Track) -> dict[str, Any]:
    extra = track.extra if isinstance(track.extra, dict) else {}
    quality = extra.get("quality")
    if isinstance(quality, dict):
        return dict(quality)
    if isinstance(quality, str) and quality.strip():
        mapped = tidal_best_quality({"quality": quality})
        return mapped if mapped is not None else {}
    return {}


def _quality_out(quality: dict[str, Any]) -> TrackQualityOut:
    codec_raw = quality.get("codec")
    if codec_raw is None:
        codec_raw = quality.get("format")
    bitrate = _positive_int(quality.get("bitrate"))
    if bitrate is not None and bitrate >= 1000:
        bitrate = bitrate // 1000
    return TrackQualityOut(
        codec=_codec_name(codec_raw),
        bit_depth=_positive_int(quality.get("bit_depth")),
        sample_rate=_positive_int(quality.get("sample_rate")),
        bitrate=bitrate,
    )


def _track_positions(track: Track) -> tuple[int | None, int | None]:
    extra = track.extra if isinstance(track.extra, dict) else {}
    metadata_raw = extra.get("metadata")
    metadata: dict[str, Any] = metadata_raw if isinstance(metadata_raw, dict) else {}
    disc = _int_or_none(extra.get("disc_number"))
    if disc is None:
        disc = _int_or_none(metadata.get("disc"))
    number = _int_or_none(extra.get("track_number"))
    if number is None:
        number = _int_or_none(metadata.get("track"))
    return disc, number


def _library_file(root: Path, raw_path: Any) -> Path | None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    relative = Path(raw_path.replace("\\", "/"))
    candidate = (
        relative.resolve() if relative.is_absolute() else (root / relative).resolve()
    )
    if not candidate.is_relative_to(root):
        return None
    return candidate


def _library_relative_path(root: Path, raw_path: Any) -> str:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return ""
    relative = Path(raw_path.replace("\\", "/"))
    if relative.is_absolute():
        try:
            return relative.resolve().relative_to(root).as_posix()
        except ValueError:
            return relative.as_posix()
    text = raw_path.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _candidate_ids(candidates: Any) -> list[int]:
    raw_items: Any = candidates
    if isinstance(candidates, dict):
        raw_items = candidates.get("track_ids", candidates.get("ids", []))
    if not isinstance(raw_items, list):
        return []
    ids: list[int] = []
    for entry in raw_items:
        raw = entry
        if isinstance(entry, dict):
            raw = entry.get("track_id", entry.get("id"))
        candidate_id = _int_or_none(raw)
        if candidate_id is not None:
            ids.append(candidate_id)
    return ids


def _duplicate_details(
    db: Session,
    item: ReviewItem,
    root: Path,
) -> tuple[list[DuplicateCandidateOut], bool]:
    ids = _candidate_ids(item.candidates)
    if not ids:
        return [], False
    tracks = {
        int(track.id): track
        for track in db.scalars(select(Track).where(Track.id.in_(ids))).all()
    }
    album_ids = {int(track.album_id) for track in tracks.values()}
    albums = (
        {
            int(album.id): album
            for album in db.scalars(
                select(Album).where(Album.id.in_(album_ids))
            ).all()
        }
        if album_ids
        else {}
    )
    artist_ids = {int(album.artist_id) for album in albums.values()}
    artists = (
        {
            int(artist.id): artist
            for artist in db.scalars(
                select(Artist).where(Artist.id.in_(artist_ids))
            ).all()
        }
        if artist_ids
        else {}
    )
    out: list[DuplicateCandidateOut] = []
    refs: list[TrackRef] = []
    for track_id in ids:
        track = tracks.get(track_id)
        if track is None:
            continue
        album = albums.get(int(track.album_id))
        artist = artists.get(int(album.artist_id)) if album is not None else None
        album_kind = album.kind if album is not None else None
        artist_name = artist.name if artist is not None else None
        disc, number = _track_positions(track)
        quality = _local_quality(track)
        file_path = _library_file(root, track.path)
        out.append(
            DuplicateCandidateOut(
                track_id=int(track.id),
                album_id=int(track.album_id),
                album_title=album.title if album is not None else "",
                artist=artist_name or "",
                disc=disc,
                number=number,
                title=track.title,
                path=_library_relative_path(root, track.path),
                quality=_quality_out(quality),
                exists=bool(file_path is not None and file_path.is_file()),
            )
        )
        refs.append(
            TrackRef(
                id=int(track.id),
                album_id=int(track.album_id),
                isrc=track.isrc,
                mbid=track.mbid,
                disc=disc,
                position=number,
                quality=quality,
                path=track.path,
                title=track.title,
                compilation=is_compilation(
                    kind=album_kind,
                    extra=album.extra if album is not None else None,
                    artist=artist_name,
                ),
                album_kind=album_kind,
                artist=artist_name,
            )
        )
    return out, group_is_ambiguous(refs)


def _conflict(detail: str, code: str) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": detail, "code": code},
    )


def _lock_review_item(db: Session, item_id: int) -> ReviewItem | None:
    return db.execute(
        select(ReviewItem)
        .where(ReviewItem.id == item_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _resolution_in_progress(item: ReviewItem) -> bool:
    if item.kind != "duplicate" or not isinstance(item.proposed, dict):
        return False
    if _int_or_none(item.proposed.get("keep_track_id")) is None:
        return False
    ops = item.proposed.get("ops")
    return isinstance(ops, list) and len(ops) > 0


_DRIFT_VALUE_TYPES: dict[str, str] = {
    "title": "text",
    "year": "number",
    "track_count": "number",
    "explicit": "bool",
    "track_numbers": "track_position",
    "track_position": "track_position",
    "artwork": "image",
    "ids": "ids",
    "availability": "availability",
    "track_mapping": "info",
}
_NON_ACTIONABLE_FIELDS = frozenset(
    {"availability", "track_count", "track_mapping"}
)
_NOT_ACTIONABLE_DETAIL = "This item is informational."
_RESOLUTION_IN_PROGRESS_DETAIL = (
    "This duplicate is being resolved. Finish keeping the chosen copy first."
)


def _drift_value_type(field: str | None) -> str:
    return _DRIFT_VALUE_TYPES.get(field or "", "text")


def _drift_actionable(field: str | None) -> bool:
    return (field or "") not in _NON_ACTIONABLE_FIELDS


def _bool_or_none(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        for key in ("value", "available", "db", "explicit"):
            candidate = value.get(key)
            if isinstance(candidate, bool):
                return candidate
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    return None


def _text_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (bool, int, float)):
        return str(value)
    try:
        return json.dumps(value, sort_keys=True)
    except TypeError:
        return str(value)


def _track_position_or_none(value: Any) -> dict[str, int] | None:
    if not isinstance(value, dict):
        return None
    disc = _int_or_none(value.get("disc"))
    number = _int_or_none(value.get("number"))
    if number is None:
        number = _int_or_none(value.get("track"))
    if disc is None or number is None:
        return None
    return {"disc": disc, "number": number}


def _image_or_none(value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        return {"url": cleaned} if cleaned else None
    if isinstance(value, dict):
        raw = value.get("url") or value.get("cover")
        if isinstance(raw, str) and raw.strip():
            return {"url": raw.strip()}
    return None


def _ids_or_none(value: Any) -> dict[str, str | None]:
    def normalize_id(raw: Any) -> str | None:
        if raw is None:
            return None
        if isinstance(raw, str):
            cleaned = raw.strip()
            return cleaned or None
        return str(raw)

    if value is None:
        return {"mbid": None}
    if isinstance(value, dict):
        return {str(key): normalize_id(raw) for key, raw in value.items()}
    return {"mbid": normalize_id(value)}


def _availability_value(value: Any) -> dict[str, bool]:
    parsed = _bool_or_none(value)
    if parsed is None and isinstance(value, dict):
        for key in ("complete", "streamable"):
            candidate = value.get(key)
            if isinstance(candidate, bool):
                parsed = candidate
                break
    return {"available": bool(parsed)}


def _info_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _normalize_drift_value(value_type: str, value: Any) -> Any:
    if value_type == "text":
        return _text_or_none(value)
    if value_type == "number":
        return _int_or_none(value)
    if value_type == "bool":
        return _bool_or_none(value)
    if value_type == "track_position":
        return _track_position_or_none(value)
    if value_type == "image":
        return _image_or_none(value)
    if value_type == "ids":
        return _ids_or_none(value)
    if value_type == "availability":
        return _availability_value(value)
    if value_type == "info":
        return _info_value(value)
    return _text_or_none(value)


def _item_out(db: Session, item: ReviewItem, library_root: Path) -> ReviewItemOut:
    album_out: ReviewAlbumOut | None = None
    if item.album_id is not None:
        album = db.get(Album, item.album_id)
        if album is not None:
            artist = db.get(Artist, album.artist_id)
            album_out = ReviewAlbumOut(
                id=int(album.id),
                title=album.title,
                artist=artist.name if artist is not None else "",
            )
    track_out: ReviewTrackOut | None = None
    if item.track_id is not None:
        track = db.get(Track, item.track_id)
        if track is not None:
            extra = track.extra if isinstance(track.extra, dict) else {}
            track_out = ReviewTrackOut(
                id=int(track.id),
                title=track.title,
                disc=_int_or_none(extra.get("disc_number")),
                number=_int_or_none(extra.get("track_number")),
            )
    raw_candidates = item.candidates if isinstance(item.candidates, list) else []
    ambiguous = False
    if item.kind == "duplicate":
        candidate_values: list[Any] = []
        candidates_out, ambiguous = _duplicate_details(db, item, library_root)
        candidate_values.extend(candidates_out)
    else:
        candidate_values = list(raw_candidates)
    value_type: str | None = None
    actionable: bool | None = None
    current: Any = item.current
    proposed: Any = item.proposed
    if item.kind == "drift":
        value_type = _drift_value_type(item.field)
        actionable = _drift_actionable(item.field)
        current = _normalize_drift_value(value_type, item.current)
        proposed = _normalize_drift_value(value_type, item.proposed)
    return ReviewItemOut(
        id=int(item.id),
        kind=item.kind,
        status=item.status,
        album=album_out,
        track=track_out,
        field=item.field,
        current=current,
        proposed=proposed,
        source=item.source,
        candidates=candidate_values,
        recommended_track_id=item.recommended_track_id,
        ambiguous=ambiguous,
        value_type=value_type,
        actionable=actionable,
        created_at=_as_utc(item.created_at),
    )


@router.get("/api/review", response_model=ReviewListOut)
def list_review_items(
    request: Request,
    kind: ReviewKindFilter = Query("all"),
    status: ReviewStatus = Query("open"),
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = Query(None),
    db: Session = Depends(access.database),
    _admin: User = Depends(access.admin),
) -> ReviewListOut:
    statement = select(ReviewItem).where(ReviewItem.status == status)
    if kind != "all":
        statement = statement.where(ReviewItem.kind == kind)
    if cursor:
        cursor_time, cursor_id = _decode_cursor(cursor)
        statement = statement.where(
            or_(
                ReviewItem.created_at < cursor_time,
                and_(
                    ReviewItem.created_at == cursor_time,
                    ReviewItem.id < cursor_id,
                ),
            )
        )
    rows = list(
        db.scalars(
            statement.order_by(ReviewItem.created_at.desc(), ReviewItem.id.desc()).limit(
                limit + 1
            )
        ).all()
    )
    next_cursor: str | None = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = _encode_cursor(rows[-1])
    library_root = Path(request.app.state.settings.library_path).resolve()
    return ReviewListOut(
        items=[_item_out(db, item, library_root) for item in rows],
        next_cursor=next_cursor,
    )


@router.get("/api/review/counts", response_model=ReviewCountsOut)
def review_counts(
    db: Session = Depends(access.database),
    _admin: User = Depends(access.admin),
) -> ReviewCountsOut:
    counts = {"drift": 0, "duplicate": 0}
    rows = db.execute(
        select(ReviewItem.kind, func.count(ReviewItem.id))
        .where(ReviewItem.status == "open")
        .group_by(ReviewItem.kind)
    ).all()
    for row_kind, count in rows:
        if row_kind in counts:
            counts[str(row_kind)] = int(count)
    return ReviewCountsOut(drift=counts["drift"], duplicate=counts["duplicate"])


@router.post(
    "/api/review/{item_id}/apply",
    response_model=ReviewItemOut,
    dependencies=[Depends(verify_mutation)],
)
def apply_review_item(
    item_id: int,
    request: Request,
    payload: ReviewActionIn | None = None,
    db: Session = Depends(access.database),
    admin: User = Depends(access.admin),
) -> ReviewItemOut | JSONResponse:
    item = _lock_review_item(db, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Review item not found")
    if item.status != "open":
        raise HTTPException(status_code=409, detail="Review item is not open")
    settings = request.app.state.settings
    if item.kind == "drift":
        if not _drift_actionable(item.field):
            return _conflict(_NOT_ACTIONABLE_DETAIL, "not_actionable")
        try:
            apply_drift(db, settings, item, resolved_by=int(admin.id))
        except ArtworkFetchError as exc:
            return JSONResponse(
                status_code=502,
                content={"detail": str(exc), "code": "artwork_fetch_failed"},
            )
    elif item.kind == "duplicate":
        keep_track_id = payload.keep_track_id if payload is not None else None
        if keep_track_id is None:
            raise HTTPException(status_code=422, detail="keep_track_id is required")
        try:
            quality_jobs.resolve_duplicate(db, settings, item, keep_track_id)
        except quality_jobs.KeeperMissing:
            return _conflict(
                quality_jobs.KEEPER_MISSING_DETAIL,
                "keeper_missing",
            )
        except quality_jobs.KeeperChanged:
            return _conflict(
                quality_jobs.KEEPER_CHANGED_DETAIL,
                "keeper_changed",
            )
        except quality_jobs.DuplicateNotOpen as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if item.status == "open":
            item.status = "applied"
            item.resolved_at = utcnow()
        if item.resolved_by is None:
            item.resolved_by = int(admin.id)
        db.flush()
    else:
        raise HTTPException(status_code=400, detail="Unknown review item kind")
    library_root = Path(settings.library_path).resolve()
    return _item_out(db, item, library_root)


@router.post(
    "/api/review/{item_id}/dismiss",
    response_model=ReviewItemOut,
    dependencies=[Depends(verify_mutation)],
)
def dismiss_review_item(
    item_id: int,
    request: Request,
    payload: ReviewActionIn | None = None,
    db: Session = Depends(access.database),
    admin: User = Depends(access.admin),
) -> ReviewItemOut | JSONResponse:
    del payload
    item = _lock_review_item(db, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Review item not found")
    if item.status != "open":
        raise HTTPException(status_code=409, detail="Review item is not open")
    if _resolution_in_progress(item):
        return _conflict(
            _RESOLUTION_IN_PROGRESS_DETAIL,
            "resolution_in_progress",
        )
    item.status = "dismissed"
    item.resolved_at = utcnow()
    item.resolved_by = int(admin.id)
    db.flush()
    library_root = Path(request.app.state.settings.library_path).resolve()
    return _item_out(db, item, library_root)


__all__ = ["router"]
