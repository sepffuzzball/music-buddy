"""Admin artist re-sync job: recycle exclusive album folders, clean rows, then download."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, NoReturn

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from musicbuddy.calendar import sources
from musicbuddy.core import recycle
from musicbuddy.core.album_lock import album_dir_for, album_lock, normalize_album_dir
from musicbuddy.core.artwork import order_sidecar_names
from musicbuddy.core.config import Settings
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.db.listening import Listen
from musicbuddy.db.music import (
    Album,
    Artist,
    Job,
    Link,
    Release,
    ReviewItem,
    Track,
)
from musicbuddy.jobs import control, monitor
from musicbuddy.jobs.control import JobStopped
from musicbuddy.jobs.dispatch import enqueue
from musicbuddy.jobs.library import _plex_album_path
from musicbuddy.jobs.registry import PRIORITY
from musicbuddy.providers.plex.library import PlexLibraryProvider, library_provider_for
from musicbuddy.providers.tidal import (
    DOWNLOAD_LINK_KEY,
    TidalProviderError,
    source_for,
)

RESYNC_ALBUM_STATUSES = ("owned", "superseded")
ACTIVE_JOB_STATUSES = ("pending_approval", "queued", "running", "paused")
ACTIVE_DOWNLOAD_KINDS = ("download", "upgrade")
SYNC_JOB_KINDS = ("artist_resync", "discography_sync")
MAX_PREVIEW_PATHS = 50
RESYNC_DEFER = timedelta(minutes=5)
_SIZE_KEYS = ("size", "size_bytes", "bytes", "file_size")
SIDECAR_ENDINGS = frozenset({".cue", ".log", ".m3u", ".m3u8"})


def _is_allowed_sidecar(relative: str) -> bool:
    """Return whether a non-track file is allowed in an exclusive folder."""
    path = Path(str(relative or ""))
    if path.suffix.lower() in SIDECAR_ENDINGS:
        return True
    return bool(order_sidecar_names([path.name]))


class ResyncJobError(RuntimeError):
    """Raised when an artist re-sync job cannot be handled."""


class ManifestChangedError(ResyncJobError):
    """Raised when an album folder no longer matches the stored manifest."""


@dataclass
class ResyncPreview:
    albums: int
    tracks: int
    bytes: int | None
    paths: list[str]
    will_download: list[dict[str, Any]]
    not_returning: list[dict[str, Any]]
    blockers: list[str]
    policy: str
    release_types: list[str]
    version: str
    manifest: dict[str, Any]


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path)))


def _library_root(settings: Settings) -> Path:
    return _absolute(Path(settings.library_path or "."))


def _string(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _payload_artist_id(payload: object) -> int | None:
    if not isinstance(payload, dict):
        return None
    raw = payload.get("artist_id")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def _download_link_linked(db: Session) -> bool:
    return (
        db.scalar(select(Link.id).where(Link.key == DOWNLOAD_LINK_KEY).limit(1))
        is not None
    )


def _owned_albums(db: Session, artist_id: int) -> list[Album]:
    return list(
        db.scalars(
            select(Album)
            .where(
                Album.artist_id == artist_id,
                Album.status.in_(RESYNC_ALBUM_STATUSES),
            )
            .order_by(Album.id)
        ).all()
    )


def _safe_track_relative(root: Path, raw_path: str) -> Path | None:
    text = str(raw_path or "").strip().replace("\\", "/")
    if not text:
        return None
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    relative = Path(*parts)
    if relative.is_absolute():
        return None
    absolute = _absolute(root / relative)
    if absolute == root or not absolute.is_relative_to(root):
        return None
    return relative


def _track_size(track: Track) -> int | None:
    extra = track.extra
    if not isinstance(extra, dict):
        return None
    sources_list: list[dict[str, Any]] = [extra]
    quality = extra.get("quality")
    if isinstance(quality, dict):
        sources_list.append(quality)
    for source in sources_list:
        for key in _SIZE_KEYS:
            raw = source.get(key)
            if isinstance(raw, bool):
                continue
            if isinstance(raw, int) and raw >= 0:
                return raw
            if isinstance(raw, float) and raw >= 0 and raw.is_integer():
                return int(raw)
    return None


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )


def _manifest_version(manifest: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(manifest).encode("ascii")).hexdigest()


def _release_date_text(parsed: Any) -> str | None:
    isoformat = getattr(parsed, "isoformat", None)
    if callable(isoformat):
        return str(isoformat())
    return str(parsed) if parsed is not None else None


def _seed_discography(
    db: Session,
    artist: Artist,
    settings: Settings,
    discography: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if discography is not None:
        return [item for item in discography if isinstance(item, dict)]
    tidal_id = _string(artist.tidal_id)
    if not tidal_id:
        return []
    provider = source_for(db, settings)
    try:
        rows = provider.discography(tidal_id)
    finally:
        close = getattr(provider, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    if not isinstance(rows, list):
        return []
    return [item for item in rows if isinstance(item, dict)]


def _preview_release_allowed(
    artist: Artist,
    kind: str,
    release_date: Any,
    today: Any,
) -> bool:
    policy = str(artist.policy or "all").strip().lower()
    normalized_kind = sources.normalize_kind(kind)
    if policy == "future" and not bool(artist.monitored):
        release_types = {
            sources.normalize_kind(item)
            for item in (artist.release_types or [])
            if str(item or "").strip()
        }
        return (
            release_date is not None
            and release_date >= today
            and normalized_kind in release_types
        )
    return sources.release_allowed(artist, normalized_kind, release_date)


def _will_download(
    artist: Artist,
    discography: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    today = utcnow().date()
    by_tidal_id: dict[str, dict[str, Any]] = {}
    for summary in discography:
        tidal_id = str(summary.get("id") or "").strip()
        title = str(summary.get("title") or summary.get("name") or "").strip()
        if not tidal_id or not title:
            continue
        kind = sources.normalize_kind(summary.get("kind") or summary.get("type"))
        release_date = sources.parse_release_date(
            summary.get("date") or summary.get("release_date")
        )
        if not _preview_release_allowed(artist, kind, release_date, today):
            continue
        if release_date is not None and release_date > today:
            continue
        by_tidal_id[tidal_id] = {
            "tidal_id": tidal_id,
            "title": title,
            "kind": kind,
            "release_date": _release_date_text(release_date),
        }
    return [by_tidal_id[key] for key in sorted(by_tidal_id)]


def _not_returning(
    owned: list[Album],
    will_download: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return owned albums with no TIDAL match.

    This list is informational only: cleanup moves every owned album folder,
    whether or not its release is listed here.
    """
    tidal_ids = {str(item["tidal_id"]) for item in will_download}
    title_kinds_years = {
        (
            sources.normalize_title(str(item["title"])),
            sources.normalize_kind(str(item["kind"])),
            (
                parsed.year
                if (parsed := sources.parse_release_date(item.get("release_date")))
                is not None
                else None
            ),
        )
        for item in will_download
    }
    result: list[dict[str, Any]] = []
    for album in owned:
        if album.tidal_id and str(album.tidal_id) in tidal_ids:
            continue
        album_year = (
            int(album.release_date.year)
            if album.release_date is not None
            else None
        )
        key = (
            sources.normalize_title(album.title or ""),
            sources.normalize_kind(album.kind or "album"),
            album_year,
        )
        if key in title_kinds_years:
            continue
        result.append({"id": int(album.id), "title": str(album.title or "")})
    return result


def _active_download_exists(
    db: Session,
    artist_id: int,
    *,
    extra_tidal_ids: set[str] | None = None,
) -> bool:
    tidal_ids = {
        str(value)
        for value in db.scalars(
            select(Album.tidal_id).where(
                Album.artist_id == artist_id,
                Album.tidal_id.is_not(None),
            )
        ).all()
        if str(value).strip()
    }
    tidal_ids.update(
        str(value)
        for value in (extra_tidal_ids or set())
        if str(value).strip()
    )
    if not tidal_ids:
        return False
    statement = (
        select(Job.id)
        .where(
            Job.kind.in_(ACTIVE_DOWNLOAD_KINDS),
            Job.status.in_(ACTIVE_JOB_STATUSES),
            func.jsonb_extract_path_text(Job.payload, "tidal_id").in_(
                sorted(tidal_ids)
            ),
        )
        .limit(1)
    )
    return db.scalar(statement) is not None


def _cleanup_blocking_download_exists(
    db: Session,
    artist_id: int,
    *,
    extra_tidal_ids: set[str] | None = None,
) -> bool:
    tidal_ids = {
        str(value)
        for value in db.scalars(
            select(Album.tidal_id).where(
                Album.artist_id == artist_id,
                Album.tidal_id.is_not(None),
            )
        ).all()
        if str(value).strip()
    }
    tidal_ids.update(
        str(value)
        for value in (extra_tidal_ids or set())
        if str(value).strip()
    )
    if not tidal_ids:
        return False
    statement = (
        select(Job.id)
        .where(
            Job.kind.in_(ACTIVE_DOWNLOAD_KINDS),
            Job.status.in_(ACTIVE_JOB_STATUSES),
            or_(
                Job.status == "running",
                func.jsonb_extract_path_text(Job.extra, "phase") == "published",
            ),
            func.jsonb_extract_path_text(Job.payload, "tidal_id").in_(
                sorted(tidal_ids)
            ),
        )
        .limit(1)
    )
    return db.scalar(statement) is not None


def active_resync_exists(db: Session, artist_id: int) -> bool:
    """Return whether a queued, running or paused re-sync exists."""
    statement = (
        select(Job.id)
        .where(
            Job.kind == "artist_resync",
            Job.status.in_(("queued", "running", "paused")),
            func.jsonb_extract_path_text(Job.payload, "artist_id")
            == str(artist_id),
        )
        .limit(1)
    )
    return db.scalar(statement) is not None


def _active_sync_exists(
    db: Session, artist_id: int, *, exclude_job_id: int | None = None
) -> bool:
    conditions: list[Any] = [
        Job.kind.in_(SYNC_JOB_KINDS),
        Job.status.in_(ACTIVE_JOB_STATUSES),
        func.jsonb_extract_path_text(Job.payload, "artist_id") == str(artist_id),
    ]
    if exclude_job_id is not None:
        conditions.append(Job.id != exclude_job_id)
    return db.scalar(select(Job.id).where(*conditions).limit(1)) is not None


def _cross_artist_conflicts(
    db: Session, artist_id: int, will_download: list[dict[str, Any]]
) -> list[str]:
    tidal_ids = [str(item["tidal_id"]) for item in will_download]
    if not tidal_ids:
        return []
    titles = {str(item["tidal_id"]): str(item["title"]) for item in will_download}
    rows = db.execute(
        select(Album.tidal_id, Album.artist_id).where(
            Album.tidal_id.in_(tidal_ids),
            Album.artist_id != artist_id,
        )
    ).all()
    blockers: list[str] = []
    seen: set[str] = set()
    for tidal_id, _other_artist_id in rows:
        key = str(tidal_id)
        if key in seen:
            continue
        seen.add(key)
        blockers.append(
            f"TIDAL release {titles.get(key, key)} ({key}) already belongs to another artist."
        )
    return sorted(blockers)


def _folder_scan(folder: Path) -> tuple[list[str], list[str], bool]:
    """Return regular file relatives, offending entries, and existence flag."""
    if not folder.exists() or folder.is_symlink() or not folder.is_dir():
        return [], [], False
    files: list[str] = []
    bad: list[str] = []
    stack: list[tuple[Path, Path]] = [(folder, Path())]
    while stack:
        current, prefix = stack.pop()
        try:
            entries = sorted(
                os.scandir(current), key=lambda item: item.name
            )
        except OSError:
            return files, bad + [prefix.as_posix() or "."], True
        for entry in entries:
            relative = prefix / entry.name
            relative_text = relative.as_posix()
            try:
                if entry.is_symlink():
                    bad.append(relative_text)
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append((Path(entry.path), relative))
                    continue
                if entry.is_file(follow_symlinks=False):
                    files.append(relative_text)
                    continue
            except OSError:
                bad.append(relative_text)
                continue
            bad.append(relative_text)
    return sorted(files), sorted(bad), True


def _other_album_tracks(
    db: Session, album_id: int, root: Path
) -> list[tuple[int, Path]]:
    rows = db.execute(
        select(Track.album_id, Track.path).where(Track.album_id != album_id)
    ).all()
    result: list[tuple[int, Path]] = []
    for other_album_id, raw_path in rows:
        relative = _safe_track_relative(root, str(raw_path))
        if relative is not None:
            result.append((int(other_album_id), relative))
    return result


def _folder_blocker(folder: str, names: list[str]) -> str:
    examples = ", ".join(sorted(set(names))[:3]) or "."
    return (
        f"{folder} also contains other files (e.g. {examples}); "
        "move them before re-syncing"
    )


def _manifest_entries(
    root: Path,
    folder: Path,
    *,
    prefix: str,
    files: list[str] | None = None,
) -> list[dict[str, str]]:
    if files is None:
        files, _bad, exists = _folder_scan(folder)
        if not exists:
            return []
    entries: list[dict[str, str]] = []
    for relative in sorted(files):
        target = folder / Path(relative)
        entries.append(
            {
                "relpath": relative,
                "fingerprint": recycle.file_version(root, target),
            }
        )
    return entries


def _symlink_ancestors(root: Path, folder_abs: Path) -> list[str]:
    bad: list[str] = []
    current = root
    try:
        relative = folder_abs.relative_to(root)
    except ValueError:
        return bad
    for part in relative.parts:
        current = current / part
        try:
            if current.is_symlink():
                bad.append(part)
        except OSError:
            bad.append(part)
    return bad


def _album_manifest_entries(
    db: Session,
    root: Path,
    album: Album,
    album_dir: str,
    tracks: list[Track],
    allowed_track_paths: set[str],
) -> tuple[list[dict[str, str]], list[str]]:
    blockers: list[str] = []
    for track in tracks:
        relative = _safe_track_relative(root, str(track.path or ""))
        if relative is None:
            blockers.append(
                f"{album.title} has an unsafe track path: {track.path}"
            )
    folder_text = album_dir or "."
    if not album_dir or album_dir in (".", ""):
        blockers.append(_folder_blocker(folder_text, [str(track.path) for track in tracks]))
        return [], blockers
    folder_rel = Path(album_dir)
    if (
        folder_rel.is_absolute()
        or any(part in ("", ".", "..") for part in folder_rel.parts)
        or recycle.RECYCLE_DIR_NAME in folder_rel.parts
    ):
        blockers.append(_folder_blocker(folder_text, [album_dir]))
        return [], blockers
    folder_abs = _absolute(root / folder_rel)
    if folder_abs == root or not folder_abs.is_relative_to(root):
        blockers.append(_folder_blocker(folder_text, [album_dir]))
        return [], blockers
    symlink_parts = _symlink_ancestors(root, folder_abs)
    if symlink_parts:
        blockers.append(_folder_blocker(folder_text, [album_dir]))
        return [], blockers
    files, bad, exists = _folder_scan(folder_abs)
    if not exists:
        blockers.append(f"{folder_text} is missing from the library")
        return [], blockers
    offending = list(bad)
    for relpath in files:
        library_relative = (folder_rel / relpath).as_posix()
        if library_relative in allowed_track_paths:
            continue
        if _is_allowed_sidecar(relpath):
            continue
        offending.append(relpath)
    for _other_album_id, other_relative in _other_album_tracks(
        db, int(album.id), root
    ):
        other_abs = _absolute(root / other_relative)
        if other_abs == folder_abs or folder_abs in other_abs.parents:
            try:
                offending.append(other_abs.relative_to(folder_abs).as_posix())
            except ValueError:
                offending.append(other_relative.as_posix())
    if offending:
        blockers.append(_folder_blocker(folder_text, offending))
    try:
        entries = _manifest_entries(root, folder_abs, prefix=folder_text, files=files)
    except (OSError, ValueError) as exc:
        blockers.append(f"Could not fingerprint {folder_text}: {exc}")
        entries = []
    return entries, blockers


def _preview_blockers(
    db: Session,
    artist: Artist,
    settings: Settings,
    owned_albums: list[Album],
    will_download: list[dict[str, Any]],
    folder_blockers: list[str],
) -> list[str]:
    blockers: list[str] = []
    artist_id = int(artist.id)
    if not _string(artist.tidal_id):
        blockers.append("Link this artist to TIDAL first")
    if not bool(settings.downloads_enabled):
        blockers.append("Downloads are disabled in Settings.")
    if not _download_link_linked(db):
        blockers.append(
            "Link the shared TIDAL download account in Settings before re-syncing."
        )
    if not will_download:
        blockers.append(
            f"No TIDAL releases for {artist.name} match its release policy."
        )
    blockers.extend(_cross_artist_conflicts(db, artist_id, will_download))
    download_tids = {str(item["tidal_id"]) for item in will_download}
    if _active_download_exists(db, artist_id, extra_tidal_ids=download_tids):
        blockers.append(
            f"A download for {artist.name} is still in progress. Wait for it to finish."
        )
    if _active_sync_exists(db, artist_id):
        blockers.append(
            f"A sync for {artist.name} is already in progress. Wait for it to finish."
        )
    if not owned_albums:
        blockers.append(
            f"Nothing by {artist.name} in the library to re-sync."
        )
    blockers.extend(folder_blockers)
    return blockers


def build_preview(
    db: Session,
    artist: Artist,
    settings: Settings,
    *,
    discography: list[dict[str, Any]] | None = None,
) -> ResyncPreview:
    """Return what a re-sync would move and download for ``artist``."""
    root = _library_root(settings)
    owned = _owned_albums(db, int(artist.id))
    album_ids = [int(album.id) for album in owned]
    tracks_by_album: dict[int, list[Track]] = {album_id: [] for album_id in album_ids}
    all_tracks: list[Track] = []
    if album_ids:
        track_rows = db.scalars(
            select(Track)
            .where(Track.album_id.in_(album_ids))
            .order_by(Track.id)
        ).all()
        for track in track_rows:
            tracks_by_album[int(track.album_id)].append(track)
            all_tracks.append(track)

    allowed_track_paths: set[str] = set()
    for track in all_tracks:
        relative = _safe_track_relative(root, str(track.path or ""))
        if relative is not None:
            allowed_track_paths.add(relative.as_posix())

    manifest_albums: list[dict[str, Any]] = []
    folder_blockers: list[str] = []
    paths: list[str] = []
    for album in owned:
        album_id = int(album.id)
        album_dir = album_dir_for(db, album_id) or ""
        entries, blockers = _album_manifest_entries(
            db,
            root,
            album,
            album_dir,
            tracks_by_album.get(album_id, []),
            allowed_track_paths,
        )
        folder_blockers.extend(blockers)
        manifest_albums.append(
            {
                "album_id": album_id,
                "dir": album_dir,
                "entries": entries,
            }
        )
        if album_dir and album_dir not in paths:
            paths.append(album_dir)

    discography_rows = _seed_discography(db, artist, settings, discography)
    will_download = _will_download(artist, discography_rows)
    not_returning = _not_returning(owned, will_download)
    manifest_downloads = [
        {
            "tidal_id": str(item["tidal_id"]),
            "title": str(item["title"]),
            "kind": str(item["kind"]),
            "release_date": item.get("release_date"),
        }
        for item in will_download
    ]
    policy = str(artist.policy or "all")
    release_types = [str(item) for item in (artist.release_types or [])]
    manifest = {
        "artist_id": int(artist.id),
        "tidal_id": _string(artist.tidal_id),
        "policy": policy,
        "release_types": release_types,
        "albums": manifest_albums,
        "downloads": manifest_downloads,
    }
    version = _manifest_version(manifest)

    sizes = [_track_size(track) for track in all_tracks]
    total_bytes: int | None
    if not sizes or any(size is None for size in sizes):
        total_bytes = None
    else:
        total_bytes = sum(size for size in sizes if size is not None)
    return ResyncPreview(
        albums=len(owned),
        tracks=len(all_tracks),
        bytes=total_bytes,
        paths=paths[:MAX_PREVIEW_PATHS],
        will_download=will_download,
        not_returning=not_returning,
        blockers=_preview_blockers(
            db,
            artist,
            settings,
            owned,
            will_download,
            folder_blockers,
        ),
        policy=policy,
        release_types=release_types,
        version=version,
        manifest=manifest,
    )


def _job_extra(job: Job) -> dict[str, Any]:
    return dict(job.extra) if isinstance(job.extra, dict) else {}


def _manifest(extra: dict[str, Any]) -> dict[str, Any]:
    raw = extra.get("manifest")
    if not isinstance(raw, dict):
        raise ResyncJobError("Re-sync manifest is missing")
    albums = raw.get("albums")
    downloads = raw.get("downloads")
    if not isinstance(albums, list) or not isinstance(downloads, list):
        raise ResyncJobError("Re-sync manifest is malformed")
    return raw


def _manifest_download_ids(manifest: dict[str, Any]) -> set[str]:
    result: set[str] = set()
    for item in manifest.get("downloads") or []:
        if not isinstance(item, dict):
            continue
        tidal_id = _string(item.get("tidal_id"))
        if tidal_id:
            result.add(tidal_id)
    return result


def _done_album_ids(extra: dict[str, Any]) -> set[int]:
    raw = extra.get("done_album_ids")
    if not isinstance(raw, list):
        return set()
    result: set[int] = set()
    for item in raw:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            result.add(item)
        elif isinstance(item, str) and item.strip().isdigit():
            result.add(int(item.strip()))
    return result


def _assert_claim(db: Session, job: Job) -> None:
    row = db.execute(
        select(Job.status, Job.claim_token)
        .where(Job.id == job.id)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if row is None:
        raise JobStopped("missing")
    status = str(row.status or "").strip().lower()
    if status != "running" or row.claim_token != job.claim_token:
        raise JobStopped(status)


def _lock_running_job(db: Session, job: Job) -> Job:
    expected_token = job.claim_token
    row = db.execute(
        select(Job)
        .where(Job.id == job.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if row is None:
        db.rollback()
        raise JobStopped("missing")
    status = str(row.status or "").strip().lower()
    if status != "running" or row.claim_token != expected_token:
        db.rollback()
        raise JobStopped(status)
    return row


def _defer_job(db: Session, job: Job) -> None:
    row = _lock_running_job(db, job)
    row.status = "queued"
    row.attempts = max(0, int(row.attempts or 0) - 1)
    row.claim_token = None
    row.heartbeat_at = None
    row.started_at = None
    row.finished_at = None
    row.error = None
    row.next_run = utcnow() + RESYNC_DEFER
    db.commit()


def _verify_manifest_folder(
    root: Path,
    album_dir: str,
    expected_entries: list[dict[str, Any]],
) -> Path:
    folder_rel = Path(album_dir)
    folder_abs = _absolute(root / folder_rel)
    files, bad, exists = _folder_scan(folder_abs)
    if (
        not exists
        or bad
        or _symlink_ancestors(root, folder_abs)
        or folder_abs.is_symlink()
        or not folder_abs.is_dir()
    ):
        raise ResyncJobError(
            f"Album folder {album_dir} changed since preview; run re-sync again."
        )
    try:
        current = _manifest_entries(
            root, folder_abs, prefix=album_dir, files=files
        )
    except (OSError, ValueError) as exc:
        raise ManifestChangedError(
            f"Album folder {album_dir} changed since preview; run re-sync again."
        ) from exc
    expected = sorted(
        (
            {
                "relpath": str(item.get("relpath") or ""),
                "fingerprint": str(item.get("fingerprint") or ""),
            }
            for item in expected_entries
            if isinstance(item, dict)
        ),
        key=lambda item: item["relpath"],
    )
    if current != expected:
        raise ManifestChangedError(
            f"Album folder {album_dir} changed since preview; run re-sync again."
        )
    return folder_abs


def _recycle_album_dir(
    root: Path,
    job_id: int,
    album_id: int,
    album_dir: str,
) -> None:
    op_id = f"resync:{job_id}:{album_id}"
    if recycle.find(root, op_id) is not None:
        return
    source = _absolute(root / Path(album_dir))
    if not source.exists() or source.is_symlink() or not source.is_dir():
        raise ResyncJobError(
            f"Album folder {album_dir} changed since preview; run re-sync again."
        )
    recycle.move(root, source, op_id=op_id)


def _lock_open_reviews(
    db: Session, album_id: int, track_ids: list[int]
) -> None:
    conditions: list[Any] = [ReviewItem.album_id == album_id]
    if track_ids:
        conditions.append(ReviewItem.track_id.in_(track_ids))
    list(
        db.scalars(
            select(ReviewItem)
            .where(
                ReviewItem.status == "open",
                or_(*conditions),
            )
            .order_by(ReviewItem.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )


def _reset_listens(db: Session, track_ids: list[int]) -> None:
    if not track_ids:
        return
    listens = list(
        db.scalars(
            select(Listen)
            .where(Listen.track_id.in_(track_ids))
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )
    for listen in listens:
        listen.match_status = "pending"
        listen.track_id = None
        extra = dict(listen.extra) if isinstance(listen.extra, dict) else {}
        extra["match_attempts"] = 0
        extra.pop("match_catalog_rev", None)
        listen.extra = extra
    if listens:
        db.flush()


def _delete_album_rows(db: Session, tracks: list[Track], album: Album) -> None:
    for track in tracks:
        db.delete(track)
    db.flush()
    db.delete(album)
    db.flush()


def _rescan_removed_dirs(
    db: Session,
    job: Job,
    settings: Settings,
    root: Path,
) -> None:
    del db
    provider: PlexLibraryProvider | None = library_provider_for(settings)
    if provider is None:
        return
    extra = _job_extra(job)
    raw_dirs = extra.get("removed_album_dirs")
    if not isinstance(raw_dirs, list):
        return
    for item in raw_dirs:
        if not isinstance(item, str) or not item.strip():
            continue
        relative = Path(item.strip())
        local = _absolute(root / relative)
        try:
            plex_path = _plex_album_path(local, relative, settings)
            provider.scan_album(plex_path)
        except Exception as exc:
            monitor._record_warning(
                job,
                f"Plex scan failed for {item}: {type(exc).__name__}: {exc}",
            )


def _changed_message(album_dir: str) -> str:
    return f"Album folder {album_dir} changed since preview; run re-sync again."


def _fail_running(db: Session, running: Job, exc: Exception) -> NoReturn:
    running.status = "failed"
    running.finished_at = utcnow()
    running.error = str(exc)
    running.claim_token = None
    db.commit()
    raise exc


def _fail_job(db: Session, job: Job, exc: Exception) -> NoReturn:
    running = _lock_running_job(db, job)
    _fail_running(db, running, exc)


def _source_folder_exists(root: Path, album_dir: str) -> bool:
    return os.path.lexists(os.fspath(_absolute(root / Path(album_dir))))


def _revalidate_cleanup(
    db: Session,
    settings: Settings,
    artist_id: int,
    manifest: dict[str, Any],
) -> Artist:
    if not bool(settings.downloads_enabled):
        raise ResyncJobError("Downloads are disabled in Settings.")
    if not _download_link_linked(db):
        raise ResyncJobError(
            "Link the shared TIDAL download account in Settings before re-syncing."
        )
    artist = monitor._fresh_artist(db, artist_id)
    if artist is None or not bool(artist.monitored):
        raise ResyncJobError("Artist is no longer monitored")
    if _string(artist.tidal_id) != _string(manifest.get("tidal_id")):
        raise ResyncJobError(
            "Artist TIDAL link changed since preview; run re-sync again."
        )
    policy = str(artist.policy or "all")
    release_types = [str(item) for item in (artist.release_types or [])]
    if policy != str(manifest.get("policy") or "all"):
        raise ResyncJobError("Artist release policy changed since preview; run re-sync again.")
    if release_types != [
        str(item) for item in (manifest.get("release_types") or [])
    ]:
        raise ResyncJobError("Artist release policy changed since preview; run re-sync again.")
    return artist


def _expected_track_relpaths(entries: list[Any]) -> set[str]:
    result: set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            continue
        relpath = str(item.get("relpath") or "")
        if relpath and not _is_allowed_sidecar(relpath):
            result.add(relpath)
    return result


def _verify_album_tracks(
    db: Session,
    root: Path,
    artist_id: int,
    album_id: int,
    album_dir: str,
    entries: list[Any],
) -> Album:
    album = db.execute(
        select(Album)
        .where(Album.id == album_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if album is None:
        raise ManifestChangedError(_changed_message(album_dir))
    if int(album.artist_id) != artist_id:
        raise ManifestChangedError(_changed_message(album_dir))
    status = str(album.status or "").strip().lower()
    if status not in RESYNC_ALBUM_STATUSES:
        raise ManifestChangedError(_changed_message(album_dir))
    tracks = list(
        db.scalars(
            select(Track)
            .where(Track.album_id == album_id)
            .order_by(Track.id)
            .execution_options(populate_existing=True)
        ).all()
    )
    folder_rel = Path(album_dir)
    current: set[str] = set()
    for track in tracks:
        relative = _safe_track_relative(root, str(track.path or ""))
        if relative is None:
            raise ManifestChangedError(_changed_message(album_dir))
        try:
            under = relative.relative_to(folder_rel)
        except ValueError as exc:
            raise ManifestChangedError(_changed_message(album_dir)) from exc
        current.add(under.as_posix())
    if current != _expected_track_relpaths(entries):
        raise ManifestChangedError(_changed_message(album_dir))
    return album


def _reserve_downloads(
    db: Session,
    artist_id: int,
    manifest: dict[str, Any],
) -> list[int]:
    downloads = sorted(
        (
            item
            for item in manifest.get("downloads") or []
            if isinstance(item, dict)
        ),
        key=lambda item: str(item.get("tidal_id") or ""),
    )
    reserved: list[int] = []
    seen: set[str] = set()
    for item in downloads:
        tidal_id = _string(item.get("tidal_id"))
        title = str(item.get("title") or "").strip()
        if not tidal_id or not title or tidal_id in seen:
            continue
        seen.add(tidal_id)
        other = db.scalar(
            select(Album.id)
            .where(Album.tidal_id == tidal_id, Album.artist_id != artist_id)
            .order_by(Album.id)
            .limit(1)
        )
        if other is not None:
            raise ResyncJobError(
                f"TIDAL release {title} ({tidal_id}) already belongs to another artist."
            )
        album = db.scalar(
            select(Album)
            .where(Album.tidal_id == tidal_id)
            .order_by(Album.id)
            .limit(1)
            .execution_options(populate_existing=True)
        )
        if album is not None and int(album.artist_id) != artist_id:
            raise ResyncJobError(
                f"TIDAL release {title} ({tidal_id}) already belongs to another artist."
            )
        normalized_title = sources.normalize_title(title)
        normalized_kind = sources.normalize_kind(item.get("kind"))
        release_date = sources.parse_release_date(item.get("release_date"))
        if album is None:
            candidates = list(
                db.scalars(
                    select(Album)
                    .where(
                        Album.artist_id == artist_id,
                        Album.tidal_id.is_(None),
                        Album.status == "wanted",
                    )
                    .order_by(Album.id)
                    .execution_options(populate_existing=True)
                ).all()
            )
            for candidate in candidates:
                if sources.normalize_title(candidate.title or "") != normalized_title:
                    continue
                if sources.normalize_kind(candidate.kind or "album") != normalized_kind:
                    continue
                album = candidate
                album.tidal_id = tidal_id
                if album.release_date is None and release_date is not None:
                    album.release_date = release_date
                if not album.kind:
                    album.kind = normalized_kind
                db.flush()
                break
        if album is None:
            db.execute(
                pg_insert(Album)
                .values(
                    artist_id=artist_id,
                    title=title,
                    tidal_id=tidal_id,
                    release_date=release_date,
                    kind=normalized_kind,
                    status="wanted",
                    extra={},
                )
                .on_conflict_do_nothing(index_elements=["tidal_id"])
            )
            db.flush()
            album = db.scalar(
                select(Album)
                .where(Album.tidal_id == tidal_id)
                .order_by(Album.id)
                .limit(1)
                .execution_options(populate_existing=True)
            )
            if album is None:
                raise ResyncJobError(
                    f"Could not reserve TIDAL release {title} ({tidal_id})."
                )
            if int(album.artist_id) != artist_id:
                raise ResyncJobError(
                    f"TIDAL release {title} ({tidal_id}) already belongs to another artist."
                )
        reserved.append(int(album.id))
    return reserved


def _discography_ids(
    db: Session,
    settings: Settings,
    artist: Artist,
) -> set[str] | None:
    tidal_id = _string(artist.tidal_id)
    if tidal_id is None:
        raise ResyncJobError("Link this artist to TIDAL first")
    provider = source_for(db, settings)
    try:
        rows = provider.discography(tidal_id)
    finally:
        close = getattr(provider, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    if not isinstance(rows, list):
        return None
    return {
        str(item.get("id") or "").strip()
        for item in rows
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    }


def _preflight_cleanup(
    db: Session,
    job: Job,
    settings: Settings,
    artist_id: int,
    artist: Artist,
    manifest: dict[str, Any],
    root: Path,
) -> bool:
    extra = _job_extra(job)
    expected_version = _string(extra.get("expected_version"))
    if expected_version is None or expected_version != _manifest_version(manifest):
        raise ResyncJobError(
            "Re-sync version does not match the manifest; run re-sync again."
        )
    if _string(artist.tidal_id) != _string(manifest.get("tidal_id")):
        raise ResyncJobError(
            "Artist TIDAL link changed since preview; run re-sync again."
        )
    job_id = int(job.id)
    done_ids = _done_album_ids(extra)
    albums = sorted(
        (
            item
            for item in manifest.get("albums") or []
            if isinstance(item, dict)
        ),
        key=lambda item: int(item.get("album_id") or 0),
    )
    for entry in albums:
        album_id = int(entry.get("album_id") or 0)
        if not album_id or album_id in done_ids:
            continue
        album_dir = str(entry.get("dir") or "")
        entries = list(entry.get("entries") or [])
        _verify_album_tracks(
            db, root, artist_id, album_id, album_dir, entries
        )
        op_id = f"resync:{job_id}:{album_id}"
        if recycle.find(root, op_id) is not None:
            if _source_folder_exists(root, album_dir):
                raise ManifestChangedError(_changed_message(album_dir))
        else:
            _verify_manifest_folder(root, album_dir, entries)

    try:
        discography_ids = _discography_ids(db, settings, artist)
    except (TidalProviderError, ProviderBlocked):
        _defer_job(db, job)
        return False
    except Exception:
        _defer_job(db, job)
        return False
    if discography_ids is None:
        _defer_job(db, job)
        return False
    required = sorted(_manifest_download_ids(manifest))
    missing = [tidal_id for tidal_id in required if tidal_id not in discography_ids]
    if missing:
        raise ResyncJobError(
            f"TIDAL no longer has release(s) {', '.join(missing)}; "
            "run re-sync again."
        )

    reserved_ids = _reserve_downloads(db, artist_id, manifest)
    running = _lock_running_job(db, job)
    current_extra = _job_extra(running)
    current_extra["reserved_album_ids"] = reserved_ids
    running.extra = current_extra
    db.commit()
    return True


def _run_cleanup(
    db: Session,
    job: Job,
    settings: Settings,
    artist_id: int,
) -> bool:
    extra = _job_extra(job)
    manifest = _manifest(extra)
    job_id = int(job.id)
    root = _library_root(settings)
    done_ids = _done_album_ids(extra)
    monitor.lock_artist(db, artist_id)
    try:
        artist = _revalidate_cleanup(db, settings, artist_id, manifest)
        _assert_claim(db, job)
        if _cleanup_blocking_download_exists(
            db, artist_id, extra_tidal_ids=_manifest_download_ids(manifest)
        ) or _active_sync_exists(db, artist_id, exclude_job_id=job_id):
            _defer_job(db, job)
            return False
        if not done_ids:
            if not _preflight_cleanup(
                db, job, settings, artist_id, artist, manifest, root
            ):
                return False
            loaded = db.get(Job, job_id)
            if loaded is not None:
                job = loaded
    except ResyncJobError as exc:
        _fail_job(db, job, exc)

    albums = sorted(
        (
            item
            for item in manifest.get("albums") or []
            if isinstance(item, dict)
        ),
        key=lambda item: int(item.get("album_id") or 0),
    )
    moved_any = bool(done_ids)
    if not moved_any:
        for entry in albums:
            candidate_id = int(entry.get("album_id") or 0)
            if candidate_id and (
                recycle.find(root, f"resync:{job_id}:{candidate_id}") is not None
            ):
                moved_any = True
                break

    for entry in albums:
        album_id = int(entry.get("album_id") or 0)
        if not album_id or album_id in done_ids:
            continue
        album_dir = str(entry.get("dir") or "")
        entries = list(entry.get("entries") or [])
        _assert_claim(db, job)
        previous_track_ids = [
            int(value)
            for value in db.scalars(
                select(Track.id).where(Track.album_id == album_id).order_by(Track.id)
            ).all()
        ]
        _lock_open_reviews(db, album_id, previous_track_ids)
        monitor.lock_artist(db, artist_id)
        if album_dir:
            album_lock(db, normalize_album_dir(album_dir))
        running = _lock_running_job(db, job)
        op_id = f"resync:{job_id}:{album_id}"
        try:
            _verify_album_tracks(
                db, root, artist_id, album_id, album_dir, entries
            )
            if recycle.find(root, op_id) is not None:
                if _source_folder_exists(root, album_dir):
                    raise ManifestChangedError(_changed_message(album_dir))
                moved_any = True
            else:
                folder = _verify_manifest_folder(
                    root, album_dir, entries
                )
                recycle.move(root, folder, op_id=op_id)
                moved_any = True
        except ResyncJobError as exc:
            if not moved_any:
                _fail_running(db, running, exc)
            label = album_dir or f"album {album_id}"
            monitor._record_warning(running, f"Skipped {label}: {exc}")
            job = running
            control.checkpoint(db, job)
            continue

        album = db.execute(
            select(Album)
            .where(Album.id == album_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if album is not None:
            tracks = list(
                db.execute(
                    select(Track)
                    .where(Track.album_id == album_id)
                    .order_by(Track.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                .scalars()
                .all()
            )
            _reset_listens(db, [int(track.id) for track in tracks])
            _delete_album_rows(db, tracks, album)

        reserved_ids: list[int] | None = None
        try:
            reserved_ids = _reserve_downloads(db, artist_id, manifest)
        except ResyncJobError as exc:
            if not moved_any:
                _fail_running(db, running, exc)
            label = album_dir or f"album {album_id}"
            monitor._record_warning(running, f"Skipped {label}: {exc}")
        current_extra = _job_extra(running)
        if reserved_ids is not None:
            current_extra["reserved_album_ids"] = reserved_ids
        done_list = list(current_extra.get("done_album_ids") or [])
        if album_id not in done_list:
            done_list.append(album_id)
        current_extra["done_album_ids"] = done_list
        removed_dirs = list(current_extra.get("removed_album_dirs") or [])
        if album_dir and album_dir not in removed_dirs:
            removed_dirs.append(album_dir)
        current_extra["removed_album_dirs"] = removed_dirs
        running.extra = current_extra
        job = running
        control.checkpoint(db, job)

    _rescan_removed_dirs(db, job, settings, root)

    monitor.lock_artist(db, artist_id)
    current_extra = _job_extra(job)
    current_extra["stage"] = "sync"
    job.extra = current_extra
    enqueue(db, "listen_match", None, {}, priority=PRIORITY["backfill"])
    control.checkpoint(db, job)
    return True


def _record_sync_counts(job: Job, counts: dict[str, int]) -> None:
    extra = _job_extra(job)
    extra["sync_counts"] = counts
    info = list(extra.get("info") or [])
    summary = (
        f"Queued {counts.get('queued', 0)} download(s) for re-sync; "
        f"{counts.get('skipped', 0)} skipped as already covered"
    )
    if summary not in info:
        info.append(summary)
    extra["info"] = info
    job.extra = extra


def _link_release_for_sync(
    db: Session, artist_id: int, tidal_id: str, album: Album
) -> None:
    release = db.scalar(
        select(Release)
        .where(Release.artist_id == artist_id, Release.tidal_id == tidal_id)
        .order_by(Release.id)
        .limit(1)
    )
    if release is None:
        return
    release.album_id = album.id
    if release.status not in ("announced", "not_on_tidal"):
        release.status = "queued"


def _run_sync(
    db: Session,
    job: Job,
    settings: Settings,
    artist_id: int,
) -> None:
    del settings
    extra = _job_extra(job)
    manifest = _manifest(extra)
    job_id = int(job.id)
    downloads = sorted(
        (
            item
            for item in manifest.get("downloads") or []
            if isinstance(item, dict)
        ),
        key=lambda item: str(item.get("tidal_id") or ""),
    )
    counts = {
        "albums": len(downloads),
        "queued": 0,
        "skipped": 0,
        "available": 0,
        "downloaded": 0,
        "superseded": 0,
        "announced": 0,
    }
    reserved_ids: list[int] = []
    raw_reserved = extra.get("reserved_album_ids")
    if isinstance(raw_reserved, list):
        for item in raw_reserved:
            if isinstance(item, bool):
                continue
            if isinstance(item, int):
                reserved_ids.append(item)
            elif isinstance(item, str) and item.strip().isdigit():
                reserved_ids.append(int(item.strip()))
    for album_id in reserved_ids:
        album = db.scalar(
            select(Album)
            .where(Album.id == album_id)
            .order_by(Album.id)
            .limit(1)
            .execution_options(populate_existing=True)
        )
        if album is None:
            continue
        tidal_id = _string(album.tidal_id)
        if not tidal_id:
            continue
        if int(album.artist_id) != artist_id:
            monitor._record_warning(
                job,
                f"Skipped TIDAL release {tidal_id}: it belongs to another artist",
            )
            counts["skipped"] += 1
            continue
        _link_release_for_sync(db, artist_id, tidal_id, album)
        download_job = enqueue(
            db,
            "download",
            None,
            {"tidal_id": tidal_id},
            priority=PRIORITY["backfill"],
        )
        download_extra = (
            dict(download_job.extra)
            if isinstance(download_job.extra, dict)
            else {}
        )
        download_extra["resync_job_id"] = job_id
        download_extra["resync_album_id"] = int(album.id)
        download_job.extra = download_extra
        db.flush()
        counts["queued"] += 1

    row = _lock_running_job(db, job)
    _record_sync_counts(row, counts)
    extra = _job_extra(row)
    extra["stage"] = "done"
    row.extra = extra
    row.heartbeat_at = utcnow()
    db.commit()


def handle(db: Session, job: Job, settings: Settings) -> None:
    """Execute one artist re-sync job."""
    kind = str(job.kind or "").strip().lower()
    if kind != "artist_resync":
        raise ResyncJobError(f"Unsupported re-sync job kind: {job.kind!r}")
    payload = job.payload if isinstance(job.payload, dict) else {}
    artist_id = _payload_artist_id(payload)
    if artist_id is None:
        raise ResyncJobError("artist_resync requires payload.artist_id")
    extra = _job_extra(job)
    stage = str(extra.get("stage") or "cleanup").strip().lower()
    if stage == "cleanup":
        if not _run_cleanup(db, job, settings, artist_id):
            return
        extra = _job_extra(job)
        stage = str(extra.get("stage") or "").strip().lower()
        if stage != "sync":
            return
    if stage == "sync":
        _run_sync(db, job, settings, artist_id)


__all__ = [
    "ResyncJobError",
    "ResyncPreview",
    "build_preview",
    "handle",
]
