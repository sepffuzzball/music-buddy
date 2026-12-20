"""Helpers for the admin import-review actions (LIB-06)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.orm import Session

from musicbuddy.core import recycle
from musicbuddy.core.album_lock import album_lock_for
from musicbuddy.core.security import utcnow
from musicbuddy.db.music import REVIEW_THRESHOLD, ReviewItem, Track

TRACK_NOT_FOUND_DETAIL = "Track not found"
STALE_DETAIL = "The track changed. Refresh and try again."
NOT_ELIGIBLE_DETAIL = "Track is no longer awaiting review."
UNSAFE_PATH_DETAIL = "Track file path is not valid."
FILE_UNAVAILABLE_DETAIL = "Track file is missing or unavailable."
FILE_CHANGED_DETAIL = "Track file changed. Refresh and try again."
FILE_REAPPEARED_DETAIL = "The original file reappeared during recycling."
RECOVERY_SENTINEL = "import-review:recycled"
OP_ID_PREFIX = "import-review:"

AUDIO_EXTENSIONS = frozenset(
    {
        ".flac",
        ".mp3",
        ".m4a",
        ".mp4",
        ".ogg",
        ".oga",
        ".opus",
        ".wav",
        ".aiff",
        ".aif",
        ".ape",
        ".wv",
        ".wma",
    }
)


class ReviewTrackMissing(Exception):
    """Raised when the reviewed track no longer exists."""


class ReviewConflict(Exception):
    """Raised when a review action is stale, ineligible, or the file is unsafe."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _extra(track: Track) -> dict[str, Any]:
    extra = track.extra
    return extra if isinstance(extra, dict) else {}


def is_ignored(track: Track) -> bool:
    return _extra(track).get("import_review") == "ignored"


def is_review_eligible(track: Track) -> bool:
    return float(track.confidence) < REVIEW_THRESHOLD and not is_ignored(track)


def visible_review_condition() -> ColumnElement[bool]:
    marker = Track.extra["import_review"].astext
    return or_(marker.is_(None), marker != "ignored")


def ensure_review_eligible(track: Track) -> None:
    if not is_review_eligible(track):
        raise ReviewConflict(NOT_ELIGIBLE_DETAIL)


def load_review_track(db: Session, track_id: int) -> Track:
    track = db.execute(
        select(Track)
        .where(Track.id == track_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if track is None:
        raise ReviewTrackMissing()
    return track


def lock_review_track(db: Session, track_id: int) -> Track:
    """Lock open duplicate reviews, then the album and the track, re-reading all."""
    probe = load_review_track(db, track_id)
    _lock_open_duplicate_items(db)
    album_lock_for(db, int(probe.album_id))
    track = db.execute(
        select(Track)
        .where(Track.id == track_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if track is None:
        raise ReviewTrackMissing()
    if int(track.album_id) != int(probe.album_id) or track.path != probe.path:
        raise ReviewConflict(STALE_DETAIL)
    return track


def apply_manual_match(track: Track, mbid: str) -> None:
    extra = dict(_extra(track))
    extra["import_review"] = "matched"
    extra["match_source"] = "manual"
    extra["needs_review"] = False
    extra.pop("mb_lookup", None)
    track.extra = extra
    track.mbid = mbid
    track.confidence = 1.0


def apply_ignore(track: Track) -> None:
    extra = dict(_extra(track))
    extra["import_review"] = "ignored"
    extra["needs_review"] = False
    extra.pop("mb_lookup", None)
    track.extra = extra


def _iso_utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _row_payload(track: Track) -> dict[str, Any]:
    return {
        "id": int(track.id),
        "created_at": _iso_utc(track.created_at),
        "path": track.path,
        "album_id": int(track.album_id),
        "title": track.title,
        "mbid": track.mbid,
        "confidence": float(track.confidence),
        "extra": _extra(track),
    }


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    )


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def op_id_for_track(track: Track) -> str:
    return OP_ID_PREFIX + _sha256(
        {
            "id": int(track.id),
            "created_at": _iso_utc(track.created_at),
            "path": track.path,
        }
    )


def _normal_version(row: dict[str, Any], file_version: str) -> str:
    return _sha256({"file_version": file_version, "row": row})


def _recovery_version(row: dict[str, Any]) -> str:
    return _sha256({"row": row, "sentinel": RECOVERY_SENTINEL})


def _validate_library_path(raw_path: str) -> PurePosixPath:
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        raise ValueError("invalid path")
    if raw_path.startswith("/") or "\\" in raw_path:
        raise ValueError("invalid path")
    parts = raw_path.split("/")
    if any(not part or part.startswith(".") for part in parts):
        raise ValueError("invalid path")
    relative = PurePosixPath(raw_path)
    if relative.is_absolute() or relative.suffix.lower() not in AUDIO_EXTENSIONS:
        raise ValueError("invalid path")
    return relative


def _find_recycled(root: Path, op_id: str) -> Path | None:
    try:
        return recycle.find(root, op_id)
    except OSError:
        return None


def _source_file_version(root: Path, relative: PurePosixPath) -> str | None:
    """Return the file version for a regular non-symlink source, or None if missing."""
    current = root
    for part in relative.parts[:-1]:
        current = current / part
        try:
            info = os.lstat(current)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as exc:
            raise ReviewConflict(FILE_UNAVAILABLE_DETAIL) from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ReviewConflict(FILE_UNAVAILABLE_DETAIL)
    source = current / relative.parts[-1]
    try:
        info = os.lstat(source)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise ReviewConflict(FILE_UNAVAILABLE_DETAIL) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ReviewConflict(FILE_UNAVAILABLE_DETAIL)
    try:
        return recycle.file_version(root, source)
    except (ValueError, OSError) as exc:
        raise ReviewConflict(FILE_UNAVAILABLE_DETAIL) from exc


def _source_entry_present(root: Path, relative: PurePosixPath) -> bool:
    """Whether any entry (including a replacement or symlink) exists at the source path."""
    current = root
    for part in relative.parts[:-1]:
        current = current / part
        try:
            info = os.lstat(current)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return True
    source = current / relative.parts[-1]
    try:
        os.lstat(source)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def preview_review_file(root: Path, track: Track) -> tuple[str, str]:
    """Return the DB library-relative path and opaque preview version."""
    try:
        relative = _validate_library_path(track.path)
    except ValueError as exc:
        raise ReviewConflict(UNSAFE_PATH_DETAIL) from exc
    row = _row_payload(track)
    op_id = op_id_for_track(track)
    recycled = _find_recycled(root, op_id)
    file_version = _source_file_version(root, relative)
    if file_version is None:
        if recycled is not None:
            return track.path, _recovery_version(row)
        raise ReviewConflict(FILE_UNAVAILABLE_DETAIL)
    if recycled is not None:
        raise ReviewConflict(FILE_REAPPEARED_DETAIL)
    return track.path, _normal_version(row, file_version)


def _candidate_id(entry: Any) -> int | None:
    raw = entry
    if isinstance(entry, dict):
        raw = entry.get("track_id", entry.get("id"))
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def _lock_open_duplicate_items(db: Session) -> list[ReviewItem]:
    items = db.scalars(
        select(ReviewItem)
        .where(ReviewItem.kind == "duplicate", ReviewItem.status == "open")
        .order_by(ReviewItem.id)
        .with_for_update()
    ).all()
    return list(items)


def _close_duplicate_items(db: Session, track_id: int, resolved_by: int | None) -> None:
    items = _lock_open_duplicate_items(db)
    for item in items:
        raw_candidates = item.candidates if isinstance(item.candidates, list) else []
        candidate_ids = [_candidate_id(entry) for entry in raw_candidates]
        if (
            track_id not in candidate_ids
            and item.recommended_track_id != track_id
            and item.track_id != track_id
        ):
            continue
        item.candidates = [
            entry
            for entry, candidate_id in zip(raw_candidates, candidate_ids, strict=False)
            if candidate_id != track_id
        ]
        if item.recommended_track_id == track_id:
            item.recommended_track_id = next(
                (
                    candidate_id
                    for candidate_id in candidate_ids
                    if candidate_id is not None and candidate_id != track_id
                ),
                None,
            )
        if item.track_id == track_id:
            item.track_id = None
        item.status = "dismissed"
        item.resolved_at = utcnow()
        item.resolved_by = resolved_by


def recycle_review_track(
    db: Session,
    root: Path,
    track: Track,
    requested_path: str,
    requested_version: str,
    *,
    resolved_by: int | None,
) -> int:
    """Move one reviewed track file into the recycle bin and delete only its Track row."""
    track_id = int(track.id)
    try:
        relative = _validate_library_path(track.path)
    except ValueError as exc:
        raise ReviewConflict(UNSAFE_PATH_DETAIL) from exc
    if requested_path != track.path:
        raise ReviewConflict(STALE_DETAIL)
    row = _row_payload(track)
    op_id = op_id_for_track(track)
    recycled = _find_recycled(root, op_id)
    if recycled is not None:
        # A previous attempt moved the file but its database commit was rolled
        # back. Finish only the database cleanup and never move anything again.
        if _source_entry_present(root, relative):
            raise ReviewConflict(FILE_REAPPEARED_DETAIL)
        if requested_version != _recovery_version(row):
            raise ReviewConflict(STALE_DETAIL)
        if _find_recycled(root, op_id) is None:
            raise ReviewConflict(FILE_UNAVAILABLE_DETAIL)
        _close_duplicate_items(db, track_id, resolved_by)
        db.delete(track)
        db.flush()
        if _source_entry_present(root, relative):
            raise ReviewConflict(FILE_REAPPEARED_DETAIL)
        return track_id

    file_version = _source_file_version(root, relative)
    if file_version is None:
        raise ReviewConflict(FILE_UNAVAILABLE_DETAIL)
    if requested_version != _normal_version(row, file_version):
        raise ReviewConflict(STALE_DETAIL)
    source = root.joinpath(*relative.parts)
    try:
        recycle.move(
            root,
            source,
            expected_version=file_version,
            op_id=op_id,
        )
    except (ValueError, OSError) as exc:
        raise ReviewConflict(FILE_CHANGED_DETAIL) from exc
    if _source_entry_present(root, relative):
        raise ReviewConflict(FILE_REAPPEARED_DETAIL)
    _close_duplicate_items(db, track_id, resolved_by)
    db.delete(track)
    db.flush()
    if _source_entry_present(root, relative):
        raise ReviewConflict(FILE_REAPPEARED_DETAIL)
    return track_id


__all__ = [
    "AUDIO_EXTENSIONS",
    "FILE_CHANGED_DETAIL",
    "FILE_REAPPEARED_DETAIL",
    "FILE_UNAVAILABLE_DETAIL",
    "NOT_ELIGIBLE_DETAIL",
    "RECOVERY_SENTINEL",
    "ReviewConflict",
    "ReviewTrackMissing",
    "STALE_DETAIL",
    "TRACK_NOT_FOUND_DETAIL",
    "UNSAFE_PATH_DETAIL",
    "apply_ignore",
    "apply_manual_match",
    "ensure_review_eligible",
    "is_ignored",
    "is_review_eligible",
    "load_review_track",
    "lock_review_track",
    "op_id_for_track",
    "preview_review_file",
    "recycle_review_track",
    "visible_review_condition",
]
