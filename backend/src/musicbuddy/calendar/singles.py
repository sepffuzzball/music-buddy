"""Singles superseded by later albums (CAL-05)."""

from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from musicbuddy.core import recycle, settings_store
from musicbuddy.core.config import Settings
from musicbuddy.db.music import Album, Release, Track

logger = logging.getLogger(__name__)

_AUDIO_EXTENSIONS = frozenset(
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


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path)))


def _normalize_isrc(raw: Any) -> str:
    return str(raw or "").strip().upper()


def _normalize_isrcs(isrcs: list[str]) -> set[str]:
    cleaned: set[str] = set()
    for raw in isrcs:
        text = _normalize_isrc(raw)
        if text:
            cleaned.add(text)
    return cleaned


def _track_path(root: Path, track: Track) -> Path:
    path = Path(track.path)
    return path if path.is_absolute() else root / path


def _album_tracks(db: Session, album_id: int) -> list[Track]:
    return list(
        db.scalars(select(Track).where(Track.album_id == album_id).order_by(Track.id)).all()
    )


def _common_folder(root: Path, tracks: list[Track]) -> Path | None:
    if not tracks:
        return None
    folders = [
        Path(os.path.abspath(os.fspath(_track_path(root, track).parent))) for track in tracks
    ]
    try:
        common = Path(os.path.commonpath([str(folder) for folder in folders]))
    except ValueError:
        return None
    resolved_root = Path(os.path.abspath(os.fspath(root)))
    if common == resolved_root or not common.is_relative_to(resolved_root):
        return None
    return common


def _is_earlier(candidate: Album, album: Album) -> bool:
    if candidate.release_date is not None and album.release_date is not None:
        return candidate.release_date <= album.release_date
    return candidate.created_at < album.created_at


def _cover_is_exclusive(
    root: Path,
    folder: Path,
    tracks: list[Track],
    album_tracks: list[Track],
) -> bool:
    folder_abs = _absolute(folder)
    for album_track in album_tracks:
        if _absolute(_track_path(root, album_track)).is_relative_to(folder_abs):
            return False
    owned = {_absolute(_track_path(root, track)) for track in tracks}
    for dirpath, _dirnames, filenames in os.walk(folder_abs, followlinks=False):
        for filename in filenames:
            candidate = Path(dirpath) / filename
            if candidate.suffix.lower() not in _AUDIO_EXTENSIONS:
                continue
            if _absolute(candidate) not in owned:
                return False
    return True


def _store_extra(
    album: Album,
    extra: dict[str, Any],
    plan: dict[str, Any],
    recycled: list[str],
    *,
    error: str | None,
) -> dict[str, Any]:
    new_extra = dict(extra)
    new_plan: dict[str, Any] = {
        "pending": dict(plan["pending"]),
        "moved": list(plan["moved"]),
    }
    if error is not None:
        new_plan["error"] = error
        new_extra["supersede_error"] = error
    else:
        new_extra.pop("supersede_error", None)
    new_extra["supersede"] = new_plan
    if recycled or "recycled" in new_extra:
        new_extra["recycled"] = list(recycled)
    album.extra = new_extra
    return new_extra


def _load_plan(raw_plan: Any) -> dict[str, Any] | None:
    if not isinstance(raw_plan, dict):
        return None
    raw_pending = raw_plan.get("pending")
    raw_moved = raw_plan.get("moved")
    if not isinstance(raw_moved, list):
        return None
    if isinstance(raw_pending, dict):
        pending = {str(key): str(value) for key, value in raw_pending.items()}
    elif isinstance(raw_pending, list):
        pending = {str(item): uuid.uuid4().hex for item in raw_pending}
    else:
        return None
    return {
        "pending": pending,
        "moved": [str(item) for item in raw_moved],
    }


def _resolve_planned(root: Path, raw: str) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else root / path


def _relative_key(root: Path, path: Path) -> str:
    try:
        return _absolute(path).relative_to(_absolute(root)).as_posix()
    except ValueError:
        return _absolute(path).as_posix()


def _moved_originals(moved: list[str]) -> set[str]:
    originals: set[str] = set()
    for destination in moved:
        destination_path = Path(destination)
        manifest_path = destination_path.with_name(
            destination_path.name + recycle.MANIFEST_SUFFIX
        )
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if isinstance(payload, dict):
            original = payload.get("original_path")
            if isinstance(original, str) and original:
                originals.add(original)
    return originals


def _remove_empty_folder(folder: Path, album_folder: Path | None) -> None:
    if album_folder is not None and (
        folder == album_folder or album_folder.is_relative_to(folder)
    ):
        return
    try:
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
    except OSError:
        pass


def supersede_after_album(db: Session, album: Album, settings: Settings) -> None:
    """Recycle earlier singles fully covered by ``album`` and mark them superseded."""
    app_settings = settings_store.load(db)
    if app_settings.singles_policy != "replace":
        return
    if album.status != "owned":
        return
    root = Path(settings.library_path)
    album_tracks = _album_tracks(db, album.id)
    if not album_tracks:
        return
    if not all(_track_path(root, track).is_file() for track in album_tracks):
        return
    album_isrcs = {
        _normalize_isrc(track.isrc)
        for track in album_tracks
        if _normalize_isrc(track.isrc)
    }
    if not album_isrcs:
        return
    album_folder = _common_folder(root, album_tracks)
    candidates = db.scalars(
        select(Album)
        .where(
            Album.artist_id == album.artist_id,
            Album.id != album.id,
            Album.status == "owned",
            Album.kind == "single",
        )
        .order_by(Album.id)
    ).all()
    if not candidates:
        return
    for candidate in candidates:
        if not _is_earlier(candidate, album):
            continue
        tracks = _album_tracks(db, candidate.id)
        if not tracks:
            continue
        candidate_isrcs = [_normalize_isrc(track.isrc) for track in tracks]
        if any(not isrc for isrc in candidate_isrcs):
            continue
        if not set(candidate_isrcs) <= album_isrcs:
            continue

        folder = _common_folder(root, tracks)
        cover_path = _absolute(folder / "cover.jpg") if folder is not None else None
        extra: dict[str, Any] = dict(candidate.extra or {})
        loaded_plan = _load_plan(extra.get("supersede"))
        if loaded_plan is not None:
            plan: dict[str, Any] = loaded_plan
            fresh_plan = False
        else:
            files: list[Path] = [_track_path(root, track) for track in tracks]
            if folder is not None and cover_path is not None:
                cover = folder / "cover.jpg"
                if cover.is_file() and _cover_is_exclusive(
                    root, folder, tracks, album_tracks
                ):
                    files.append(cover)
            plan = {
                "pending": {
                    str(_absolute(path)): uuid.uuid4().hex for path in files
                },
                "moved": [],
            }
            fresh_plan = True

        raw_recycled = extra.get("recycled")
        recycled = (
            [str(item) for item in raw_recycled if isinstance(item, str)]
            if isinstance(raw_recycled, list)
            else []
        )
        for moved_destination in plan["moved"]:
            if moved_destination not in recycled:
                recycled.append(moved_destination)

        if fresh_plan:
            extra = _store_extra(candidate, extra, plan, recycled, error=None)
            db.commit()

        moved_originals = _moved_originals(plan["moved"])
        failed = False
        for raw_path in list(plan["pending"]):
            source = _resolve_planned(root, raw_path)
            relative_key = _relative_key(root, source)
            op_id = plan["pending"].get(raw_path)
            if not op_id:
                op_id = uuid.uuid4().hex
                plan["pending"][raw_path] = op_id
                extra = _store_extra(candidate, extra, plan, recycled, error=None)
                db.commit()
            if relative_key in moved_originals:
                continue
            recovered = recycle.find(root, op_id)
            if recovered is not None:
                destination_text = str(recovered)
                plan["moved"].append(destination_text)
                if destination_text not in recycled:
                    recycled.append(destination_text)
                moved_originals.add(relative_key)
                extra = _store_extra(candidate, extra, plan, recycled, error=None)
                db.commit()
                continue
            if (
                folder is not None
                and cover_path is not None
                and _absolute(source) == cover_path
                and not _cover_is_exclusive(root, folder, tracks, album_tracks)
            ):
                # The cover is now shared with other audio; leave it in place.
                plan["pending"].pop(raw_path, None)
                extra = _store_extra(candidate, extra, plan, recycled, error=None)
                db.commit()
                continue
            if not source.exists():
                error = f"Missing single source: {raw_path}"
                logger.warning(
                    "Failed to recycle single %s: %s", candidate.id, error
                )
                extra = _store_extra(candidate, extra, plan, recycled, error=error)
                db.commit()
                failed = True
                break
            try:
                destination = recycle.move(root, source, op_id=op_id)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "Failed to recycle single %s: %s",
                    candidate.id,
                    error,
                )
                extra = _store_extra(candidate, extra, plan, recycled, error=error)
                db.commit()
                failed = True
                break
            destination_text = str(destination)
            plan["moved"].append(destination_text)
            if destination_text not in recycled:
                recycled.append(destination_text)
            moved_originals.add(relative_key)
            extra = _store_extra(candidate, extra, plan, recycled, error=None)
            db.commit()
        if failed:
            break

        extra = _store_extra(candidate, extra, plan, recycled, error=None)
        release_filters = [Release.album_id == candidate.id]
        if candidate.tidal_id:
            release_filters.append(Release.tidal_id == candidate.tidal_id)
        if candidate.mbid:
            release_filters.append(Release.mbid == candidate.mbid)
        releases = db.scalars(select(Release).where(or_(*release_filters))).all()
        for release in releases:
            release.status = "superseded"
            release.next_check = None
        for track in tracks:
            db.delete(track)
        candidate.status = "superseded"
        db.commit()
        if folder is not None:
            _remove_empty_folder(folder, album_folder)


def single_covered(db: Session, artist_id: int, isrcs: list[str]) -> bool:
    """Return whether one owned album holds every ISRC in ``isrcs``."""
    wanted = _normalize_isrcs(isrcs)
    if not wanted:
        return False
    rows = db.execute(
        select(Album.id, Track.isrc)
        .join(Track, Track.album_id == Album.id)
        .where(Album.artist_id == artist_id, Album.status == "owned")
    ).all()
    by_album: dict[int, set[str]] = {}
    for album_id, isrc in rows:
        text = _normalize_isrc(isrc)
        if text:
            by_album.setdefault(int(album_id), set()).add(text)
    return any(wanted <= covered for covered in by_album.values())


__all__ = ["single_covered", "supersede_after_album"]
