"""Monitoring, availability polling, maintenance and link health jobs."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from musicbuddy.calendar import polling, singles, sources
from musicbuddy.core import approvals, recycle
from musicbuddy.core.config import Settings
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.notify import notify
from musicbuddy.core.security import utcnow
from musicbuddy.core.settings_store import AppSettings
from musicbuddy.core.settings_store import load as load_app_settings
from musicbuddy.db.music import Album, Artist, Job, Notification, Release
from musicbuddy.jobs import control
from musicbuddy.jobs.control import JobStopped
from musicbuddy.jobs.dispatch import enqueue
from musicbuddy.jobs.registry import PRIORITY
from musicbuddy.providers.listenbrainz import (
    FreshReleasesProvider,
)
from musicbuddy.providers.listenbrainz import (
    provider_for as listenbrainz_provider_for,
)
from musicbuddy.providers.musicbrainz import (
    MusicBrainzProvider,
)
from musicbuddy.providers.musicbrainz import (
    provider_for as musicbrainz_provider_for,
)
from musicbuddy.providers.tidal import SourceProvider, TidalProviderError, source_for
from musicbuddy.providers.tidal.matching import ArtistNameMatch, artist_name_key

_URL_RE = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*://|/)[^\s\"'<>]+")
_USERINFO_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@")
DISCOGRAPHY_CHECKPOINT_EVERY = 25
TIDAL_UNLINKED_BACKOFF = timedelta(hours=6)
TIDAL_UNLINKED_REASON = "tidal_unlinked"


class MonitorJobError(RuntimeError):
    """Raised when a monitor job cannot be handled."""


def _scrub_url(match: re.Match[str]) -> str:
    value = match.group(0)
    value = _USERINFO_RE.sub(r"\1***@", value)
    cut = min((index for index in (value.find("?"), value.find("#")) if index != -1), default=-1)
    if cut != -1:
        return value[:cut] + "?***"
    return value


def _safe_error(exc: Exception) -> str:
    message = str(exc).strip()
    if message:
        message = message.splitlines()[0]
    text = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    text = _URL_RE.sub(_scrub_url, text)
    if len(text) > 500:
        text = text[:497] + "..."
    return text


def _close_provider(provider: Any) -> None:
    close = getattr(provider, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def artist_lock_key(artist_id: int) -> int:
    digest = hashlib.sha256(f"artist:{artist_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def lock_artist(db: Session, artist_id: int) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": artist_lock_key(artist_id)},
    )


_artist_lock_key = artist_lock_key
_lock_artist = lock_artist


def _fresh_artist(db: Session, artist_id: int) -> Artist | None:
    return db.scalar(
        select(Artist)
        .where(Artist.id == artist_id)
        .execution_options(populate_existing=True)
    )


def artist_name_index(db: Session) -> tuple[dict[str, int], int]:
    """Count normalized library artist names and track the highest artist id."""
    counts: dict[str, int] = {}
    high_water = 0
    rows = db.execute(select(Artist.id, Artist.name)).all()
    for raw_id, name in rows:
        artist_id = int(raw_id)
        key = artist_name_key(name)
        counts[key] = counts.get(key, 0) + 1
        if artist_id > high_water:
            high_water = artist_id
    return counts, high_water


def apply_artist_match(
    db: Session,
    artist_id: int,
    expected_name: str,
    expected_mbid: str | None,
    match: ArtistNameMatch,
    *,
    name_index: tuple[dict[str, int], int] | None = None,
) -> str:
    """Apply one high-confidence artist name match without committing."""
    if match.reason != "matched":
        return str(match.reason)
    raw_tidal_id = match.tidal_id
    tidal_id = raw_tidal_id.strip() if isinstance(raw_tidal_id, str) else ""
    wanted_key = artist_name_key(expected_name)
    if not tidal_id or not wanted_key:
        return "no_match"

    lock_artist(db, artist_id)
    approvals.lock_artist_identity(db, expected_name, tidal_id)
    artist = db.execute(
        select(Artist)
        .where(Artist.id == artist_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if (
        artist is None
        or artist.name != expected_name
        or artist.mbid != expected_mbid
        or artist.tidal_id is not None
    ):
        return "changed"

    holder = db.scalar(
        select(Artist.id)
        .where(Artist.tidal_id == tidal_id, Artist.id != artist_id)
        .limit(1)
    )
    if holder is not None:
        return "held"

    supplied_index = name_index is not None
    if name_index is None:
        counts, high_water = artist_name_index(db)
    else:
        counts, high_water = name_index
    matching_count = counts.get(wanted_key, 0)
    if supplied_index and artist_id > high_water:
        matching_count += 1
    if matching_count > 1:
        return "local_duplicate"
    if supplied_index:
        newer_names = db.scalars(
            select(Artist.name).where(
                Artist.id > high_water, Artist.id != artist_id
            )
        ).all()
        if any(artist_name_key(name) == wanted_key for name in newer_names):
            return "local_duplicate"

    pending = db.scalar(
        select(Job.id)
        .where(
            Job.kind == approvals.MONITOR_ARTIST_KIND,
            Job.status == approvals.PENDING_APPROVAL,
            or_(
                func.jsonb_extract_path_text(Job.payload, "artist_id")
                == str(artist_id),
                func.jsonb_extract_path_text(
                    Job.extra, "artist_add", "tidal_id"
                )
                == tidal_id,
            ),
        )
        .limit(1)
    )
    if pending is not None:
        return "pending"

    try:
        with db.begin_nested():
            artist.tidal_id = tidal_id
            db.flush()
    except IntegrityError as exc:
        if not approvals.is_artist_tidal_unique_violation(exc):
            raise
        db.expire(artist, ["tidal_id"])
        return "held"
    return "matched"


def _find_release(
    db: Session,
    artist: Artist,
    *,
    mbid: str | None,
    tidal_id: str | None,
    title: str,
    release_date: date | None,
) -> Release | None:
    if mbid:
        found = db.scalar(
            select(Release)
            .where(Release.mbid == mbid)
            .order_by(Release.id)
            .limit(1)
            .execution_options(populate_existing=True)
        )
        if found is not None:
            return found
    if tidal_id:
        found = db.scalar(
            select(Release)
            .where(Release.tidal_id == tidal_id)
            .order_by(Release.id)
            .limit(1)
            .execution_options(populate_existing=True)
        )
        if found is not None:
            return found
    wanted_title = sources.normalize_title(title)
    releases = db.scalars(
        select(Release)
        .where(Release.artist_id == artist.id)
        .order_by(Release.id)
        .execution_options(populate_existing=True)
    ).all()
    for release in releases:
        if sources.normalize_title(release.title) != wanted_title:
            continue
        if release.release_date != release_date:
            continue
        if mbid and release.mbid and release.mbid != mbid:
            continue
        if tidal_id and release.tidal_id and release.tidal_id != tidal_id:
            continue
        return release
    return None


def _insert_release(
    db: Session,
    artist: Artist,
    *,
    title: str,
    kind: str,
    release_date: date | None,
    source: str,
    mbid: str | None,
    tidal_id: str | None,
    status: str,
    first_check: datetime | None,
    next_check: datetime | None,
    album_id: int | None,
    extra: dict[str, Any] | None = None,
) -> tuple[Release, bool]:
    statement = (
        pg_insert(Release)
        .values(
            artist_id=artist.id,
            title=title,
            kind=kind,
            release_date=release_date,
            source=source,
            mbid=mbid,
            tidal_id=tidal_id,
            status=status,
            first_check=first_check,
            next_check=next_check,
            album_id=album_id,
            extra=dict(extra or {}),
        )
        .on_conflict_do_nothing()
        .returning(Release.id)
    )
    release_id = db.execute(statement).scalar_one_or_none()
    if release_id is not None:
        release = db.get(Release, int(release_id))
        if release is not None:
            return release, True
    existing = _find_release(
        db,
        artist,
        mbid=mbid,
        tidal_id=tidal_id,
        title=title,
        release_date=release_date,
    )
    if existing is None and mbid:
        existing = db.scalar(
            select(Release)
            .where(Release.mbid == mbid)
            .order_by(Release.id)
            .limit(1)
            .execution_options(populate_existing=True)
        )
    if existing is None and tidal_id:
        existing = db.scalar(
            select(Release)
            .where(Release.tidal_id == tidal_id)
            .order_by(Release.id)
            .limit(1)
            .execution_options(populate_existing=True)
        )
    if existing is None:
        raise MonitorJobError(f"Release conflict could not be resolved for {title!r}")
    return existing, False


def fill_album_cover_if_empty(db: Session, album_id: int, cover: str) -> bool:
    """Atomically set an album cover only when the stored cover is empty."""
    if not isinstance(cover, str):
        return False
    text = cover.strip()
    if not text:
        return False
    result = db.execute(
        update(Album)
        .where(Album.id == album_id)
        .where((Album.cover.is_(None)) | (Album.cover == ""))
        .values(cover=text)
        .execution_options(synchronize_session="fetch")
    )
    return bool(getattr(result, "rowcount", 0))


def _summary_cover(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _set_album_cover(db: Session, album: Album, value: Any) -> None:
    if album.cover:
        return
    cover = _summary_cover(value)
    if not cover or album.id is None:
        return
    if fill_album_cover_if_empty(db, int(album.id), cover):
        album.cover = cover


def _ensure_wanted_album(
    db: Session,
    artist: Artist,
    release: Release,
    *,
    cover: Any = None,
) -> Album:
    album: Album | None = None
    if release.tidal_id:
        found = db.scalar(
            select(Album)
            .where(Album.tidal_id == release.tidal_id)
            .order_by(Album.id)
            .limit(1)
        )
        if found is not None:
            album = found
    if album is None and release.mbid:
        found = db.scalar(
            select(Album).where(Album.mbid == release.mbid).order_by(Album.id).limit(1)
        )
        if found is not None:
            album = found
    if album is None:
        wanted_title = sources.normalize_title(release.title)
        for candidate in db.scalars(
            select(Album).where(Album.artist_id == artist.id).order_by(Album.id)
        ).all():
            if (
                sources.normalize_title(candidate.title) == wanted_title
                and candidate.kind == release.kind
            ):
                album = candidate
                break
    if album is None:
        album = Album(
            artist_id=artist.id,
            title=release.title,
            tidal_id=release.tidal_id,
            mbid=release.mbid,
            release_date=release.release_date,
            kind=release.kind,
            status="wanted",
            cover=_summary_cover(cover),
            extra={},
        )
        db.add(album)
        db.flush()
    else:
        if not album.tidal_id and release.tidal_id:
            album.tidal_id = release.tidal_id
        if not album.mbid and release.mbid:
            album.mbid = release.mbid
        if album.release_date is None and release.release_date is not None:
            album.release_date = release.release_date
        if album.kind in ("", "other") and release.kind:
            album.kind = release.kind
        if album.status not in ("owned", "superseded"):
            album.status = "wanted"
        _set_album_cover(db, album, cover)
    release.album_id = album.id
    return album


def _merge_release_fields(
    release: Release,
    *,
    mbid: str | None,
    tidal_id: str | None,
    title: str,
    kind: str,
    release_date: date | None,
) -> None:
    if not release.mbid and mbid:
        release.mbid = mbid
    if not release.tidal_id and tidal_id:
        release.tidal_id = tidal_id
    if not release.title and title:
        release.title = title
    if release.kind in ("", "other") and kind:
        release.kind = kind
    if release.release_date is None and release_date is not None:
        release.release_date = release_date


def _tag_download_release(job: Job, release_id: int | None) -> None:
    """Record the originating release on a queued download job without touching payload."""
    if release_id is None:
        return
    extra = dict(job.extra) if isinstance(job.extra, dict) else {}
    if extra.get("release_id") is not None:
        return
    extra["release_id"] = int(release_id)
    job.extra = extra


def _record_warning(job: Job, message: str) -> None:
    cleaned = str(message or "").strip()
    if not cleaned:
        return
    cleaned = cleaned.splitlines()[0]
    if len(cleaned) > 500:
        cleaned = cleaned[:497] + "..."
    extra = dict(job.extra) if isinstance(job.extra, dict) else {}
    warnings = extra.get("warnings")
    items = list(warnings) if isinstance(warnings, list) else []
    if cleaned not in items:
        items.append(cleaned)
    extra["warnings"] = items
    job.extra = extra


def _resolve_tidal_id(
    source: SourceProvider,
    artist: Artist,
    release: Release,
) -> str | None:
    if release.tidal_id:
        return release.tidal_id
    if not artist.tidal_id:
        return None
    try:
        summaries = source.discography(artist.tidal_id)
    except ProviderBlocked:
        raise
    except Exception:
        return None
    wanted_title = sources.normalize_title(release.title)
    for summary in summaries:
        if not isinstance(summary, dict):
            continue
        summary_id = str(summary.get("id") or "").strip()
        if not summary_id:
            continue
        if sources.normalize_title(summary.get("title") or summary.get("name")) != wanted_title:
            continue
        summary_kind = sources.normalize_kind(summary.get("kind") or summary.get("type"))
        if (
            summary_kind == release.kind
            or release.kind == "other"
            or summary_kind == "other"
        ):
            return summary_id
    return None


def _streamable(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() not in ("", "0", "false", "no")


def _available_album(source: SourceProvider, tidal_id: str) -> dict[str, Any] | None:
    try:
        detail = source.album(tidal_id)
    except ProviderBlocked:
        raise
    except Exception:
        return None
    if not isinstance(detail, dict):
        return None
    if detail.get("complete") is False:
        return None
    if "streamable" in detail and not _streamable(detail.get("streamable")):
        return None
    tracks = detail.get("tracks")
    if not isinstance(tracks, list) or not tracks:
        return None
    for track in tracks:
        if not isinstance(track, dict):
            return None
        if "streamable" in track and not _streamable(track.get("streamable")):
            return None
    return detail


def _single_is_covered(
    db: Session,
    source: SourceProvider,
    artist_id: int,
    tidal_id: str,
) -> bool:
    try:
        detail = source.album(tidal_id)
    except ProviderBlocked:
        raise
    except Exception:
        return False
    if not isinstance(detail, dict):
        return False
    tracks = detail.get("tracks")
    if not isinstance(tracks, list) or not tracks:
        return False
    isrcs: list[str] = []
    for track in tracks:
        if not isinstance(track, dict):
            return False
        raw = str(track.get("isrc") or "").strip().upper()
        if not raw:
            return False
        isrcs.append(raw)
    return singles.single_covered(db, artist_id, isrcs)


def _poll_release(
    db: Session,
    release: Release,
    artist: Artist,
    source: SourceProvider,
    app: AppSettings,
    now: datetime,
) -> None:
    if release.first_check is None:
        release.first_check = now
    tidal_id = _resolve_tidal_id(source, artist, release)
    detail = _available_album(source, tidal_id) if tidal_id else None
    if detail is not None:
        resolved_id = str(detail.get("id") or tidal_id or "").strip()
        if resolved_id:
            release.tidal_id = resolved_id
        match_date = sources.parse_release_date(
            detail.get("date") or detail.get("release_date")
        )
        if release.release_date is None and match_date is not None:
            release.release_date = match_date
        release.next_check = None
        _ensure_wanted_album(db, artist, release, cover=detail.get("cover"))
        release.status = "available"
        covered = False
        if release.kind == "single" and resolved_id:
            covered = _single_is_covered(db, source, artist.id, resolved_id)
        if app.auto_download and resolved_id and not covered:
            download = enqueue(
                db,
                "download",
                artist.owner_id,
                {"tidal_id": resolved_id},
                priority=PRIORITY["new_release"],
            )
            _tag_download_release(download, release.id)
        notify(
            db,
            kind="new_release",
            title=f"New release available: {artist.name} - {release.title}",
            body=f"{release.kind} is now available on TIDAL",
            user_id=artist.owner_id,
            settings=app,
            dedupe_key=f"release:{release.id}:available",
        )
        return

    album = _ensure_wanted_album(db, artist, release)
    if release.release_date is None:
        release.next_check = now + timedelta(days=1)
        if album.status not in ("owned", "superseded"):
            album.status = "wanted"
        return
    next_check, marker = polling.next_check(
        release.release_date, now, release.first_check
    )
    if marker == "not_on_tidal":
        release.status = "not_on_tidal"
        release.next_check = None
        if album.status not in ("owned", "superseded"):
            album.status = "wanted"
    else:
        release.next_check = next_check
        if album.status not in ("owned", "superseded"):
            album.status = "wanted"


# ---------------------------------------------------------------------------
# discography_sync


def _find_album_for_discography(
    db: Session,
    artist: Artist,
    tidal_id: str,
    title: str,
    kind: str,
) -> Album | None:
    found = db.scalar(
        select(Album).where(Album.tidal_id == tidal_id).order_by(Album.id).limit(1)
    )
    if found is not None:
        return found
    wanted_title = sources.normalize_title(title)
    for candidate in db.scalars(
        select(Album).where(Album.artist_id == artist.id).order_by(Album.id)
    ).all():
        if sources.normalize_title(candidate.title) != wanted_title:
            continue
        if candidate.tidal_id is not None or candidate.kind == kind:
            return candidate
    return None


@dataclass
class DiscographySyncResult:
    """Counts from one discography sync, recorded on resync jobs."""

    albums: int = 0
    queued: int = 0
    skipped: int = 0
    available: int = 0
    downloaded: int = 0
    superseded: int = 0
    announced: int = 0


def run_discography_sync(
    db: Session,
    job: Job,
    settings: Settings,
    artist_id: int,
    *,
    force_download: bool = False,
    use_artist_owner: bool = True,
    download_user_id: int | None = None,
) -> DiscographySyncResult:
    """Reconcile one monitored artist's discography and queue downloads."""
    result = DiscographySyncResult()
    _lock_artist(db, artist_id)
    artist = _fresh_artist(db, artist_id)
    if artist is None or not artist.monitored:
        return result
    app = load_app_settings(db)
    now = utcnow()
    today = now.date()
    source = source_for(db, settings)
    owner_id = artist.owner_id if use_artist_owner else download_user_id
    try:
        tidal_artist_id = artist.tidal_id
        if not tidal_artist_id:
            try:
                match = source.match_artist_name(artist.name, artist.mbid)
            except ProviderBlocked:
                raise
            except Exception:
                match = None
            if match is not None:
                status = apply_artist_match(
                    db,
                    int(artist.id),
                    artist.name,
                    artist.mbid,
                    match,
                )
                if status == "matched":
                    assigned_tidal_id = (match.tidal_id or "").strip()
                    _heartbeat(db, job)
                    _lock_artist(db, artist_id)
                    artist = _fresh_artist(db, artist_id)
                    if (
                        artist is None
                        or not artist.monitored
                        or artist.tidal_id != assigned_tidal_id
                    ):
                        return result
                    tidal_artist_id = assigned_tidal_id
                elif status == "ambiguous":
                    _record_warning(job, "ambiguous TIDAL artist name")
                elif status == "local_duplicate":
                    _record_warning(
                        job,
                        "Skipped TIDAL artist id assignment: name "
                        "matches multiple library artists",
                    )
                elif status == "held":
                    _record_warning(
                        job,
                        "Skipped TIDAL artist id assignment: another "
                        "library artist already has that TIDAL id",
                    )
                elif status == "incomplete":
                    _record_warning(
                        job,
                        "Skipped TIDAL artist id assignment: incomplete TIDAL "
                        "search; link the artist manually",
                    )
                elif status == "conflict":
                    _record_warning(
                        job,
                        "Skipped TIDAL artist id assignment: MBID conflict; "
                        "link the artist manually",
                    )
        if not tidal_artist_id:
            return result

        def _page_checkpoint() -> None:
            _heartbeat(db, job)
            _lock_artist(db, artist_id)

        summaries = source.discography(tidal_artist_id, on_page=_page_checkpoint)
        for index, summary in enumerate(summaries, start=1):
            if index % DISCOGRAPHY_CHECKPOINT_EVERY == 0:
                _heartbeat(db, job)
                _lock_artist(db, artist_id)
            if not isinstance(summary, dict):
                continue
            tidal_id = str(summary.get("id") or "").strip()
            title = str(summary.get("title") or summary.get("name") or "").strip()
            if not tidal_id or not title:
                continue
            kind = sources.normalize_kind(summary.get("kind") or summary.get("type"))
            release_date = sources.parse_release_date(
                summary.get("date") or summary.get("release_date")
            )
            if not sources.release_allowed(artist, kind, release_date):
                continue
            if release_date is not None and release_date > today:
                continue
            result.albums += 1
            summary_mbid_raw = summary.get("mbid")
            summary_mbid = summary_mbid_raw if isinstance(summary_mbid_raw, str) else None
            release = _find_release(
                db,
                artist,
                mbid=summary_mbid,
                tidal_id=tidal_id,
                title=title,
                release_date=release_date,
            )
            if release is not None and release.status == "announced":
                _merge_release_fields(
                    release,
                    mbid=summary_mbid,
                    tidal_id=tidal_id,
                    title=title,
                    kind=kind,
                    release_date=release_date,
                )
                result.announced += 1
                continue
            album = _find_album_for_discography(db, artist, tidal_id, title, kind)
            missing = False
            if album is None:
                album = Album(
                    artist_id=artist.id,
                    title=title,
                    tidal_id=tidal_id,
                    mbid=summary_mbid,
                    release_date=release_date,
                    kind=kind,
                    status="wanted",
                    cover=_summary_cover(summary.get("cover")),
                    extra={},
                )
                db.add(album)
                db.flush()
                missing = True
            else:
                if album.status in ("owned", "superseded"):
                    missing = False
                else:
                    album.status = "wanted"
                    missing = True
                if not album.tidal_id:
                    album.tidal_id = tidal_id
                if album.release_date is None and release_date is not None:
                    album.release_date = release_date
                if album.kind in ("", "other") and kind:
                    album.kind = kind
                _set_album_cover(db, album, summary.get("cover"))
            covered = False
            should_download = bool((app.auto_download or force_download) and missing)
            if should_download and kind == "single":
                covered = _single_is_covered(db, source, artist.id, tidal_id)
            queued_job: Job | None = None
            if should_download and not covered:
                queued_job = enqueue(
                    db,
                    "download",
                    owner_id,
                    {"tidal_id": tidal_id},
                    priority=PRIORITY["backfill"],
                )
                status = "queued"
                result.queued += 1
            elif missing and covered:
                status = "skipped"
                result.skipped += 1
            elif album.status == "owned":
                status = "downloaded"
                result.downloaded += 1
            elif album.status == "superseded":
                status = "superseded"
                result.superseded += 1
            else:
                status = "available"
                result.available += 1
            created_release = False
            if release is None:
                release, created_release = _insert_release(
                    db,
                    artist,
                    title=title,
                    kind=kind,
                    release_date=release_date,
                    source="tidal",
                    mbid=summary_mbid,
                    tidal_id=tidal_id,
                    status=status,
                    first_check=None,
                    next_check=None,
                    album_id=album.id,
                )
            if queued_job is not None:
                _tag_download_release(queued_job, release.id)
            if not created_release:
                if release.status == "announced":
                    _merge_release_fields(
                        release,
                        mbid=summary_mbid,
                        tidal_id=tidal_id,
                        title=title,
                        kind=kind,
                        release_date=release_date,
                    )
                    continue
                _merge_release_fields(
                    release,
                    mbid=summary_mbid,
                    tidal_id=tidal_id,
                    title=title,
                    kind=kind,
                    release_date=release_date,
                )
                release.album_id = album.id
                if release.status == "queued" and missing and not covered:
                    status = "queued"
                if release.status in ("downloaded", "superseded") and album.status in (
                    "owned",
                    "superseded",
                ):
                    pass
                else:
                    release.status = status
            if created_release:
                notify(
                    db,
                    kind="new_release",
                    title=f"New release: {artist.name} - {release.title}",
                    body=(
                        f"{release.kind} expected {release.release_date.isoformat()}"
                        if release.release_date is not None
                        else f"{release.kind} announced"
                    ),
                    user_id=artist.owner_id,
                    settings=app,
                    dedupe_key=f"release:{release.id}:announced",
                )
    finally:
        _close_provider(source)
    return result


def _handle_discography_sync(
    db: Session,
    job: Job,
    settings: Settings,
    payload: dict[str, Any],
) -> None:
    raw_artist = payload.get("artist_id")
    if isinstance(raw_artist, bool) or not isinstance(raw_artist, int):
        try:
            artist_id = int(str(raw_artist))
        except (TypeError, ValueError):
            raise MonitorJobError("discography_sync requires payload.artist_id") from None
    else:
        artist_id = raw_artist
    run_discography_sync(db, job, settings, artist_id)


# ---------------------------------------------------------------------------
# release_check and availability_check


def _build_providers(
    db: Session,
    settings: Settings,
) -> tuple[SourceProvider | None, MusicBrainzProvider | None, FreshReleasesProvider | None]:
    try:
        tidal_source: SourceProvider | None = source_for(db, settings)
    except TidalProviderError:
        tidal_source = None
    try:
        mb_provider: MusicBrainzProvider | None = musicbrainz_provider_for(db, settings)
    except ProviderBlocked:
        raise
    except Exception:
        mb_provider = None
    try:
        lb_provider: FreshReleasesProvider | None = listenbrainz_provider_for(settings, db)
    except TypeError:
        try:
            lb_provider = listenbrainz_provider_for(settings)
        except ProviderBlocked:
            raise
        except Exception:
            lb_provider = None
    except ProviderBlocked:
        raise
    except Exception:
        lb_provider = None
    return tidal_source, mb_provider, lb_provider


def _cursor_from_job(job: Job) -> int | None:
    extra = job.extra if isinstance(job.extra, dict) else {}
    raw = extra.get("cursor")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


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
    if expected_token is None or status != "running" or row.claim_token != expected_token:
        db.rollback()
        raise JobStopped(status)
    return row


def _heartbeat(db: Session, job: Job) -> None:
    try:
        control.checkpoint(db, job)
    except JobStopped:
        db.rollback()
        raise


def _advance_cursor(db: Session, job: Job, artist_id: int) -> None:
    row = _lock_running_job(db, job)
    extra = dict(row.extra) if isinstance(row.extra, dict) else {}
    extra["cursor"] = int(artist_id)
    row.extra = extra
    row.heartbeat_at = utcnow()
    db.commit()


def _handle_release_check(db: Session, job: Job, settings: Settings) -> None:
    app = load_app_settings(db)
    now = utcnow()
    today = now.date()
    cursor = _cursor_from_job(job)
    statement = select(Artist.id).where(Artist.monitored.is_(True))
    if cursor is not None:
        statement = statement.where(Artist.id > cursor)
    artist_ids = list(db.scalars(statement.order_by(Artist.id)).all())
    if not artist_ids:
        return
    tidal_source, mb_provider, lb_provider = _build_providers(db, settings)
    try:
        fresh_releases = sources.fetch_fresh_releases(lb_provider)
        for raw_artist_id in artist_ids:
            artist_id = int(raw_artist_id)
            _heartbeat(db, job)
            _lock_artist(db, artist_id)
            artist = _fresh_artist(db, artist_id)
            if artist is None or not artist.monitored:
                _advance_cursor(db, job, artist_id)
                continue
            items = sources.collect_releases(
                db,
                artist,
                settings,
                tidal_source=tidal_source,
                musicbrainz_provider=mb_provider,
                listenbrainz_provider=lb_provider,
                listenbrainz_releases=fresh_releases,
                now=now,
            )
            for item in items:
                item_mbid = item.get("mbid")
                item_tidal_id = item.get("tidal_id")
                item_title = str(item.get("title") or "")
                item_kind = str(item.get("kind") or "album")
                item_date = item.get("release_date")
                item_source = str(item.get("source") or "musicbrainz")
                mbid = item_mbid if isinstance(item_mbid, str) and item_mbid else None
                tidal_id = (
                    item_tidal_id
                    if isinstance(item_tidal_id, str) and item_tidal_id
                    else None
                )
                release_date = item_date if isinstance(item_date, date) else None
                existing = _find_release(
                    db,
                    artist,
                    mbid=mbid,
                    tidal_id=tidal_id,
                    title=item_title,
                    release_date=release_date,
                )
                if existing is None:
                    if release_date is None or release_date < today:
                        continue
                    next_check, _ = polling.next_check(release_date, now, None)
                    release, created = _insert_release(
                        db,
                        artist,
                        title=item_title,
                        kind=item_kind,
                        release_date=release_date,
                        source=item_source,
                        mbid=mbid,
                        tidal_id=tidal_id,
                        status="announced",
                        first_check=None,
                        next_check=next_check,
                        album_id=None,
                    )
                    if created:
                        _ensure_wanted_album(
                            db, artist, release, cover=item.get("cover")
                        )
                        notify(
                            db,
                            kind="new_release",
                            title=f"New release: {artist.name} - {release.title}",
                            body=(
                                f"{release.kind} expected {release.release_date.isoformat()}"
                                if release.release_date is not None
                                else f"{release.kind} announced"
                            ),
                            user_id=artist.owner_id,
                            settings=app,
                            dedupe_key=f"release:{release.id}:announced",
                        )
                    else:
                        _merge_release_fields(
                            release,
                            mbid=mbid,
                            tidal_id=tidal_id,
                            title=item_title,
                            kind=item_kind,
                            release_date=release_date,
                        )
                        if (
                            release.status == "announced"
                            and release.release_date is not None
                            and release.next_check is None
                        ):
                            release.next_check = polling.next_check(
                                release.release_date, now, release.first_check
                            )[0]
                        if release.status == "announced":
                            notify(
                                db,
                                kind="new_release",
                                title=f"New release: {artist.name} - {release.title}",
                                body=(
                                    f"{release.kind} expected "
                                    f"{release.release_date.isoformat()}"
                                    if release.release_date is not None
                                    else f"{release.kind} announced"
                                ),
                                user_id=artist.owner_id,
                                settings=app,
                                dedupe_key=f"release:{release.id}:announced",
                            )
                else:
                    _merge_release_fields(
                        existing,
                        mbid=mbid,
                        tidal_id=tidal_id,
                        title=item_title,
                        kind=item_kind,
                        release_date=release_date,
                    )
                    if existing.status == "announced":
                        if existing.release_date is not None and existing.next_check is None:
                            existing.next_check = polling.next_check(
                                existing.release_date, now, existing.first_check
                            )[0]
                        notify(
                            db,
                            kind="new_release",
                            title=f"New release: {artist.name} - {existing.title}",
                            body=(
                                f"{existing.kind} expected "
                                f"{existing.release_date.isoformat()}"
                                if existing.release_date is not None
                                else f"{existing.kind} announced"
                            ),
                            user_id=artist.owner_id,
                            settings=app,
                            dedupe_key=f"release:{existing.id}:announced",
                        )
            _advance_cursor(db, job, artist_id)
    finally:
        _close_provider(tidal_source)
        _close_provider(mb_provider)
        _close_provider(lb_provider)


def _park_tidal_unlinked(
    db: Session,
    release: Release,
    app: AppSettings,
    now: datetime,
) -> None:
    extra = dict(release.extra) if isinstance(release.extra, dict) else {}
    extra["blocked_reason"] = TIDAL_UNLINKED_REASON
    release.extra = extra
    release.next_check = now + TIDAL_UNLINKED_BACKOFF
    notify(
        db,
        kind=TIDAL_UNLINKED_REASON,
        title="TIDAL download account unavailable",
        body=(
            "Release availability checks are paused until an admin links "
            "the TIDAL download account."
        ),
        user_id=None,
        settings=app,
        dedupe_key=TIDAL_UNLINKED_REASON,
    )


def _handle_availability_check(
    db: Session,
    job: Job,
    settings: Settings,
    payload: dict[str, Any],
) -> None:
    raw_release = payload.get("release_id")
    release_id: int | None = None
    if raw_release is not None and not isinstance(raw_release, bool):
        try:
            release_id = int(str(raw_release))
        except (TypeError, ValueError):
            release_id = None
    if release_id is None:
        raise MonitorJobError("availability_check requires payload.release_id")
    release = db.get(Release, release_id)
    if release is None:
        return
    if release.status != "announced":
        return
    artist = db.get(Artist, release.artist_id)
    if artist is None:
        return
    app = load_app_settings(db)
    now = utcnow()
    try:
        source = source_for(db, settings)
    except ProviderBlocked:
        db.rollback()
        raise
    except TidalProviderError:
        _park_tidal_unlinked(db, release, app, now)
        _lock_running_job(db, job)
        return
    extra = dict(release.extra) if isinstance(release.extra, dict) else {}
    if extra.get("blocked_reason") == TIDAL_UNLINKED_REASON:
        extra.pop("blocked_reason", None)
        release.extra = extra
    try:
        _poll_release(db, release, artist, source, app, now)
    except ProviderBlocked:
        db.rollback()
        raise
    finally:
        _close_provider(source)
    _lock_running_job(db, job)


# ---------------------------------------------------------------------------
# link_health


def _link_failed(
    db: Session,
    label: str,
    exc: Exception,
    app: AppSettings,
    now: datetime,
) -> None:
    title = f"{label} link failed"
    cutoff = now - timedelta(hours=24)
    existing = db.scalar(
        select(Notification)
        .where(
            Notification.kind == "link_failed",
            Notification.title == title,
            Notification.created_at >= cutoff,
        )
        .order_by(Notification.id.desc())
        .limit(1)
    )
    if existing is not None:
        return
    notify(
        db,
        kind="link_failed",
        title=title,
        body=_safe_error(exc),
        user_id=None,
        settings=app,
    )


def _check_plex(settings: Settings) -> None:
    url = settings.plex_url.strip()
    token = settings.plex_token.strip()
    if not url or not token:
        return
    target = f"{url.rstrip('/')}/identity"
    try:
        response = httpx.get(
            target,
            headers={
                "Accept": "application/json",
                "X-Plex-Token": token,
            },
            timeout=10.0,
        )
    except httpx.HTTPError:
        raise RuntimeError("Plex unreachable") from None
    if response.status_code < 200 or response.status_code >= 300:
        raise RuntimeError(f"Plex unreachable (HTTP {response.status_code})")


def _check_musicbrainz(provider: MusicBrainzProvider) -> None:
    ping = getattr(provider, "ping", None)
    if callable(ping):
        ping()
        return
    groups = getattr(provider, "release_groups", None)
    if callable(groups):
        groups("00000000-0000-0000-0000-000000000000")
        return
    lookup = getattr(provider, "lookup_release_by_barcode", None)
    if callable(lookup):
        lookup("")


def _handle_link_health(db: Session, settings: Settings) -> None:
    app = load_app_settings(db)
    now = utcnow()
    try:
        source = source_for(db, settings)
    except ProviderBlocked:
        raise
    except Exception as exc:
        _link_failed(db, "TIDAL", exc, app, now)
    else:
        _close_provider(source)
    try:
        _check_plex(settings)
    except Exception as exc:
        _link_failed(db, "Plex", exc, app, now)
    provider: MusicBrainzProvider | None = None
    try:
        provider = musicbrainz_provider_for(db, settings)
        _check_musicbrainz(provider)
    except ProviderBlocked:
        raise
    except Exception as exc:
        _link_failed(db, "MusicBrainz", exc, app, now)
    finally:
        _close_provider(provider)


def handle(db: Session, job: Job, settings: Settings) -> None:
    """Execute one monitoring or maintenance job."""
    kind = str(job.kind or "").strip().lower()
    payload = job.payload if isinstance(job.payload, dict) else {}
    if kind == "discography_sync":
        _handle_discography_sync(db, job, settings, payload)
        row = _lock_running_job(db, job)
        row.heartbeat_at = utcnow()
    elif kind == "release_check":
        _handle_release_check(db, job, settings)
    elif kind == "availability_check":
        _handle_availability_check(db, job, settings, payload)
    elif kind == "recycle_purge":
        app = load_app_settings(db)
        active_resync_ids = {
            int(job_id)
            for job_id in db.scalars(
                select(Job.id).where(
                    Job.kind == "artist_resync",
                    Job.status.notin_(("done", "failed", "cancelled")),
                )
            ).all()
        }
        active_prefixes = tuple(
            f"resync:{job_id}:" for job_id in sorted(active_resync_ids)
        )

        def _keep_active_resync_manifest(manifest: dict[str, Any]) -> bool:
            op_id = manifest.get("op_id")
            return isinstance(op_id, str) and op_id.startswith(active_prefixes)

        recycle.purge(
            Path(settings.library_path),
            app.recycle_days,
            keep=_keep_active_resync_manifest if active_prefixes else None,
        )
    elif kind == "link_health":
        _handle_link_health(db, settings)
    else:
        raise MonitorJobError(f"Unsupported monitor job kind: {job.kind!r}")
    db.commit()


__all__ = [
    "MonitorJobError",
    "apply_artist_match",
    "artist_name_index",
    "fill_album_cover_if_empty",
    "handle",
]
