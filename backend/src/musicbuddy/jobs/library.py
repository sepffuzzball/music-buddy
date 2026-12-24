"""Library import and download jobs (LIB-01, LIB-06, LIB-07, INT-09, INT-13)."""

from __future__ import annotations

import errno
import hashlib
import importlib
import json
import logging
import os
import posixpath
import random
import re
import shutil
import stat
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from mutagen import File as MutagenFile
from mutagen.id3 import ID3
from mutagen.mp4 import MP4Tags
from sqlalchemy import func, select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session

from musicbuddy.core import limiter, quota, recycle, settings_store
from musicbuddy.core.album_lock import album_dir_for, album_lock, normalize_album_dir
from musicbuddy.core.artwork import detect_local_art, order_sidecar_names
from musicbuddy.core.config import Settings
from musicbuddy.core.fetch import ARTWORK_HOSTS, fetch_bytes
from musicbuddy.core.fsutil import fsync_directory
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.quota import QuotaExceeded
from musicbuddy.core.security import utcnow
from musicbuddy.db.models import User
from musicbuddy.db.music import (
    REVIEW_THRESHOLD,
    Album,
    Artist,
    Job,
    Release,
    SchedulerRun,
    Track,
)
from musicbuddy.jobs.control import (
    JobStopped,
    ShutdownRequested,
    checkpoint,
    shutdown_requested,
)
from musicbuddy.jobs.dispatch import enqueue
from musicbuddy.jobs.monitor import fill_album_cover_if_empty, lock_artist
from musicbuddy.jobs.registry import PRIORITY
from musicbuddy.library.quality_rules import needs_upgrade
from musicbuddy.pipeline.audio import (
    ReplaceRecoveryConflict,
    copy_tree_data,
    process_track,
    publish_album,
    recover_replace,
    replace_album,
    verify_flac,
)
from musicbuddy.pipeline.rules import pick_version, track_path
from musicbuddy.providers.musicbrainz import (
    MusicBrainzProvider,
    MusicBrainzProviderError,
    RecordingMatch,
)
from musicbuddy.providers.musicbrainz import provider_for as musicbrainz_provider_for
from musicbuddy.providers.plex.library import PlexLibraryProvider
from musicbuddy.providers.plex.library import library_provider_for as plex_library_provider_for
from musicbuddy.providers.tidal import (
    TidalProviderError,
    fetch_tidal_artwork,
    source_for,
)

CONFIDENCE_TAG = 1.0
CONFIDENCE_ISRC = 0.95
CONFIDENCE_NAME_DURATION = 0.7
MAX_ARTWORK_BYTES = 20 * 1024 * 1024
QUOTA_FLUSH_BYTES = 8 * 1024 * 1024
MAX_MBID_LENGTH = 64
MAX_ISRC_LENGTH = 32
MAX_ALBUMARTIST_LENGTH = 255
MAX_ALBUM_LENGTH = 512
MAX_TITLE_LENGTH = 512
MAX_TAG_NUMBER_DIGITS = 6
_QUERY_RE = re.compile(r"(https?://[^\s?#\"'<>]+)[?#][^\s\"'<>]*")
_CANCELLED_STATUSES = frozenset({"cancelled", "canceled", "aborted"})
_ACTIVE_JOB_STATUSES = ("pending_approval", "queued", "running", "paused")
_RESYNC_CLEANUP_DEFER = timedelta(minutes=5)
_WHITESPACE_RE = re.compile(r"\s+")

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

RELEASE_KINDS = frozenset({"album", "ep", "single", "live", "compilation", "remix"})

_ID3_FRAME_KEYS = {
    "TIT2": "TITLE",
    "TPE1": "ARTIST",
    "TPE2": "ALBUMARTIST",
    "TALB": "ALBUM",
    "TDRC": "DATE",
    "TYER": "DATE",
    "TDAT": "DATE",
    "TRCK": "TRACKNUMBER",
    "TPOS": "DISCNUMBER",
    "TSRC": "ISRC",
    "TPUB": "LABEL",
    "TCMP": "COMPILATION",
}

_MP4_KEY_MAP = {
    "\xa9nam": "TITLE",
    "\xa9ART": "ARTIST",
    "aART": "ALBUMARTIST",
    "\xa9alb": "ALBUM",
    "\xa9day": "DATE",
    "\xa9gen": "GENRE",
    "\xa9wrt": "COMPOSER",
    "cprt": "COPYRIGHT",
    "soar": "ARTISTS",
    "cpil": "COMPILATION",
}

_KEY_RE = re.compile(r"[^A-Z0-9]+")
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")

logger = logging.getLogger(__name__)


class LibraryJobError(RuntimeError):
    """Raised when a library job cannot complete safely."""


class _UpgradeConflictError(RuntimeError):
    """Raised when an upgrade track encounters a recoverable conflict."""

    def __init__(
        self,
        identifier: int | str,
        *,
        installed: list[_InstalledTrack] | None = None,
        decision: _UpgradeDecision | None = None,
    ) -> None:
        self.identifier = identifier
        self.installed = list(installed) if installed is not None else []
        self.decision = decision
        super().__init__(str(identifier))


# Injectable for tests so pacing never blocks the test suite.
sleep: Callable[[float], None] = time.sleep
uniform: Callable[[float, float], float] = random.uniform


def _ensure_download_allowed(db: Session, settings: Settings) -> Any:
    """Raise a requeue stop when a download gate closes before the next track."""
    app_settings = settings_store.load(db)
    blocked = (
        limiter.in_quiet_hours(utcnow(), app_settings)
        or limiter.caps_reached(db, app_settings)
        or not limiter.disk_ok(Path(settings.library_path), app_settings)
        or limiter.blocked_until(db, limiter.TIDAL_PROVIDER) is not None
    )
    if blocked:
        raise JobStopped("queued")
    return app_settings


def _set_download_gate(db: Session, next_run: Any) -> None:
    gate = db.get(SchedulerRun, "download_gate")
    if gate is None:
        db.add(SchedulerRun(name="download_gate", last_run=None, next_run=next_run))
    else:
        gate.next_run = next_run


def _set_job_extra(job: Job, **updates: Any) -> dict[str, Any]:
    extra = dict(job.extra) if isinstance(job.extra, dict) else {}
    extra.update(updates)
    job.extra = extra
    return extra


def _interruptible_pause(seconds: float) -> None:
    """Sleep in short slices and yield promptly when graceful shutdown is requested."""
    remaining = max(0.0, float(seconds))
    while True:
        if shutdown_requested():
            raise ShutdownRequested()
        if remaining <= 0:
            return
        step = min(0.5, remaining)
        sleep(step)
        remaining -= step


def _next_local_midnight(timezone_name: str) -> datetime:
    zone = ZoneInfo(timezone_name)
    now_local = utcnow().astimezone(zone)
    next_day = now_local.date() + timedelta(days=1)
    return datetime.combine(next_day, dt_time.min, tzinfo=zone).astimezone(UTC)


def _defer_for_quota(db: Session, job: Job, app_settings: Any) -> None:
    job.status = "queued"
    job.attempts = max(0, int(job.attempts or 0) - 1)
    job.claim_token = None
    job.heartbeat_at = None
    job.started_at = None
    job.finished_at = None
    job.error = None
    job.next_run = _next_local_midnight(str(app_settings.timezone))
    db.commit()


def _defer_for_resync_cleanup(db: Session, job: Job) -> None:
    job.status = "queued"
    job.attempts = max(0, int(job.attempts or 0) - 1)
    job.claim_token = None
    job.heartbeat_at = None
    job.started_at = None
    job.finished_at = None
    job.error = None
    job.next_run = utcnow() + _RESYNC_CLEANUP_DEFER
    db.commit()


def _record_transfer_usage(
    db: Session,
    job: Job,
    amount: int,
    *,
    downloaded: bool,
) -> None:
    value = int(amount)
    if value > 0:
        extra = dict(job.extra) if isinstance(job.extra, dict) else {}
        extra["bytes"] = int(extra.get("bytes") or 0) + value
        job.extra = extra
    limiter.record_usage(
        db,
        limiter.TIDAL_PROVIDER,
        tracks=1 if downloaded else 0,
        bytes_=value,
    )


class _TransferMeter:
    """Record transferred bytes against quota at the transport boundary.

    Each flush inserts a new ledger row stamped with the transfer time. The
    chunk that crosses a member's remaining quota is counted (flushed) before
    ``QuotaExceeded`` is raised, so the overrun is bounded by one chunk.
    Two concurrent meters for the same member can each read the same remaining
    allowance, so overshoot can be up to that remaining allowance per extra
    concurrent download plus one chunk each (download_concurrency max 2).
    """

    def __init__(
        self,
        db: Session,
        job: Job,
        track_id: str,
        *,
        remaining: int | None,
    ) -> None:
        bind = db.get_bind()
        self._engine = getattr(bind, "engine", bind)
        self._job_id = int(job.id) if job.id is not None else None
        self._user_id = int(job.user_id) if job.user_id is not None else None
        self._claim_token = job.claim_token
        self._track_id = track_id
        self._remaining = remaining
        self.transferred = 0
        self._flushed = 0
        self._seq = 0

    def on_bytes(self, amount: int) -> None:
        count = int(amount)
        if count <= 0:
            return
        self.transferred += count
        if self._remaining is not None and self.transferred > self._remaining:
            self.flush()
            raise QuotaExceeded("download_bytes")
        if self.transferred - self._flushed >= QUOTA_FLUSH_BYTES:
            self.flush()

    def flush(self) -> None:
        pending = self.transferred - self._flushed
        if pending <= 0:
            return
        if self._user_id is not None:
            key = f"xfer:{self._claim_token}:{self._track_id}:{self._seq}"
            with Session(self._engine) as ledger_db:
                quota.record_bytes(
                    ledger_db,
                    self._user_id,
                    pending,
                    self._job_id,
                    key=key,
                )
                ledger_db.commit()
        self._seq += 1
        self._flushed = self.transferred


def _cleanup_download_source(source_path: Path) -> None:
    candidates = (
        source_path.with_name(f".{source_path.name}.part"),
        source_path.with_name(f".{source_path.name}.assembling"),
        source_path.with_name(f".{source_path.name}.part.json"),
        source_path.with_name(f".{source_path.name}.json"),
        source_path.with_name(f".{source_path.name}.part.meta.json"),
        source_path.with_name(f"{source_path.name}.part.json"),
        source_path.with_name(f"{source_path.name}.json"),
        source_path,
    )
    for candidate in candidates:
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass
    shutil.rmtree(source_path.with_name(f".{source_path.name}.dash"), ignore_errors=True)


def _mark_release_downloaded(
    db: Session,
    album: Album,
    *,
    release_id: int | None,
    tidal_album_id: str | None,
) -> None:
    releases: list[Release] = []
    seen: set[int] = set()
    if release_id is not None:
        release = db.get(Release, int(release_id))
        if release is not None and int(release.id) not in seen:
            seen.add(int(release.id))
            releases.append(release)
    if tidal_album_id:
        for release in db.scalars(
            select(Release)
            .where(Release.tidal_id == tidal_album_id)
            .order_by(Release.id)
        ).all():
            if int(release.id) not in seen:
                seen.add(int(release.id))
                releases.append(release)
    for release in releases:
        release.status = "downloaded"
        if release.album_id is None:
            release.album_id = album.id


def _resolve_origin_release_id(
    db: Session,
    candidates: Iterable[Any],
    tidal_id: str,
) -> int | None:
    for candidate in candidates:
        if candidate is None or isinstance(candidate, bool):
            continue
        try:
            release_id = int(str(candidate))
        except (TypeError, ValueError):
            continue
        release = db.get(Release, release_id)
        if release is not None:
            return int(release.id)
    release = db.scalar(
        select(Release)
        .where(Release.tidal_id == tidal_id)
        .order_by(Release.id)
        .limit(1)
    )
    if release is not None:
        return int(release.id)
    return None


def _supersede_singles(db: Session, job: Job, album: Album, settings: Settings) -> None:
    try:
        module = importlib.import_module("musicbuddy.calendar.singles")
    except ImportError:
        return
    supersede = getattr(module, "supersede_after_album", None)
    if not callable(supersede):
        return
    try:
        supersede(db, album, settings)
    except ProviderBlocked:
        raise
    except Exception as exc:
        _record_warning(
            job,
            f"Singles supersede failed: {type(exc).__name__}: {exc}",
        )


@dataclass
class ParsedTrackFile:
    path: Path
    relative: Path
    title: str
    artist: str
    albumartist: str
    album: str
    album_mbid: str | None
    artist_mbid: str | None
    date_text: str | None
    year: int | None
    release_date: date | None
    track_no: int | None
    track_total: int | None
    disc_no: int | None
    disc_total: int | None
    isrc: str | None
    recording_mbid: str | None
    barcode: str | None
    label: str | None
    compilation: bool
    explicit: bool
    kind: str
    duration: float | None
    quality: dict[str, Any]
    tags: dict[str, list[str]]
    oversized_tags: bool = False


@dataclass
class DownloadTrackPlan:
    tidal_track_id: str
    title: str
    isrc: str | None
    mbid: str | None
    confidence: float
    match_source: str
    needs_review: bool
    track_no: int
    disc: int
    discs: int
    metadata: dict[str, Any]
    relative_path: Path
    destination: Path


def handle(db: Session, job: Job, settings: Settings) -> None:
    """Execute an ``import`` or ``download`` job."""
    kind = str(job.kind or "").strip().lower()
    if kind == "import":
        _handle_import(db, job, settings)
    elif kind == "download":
        _handle_download(db, job, settings)
    else:
        raise LibraryJobError(f"Unsupported library job kind: {job.kind!r}")


def _refresh_paused(db: Session, job: Job) -> bool:
    try:
        db.refresh(job)
    except InvalidRequestError:
        pass
    return str(job.status or "").strip().lower() == "paused"


def _close_provider(provider: MusicBrainzProvider) -> None:
    close = getattr(provider, "close", None)
    if callable(close):
        close()


# ---------------------------------------------------------------------------
# Import


def _normalize_tag_key(raw_key: str) -> str:
    return _KEY_RE.sub("_", raw_key.strip().upper()).strip("_")


def _coerce_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="ignore").strip("\x00").strip()
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _value_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        result: list[str] = []
        for item in value:
            text = _coerce_text(item)
            if text:
                result.append(text)
        return result
    text = _coerce_text(value)
    return [text] if text else []


def _normalize_tags(audio: Any) -> dict[str, list[str]]:
    tags = getattr(audio, "tags", None)
    normalized: dict[str, list[str]] = {}
    if tags is None:
        return normalized
    if isinstance(tags, ID3):
        tag_map: Any = tags
        for frame in tag_map.values():
            frame_id = getattr(frame, "FrameID", "")
            if frame_id == "TXXX":
                desc = str(getattr(frame, "desc", ""))
                key = _normalize_tag_key(desc)
                normalized.setdefault(key, []).extend(
                    _value_list(getattr(frame, "text", []))
                )
            elif frame_id == "UFID":
                owner = str(getattr(frame, "owner", ""))
                if "musicbrainz.org" in owner.lower():
                    data = getattr(frame, "data", b"")
                    text = _coerce_text(data)
                    if text:
                        normalized.setdefault("MUSICBRAINZ_TRACKID", []).append(text)
            elif frame_id in _ID3_FRAME_KEYS:
                key = _ID3_FRAME_KEYS[frame_id]
                normalized.setdefault(key, []).extend(
                    _value_list(getattr(frame, "text", []))
                )
        return normalized
    if isinstance(tags, MP4Tags):
        mp4_tags: Any = tags
        for key, value in mp4_tags.items():
            key_text = str(key)
            if key_text == "trkn":
                if isinstance(value, list) and value:
                    pair = value[0]
                    if isinstance(pair, (tuple, list)) and len(pair) >= 1:
                        normalized.setdefault("TRACKNUMBER", []).append(str(pair[0]))
                        if len(pair) > 1 and pair[1]:
                            normalized.setdefault("TRACKTOTAL", []).append(str(pair[1]))
                continue
            if key_text == "disk":
                if isinstance(value, list) and value:
                    pair = value[0]
                    if isinstance(pair, (tuple, list)) and len(pair) >= 1:
                        normalized.setdefault("DISCNUMBER", []).append(str(pair[0]))
                        if len(pair) > 1 and pair[1]:
                            normalized.setdefault("DISCTOTAL", []).append(str(pair[1]))
                continue
            if key_text == "covr":
                continue
            if key_text.startswith("----:"):
                desc = key_text.rsplit(":", 1)[-1]
                canonical = _normalize_tag_key(desc)
            else:
                canonical = _MP4_KEY_MAP.get(key_text) or _normalize_tag_key(key_text)
            normalized.setdefault(canonical, []).extend(_value_list(value))
        return normalized
    for key, value in tags.items():
        canonical = _normalize_tag_key(str(key))
        normalized.setdefault(canonical, []).extend(_value_list(value))
    return normalized


def _first_tag(tags: dict[str, list[str]], *keys: str) -> str | None:
    for key in keys:
        values = tags.get(key)
        if values:
            for value in values:
                text = value.strip()
                if text:
                    return text
    return None


def _bounded_display_text(value: str, limit: int) -> tuple[str, bool]:
    if len(value) <= limit:
        return value, False
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    suffix = f" [{digest}]"
    prefix = value[: max(0, limit - len(suffix))]
    return f"{prefix}{suffix}"[:limit], True


def _import_isrc(tags: dict[str, list[str]]) -> tuple[str | None, bool]:
    distinct: list[str] = []
    for value in tags.get("ISRC", []) or []:
        text = value.strip().upper()
        if text and text not in distinct:
            distinct.append(text)
    if not distinct:
        return None, False
    oversized = any(len(text) > MAX_ISRC_LENGTH for text in distinct)
    if oversized or len(distinct) != 1:
        return None, oversized
    return distinct[0], False


def _tag_mbid(
    tags: dict[str, list[str]], *keys: str
) -> tuple[str | None, bool]:
    value = _first_tag(tags, *keys)
    if value is None:
        return None, False
    if len(value) > MAX_MBID_LENGTH:
        return None, True
    return value, False


def _provider_mbid(value: str | None) -> str | None:
    if not isinstance(value, str) or not value or len(value) > MAX_MBID_LENGTH:
        return None
    return value


def _first_list(tags: dict[str, list[str]], *keys: str) -> list[str]:
    for key in keys:
        values = tags.get(key)
        if values:
            cleaned = [value.strip() for value in values if value.strip()]
            if cleaned:
                return cleaned
    return []


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit() and len(stripped) <= MAX_TAG_NUMBER_DIGITS:
            return int(stripped)
    return None


def _positive_int_or_none(value: Any) -> int | None:
    parsed = _int_or_none(value)
    if parsed is not None and parsed > 0:
        return parsed
    return None


def _parse_number_pair(raw: str | None) -> tuple[int | None, int | None]:
    if not raw:
        return None, None
    parts = raw.split("/", 1)
    number = _positive_int_or_none(parts[0])
    total = _positive_int_or_none(parts[1]) if len(parts) > 1 else None
    return number, total


def _tag_bool(tags: dict[str, list[str]], *keys: str) -> bool:
    raw = _first_tag(tags, *keys)
    if raw is None:
        return False
    return raw.strip().lower() not in ("", "0", "false", "no", "off")


def _parse_date_text(raw: str | None) -> tuple[date | None, int | None]:
    if not raw:
        return None, None
    text = raw.strip()
    if text.isdigit() and len(text) > MAX_TAG_NUMBER_DIGITS:
        return None, None
    year: int | None = None
    match = re.match(r"^(\d{4})", text)
    if match:
        year = int(match.group(1))
    parsed_date: date | None = None
    date_match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if date_match:
        try:
            parsed_date = date(
                int(date_match.group(1)),
                int(date_match.group(2)),
                int(date_match.group(3)),
            )
        except ValueError:
            parsed_date = None
    return parsed_date, year


def _album_kind(raw: str | None) -> str:
    if not raw:
        return "album"
    kind = raw.strip().lower()
    if kind in RELEASE_KINDS:
        return kind
    if kind in ("extended play", "extended-play"):
        return "ep"
    return "album"


def _extract_quality(audio: Any, path: Path) -> dict[str, Any]:
    info = getattr(audio, "info", None)
    mime = getattr(audio, "mime", None)
    if isinstance(mime, (list, tuple)):
        mime = mime[0] if mime else None
    codec = str(mime).strip() if mime else getattr(info, "codec", None)
    if isinstance(codec, (list, tuple)):
        codec = codec[0] if codec else None
    sample_rate = _int_or_none(getattr(info, "sample_rate", None))
    bit_depth = _int_or_none(
        getattr(info, "bits_per_sample", None) or getattr(info, "bit_depth", None)
    )
    channels = _int_or_none(getattr(info, "channels", None))
    bitrate = _int_or_none(getattr(info, "bitrate", None))
    suffix = path.suffix.lower()
    lossless = suffix in {".flac", ".wav", ".aiff", ".aif", ".ape", ".wv"} or (
        isinstance(codec, str)
        and codec.lower()
        in {
            "audio/flac",
            "audio/x-flac",
            "audio/wav",
            "audio/x-wav",
            "audio/aiff",
            "audio/x-aiff",
            "audio/alac",
        }
    )
    return {
        "format": str(codec) if codec is not None else None,
        "sample_rate": sample_rate,
        "bit_depth": bit_depth,
        "channels": channels,
        "bitrate": bitrate,
        "lossless": lossless,
    }


def _quality_label(quality: dict[str, Any]) -> str:
    parts: list[str] = []
    fmt = quality.get("format")
    if isinstance(fmt, str) and fmt:
        parts.append(fmt)
    bit_depth = quality.get("bit_depth")
    if isinstance(bit_depth, int):
        parts.append(f"{bit_depth}bit")
    sample_rate = quality.get("sample_rate")
    if isinstance(sample_rate, int):
        parts.append(f"{sample_rate}Hz")
    return " ".join(parts) if parts else "unknown"


def _probe_quality(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        audio = MutagenFile(str(path))
    except Exception:
        return None
    if audio is None:
        return None
    return _extract_quality(audio, path)


def _read_track(path: Path, relative: Path) -> ParsedTrackFile | None:
    try:
        audio = MutagenFile(str(path))
    except Exception:
        return None
    if audio is None:
        return None
    tags = _normalize_tags(audio)
    info = getattr(audio, "info", None)
    length = getattr(info, "length", None)
    duration: float | None = None
    if isinstance(length, (int, float)) and not isinstance(length, bool) and length >= 0:
        duration = float(length)

    title, title_oversized = _bounded_display_text(
        _first_tag(tags, "TITLE") or path.stem, MAX_TITLE_LENGTH
    )
    artist = _first_tag(tags, "ARTIST", "ARTISTS") or "Unknown Artist"
    albumartist, albumartist_oversized = _bounded_display_text(
        _first_tag(tags, "ALBUMARTIST", "ALBUM_ARTIST", "ARTIST") or artist,
        MAX_ALBUMARTIST_LENGTH,
    )
    album, album_oversized = _bounded_display_text(
        _first_tag(tags, "ALBUM") or "Unknown Album", MAX_ALBUM_LENGTH
    )
    date_text = _first_tag(tags, "DATE", "YEAR", "ORIGINALDATE")
    release_date, date_year = _parse_date_text(date_text)
    year_tag = _positive_int_or_none(_first_tag(tags, "YEAR"))
    year = year_tag if year_tag is not None and 1000 <= year_tag <= 9999 else date_year
    if not (isinstance(year, int) and 1000 <= year <= 9999):
        year = None

    track_raw = _first_tag(tags, "TRACKNUMBER", "TRACK")
    track_no, inline_track_total = _parse_number_pair(track_raw)
    track_total = (
        _positive_int_or_none(_first_tag(tags, "TRACKTOTAL", "TOTALTRACKS", "TRACK_TOTAL"))
        or inline_track_total
    )
    disc_raw = _first_tag(tags, "DISCNUMBER", "DISC")
    disc_no, inline_disc_total = _parse_number_pair(disc_raw)
    disc_total = (
        _positive_int_or_none(_first_tag(tags, "DISCTOTAL", "TOTALDISCS", "DISCS", "DISC_TOTAL"))
        or inline_disc_total
    )

    isrc, isrc_oversized = _import_isrc(tags)
    recording_mbid, recording_mbid_oversized = _tag_mbid(
        tags,
        "MUSICBRAINZ_TRACKID",
        "MUSICBRAINZ_TRACK_ID",
        "MUSICBRAINZ_RECORDINGID",
        "MUSICBRAINZ_RECORDING_ID",
    )
    album_mbid, album_mbid_oversized = _tag_mbid(
        tags,
        "MUSICBRAINZ_ALBUMID",
        "MUSICBRAINZ_ALBUM_ID",
        "MUSICBRAINZ_RELEASEID",
        "MUSICBRAINZ_RELEASE_ID",
    )
    artist_mbid, artist_mbid_oversized = _tag_mbid(
        tags,
        "MUSICBRAINZ_ALBUMARTISTID",
        "MUSICBRAINZ_ALBUMARTIST_ID",
        "MUSICBRAINZ_ARTISTID",
        "MUSICBRAINZ_ARTIST_ID",
    )
    barcode = _first_tag(tags, "BARCODE", "MUSICBRAINZ_BARCODE")
    label = _first_tag(tags, "LABEL", "ORGANIZATION", "PUBLISHER")
    compilation = _tag_bool(tags, "COMPILATION")
    explicit = _tag_bool(tags, "EXPLICIT")
    kind = _album_kind(
        _first_tag(tags, "RELEASETYPE", "RELEASE_TYPE", "MUSICBRAINZ_RELEASETYPE", "ALBUMTYPE")
    )
    return ParsedTrackFile(
        path=path,
        relative=relative,
        title=title,
        artist=artist,
        albumartist=albumartist,
        album=album,
        album_mbid=album_mbid,
        artist_mbid=artist_mbid,
        date_text=date_text,
        year=year,
        release_date=release_date,
        track_no=track_no,
        track_total=track_total,
        disc_no=disc_no,
        disc_total=disc_total,
        isrc=isrc,
        recording_mbid=recording_mbid,
        barcode=barcode,
        label=label,
        compilation=compilation,
        explicit=explicit,
        kind=kind,
        duration=duration,
        quality=_extract_quality(audio, path),
        tags=tags,
        oversized_tags=any(
            (
                title_oversized,
                albumartist_oversized,
                album_oversized,
                isrc_oversized,
                recording_mbid_oversized,
                album_mbid_oversized,
                artist_mbid_oversized,
            )
        ),
    )


def _iter_audio_files(
    root: Path, sidecar_index: dict[str, list[str]] | None = None
) -> list[tuple[Path, Path]]:
    root_resolved = root.resolve()
    found: list[tuple[Path, Path]] = []

    def walk(directory: Path) -> None:
        try:
            with os.scandir(directory) as scan:
                entries = sorted(
                    (Path(entry.path) for entry in scan),
                    key=lambda entry: entry.name,
                )
        except OSError:
            return
        if sidecar_index is not None:
            try:
                relative_dir = directory.relative_to(root_resolved).as_posix()
            except ValueError:
                relative_dir = ""
            if relative_dir == ".":
                relative_dir = ""
            sidecar_index[relative_dir] = order_sidecar_names(
                entry.name for entry in entries
            )
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    walk(entry)
                elif entry.is_file() and entry.suffix.lower() in AUDIO_EXTENSIONS:
                    resolved = entry.resolve()
                    if not resolved.is_relative_to(root_resolved):
                        continue
                    found.append((resolved, resolved.relative_to(root_resolved)))
            except OSError:
                continue

    walk(root_resolved)
    return found


def _find_artist(db: Session, name: str) -> Artist | None:
    artist = db.scalar(select(Artist).where(Artist.name == name).order_by(Artist.id).limit(1))
    if artist is not None:
        return artist
    return db.scalar(
        select(Artist)
        .where(func.lower(Artist.name) == name.strip().casefold())
        .order_by(Artist.id)
        .limit(1)
    )


def _find_album(db: Session, artist_id: int, title: str) -> Album | None:
    return db.scalar(
        select(Album)
        .where(
            Album.artist_id == artist_id,
            func.lower(Album.title) == title.strip().casefold(),
        )
        .order_by(Album.id)
        .limit(1)
    )


_IMPORT_MB_FAILURE_LIMIT = 5


class _ImportMusicBrainzState:
    """Track MusicBrainz availability and deferred lookups for one import run."""

    def __init__(self) -> None:
        self.consecutive_failures = 0
        self.circuit_open = False
        self.deferred_tracks: set[str] = set()

    def record_success(self) -> None:
        self.consecutive_failures = 0

    def record_failure(self) -> None:
        self.consecutive_failures += 1
        if self.consecutive_failures >= _IMPORT_MB_FAILURE_LIMIT:
            self.circuit_open = True


def _lookup_import_release_mbid(
    album_mbid: str | None,
    parsed: ParsedTrackFile,
    provider: MusicBrainzProvider,
    state: _ImportMusicBrainzState,
) -> tuple[str | None, bool]:
    """Return the barcode release MBID lookup result without mutating ORM state."""
    if album_mbid is not None or not parsed.barcode:
        return None, False
    if state.circuit_open:
        return None, True
    try:
        release_mbid = _provider_mbid(provider.lookup_release_by_barcode(parsed.barcode))
    except MusicBrainzProviderError:
        state.record_failure()
        return None, True
    state.record_success()
    return release_mbid, False


def _lookup_import_release(
    album: Album,
    parsed: ParsedTrackFile,
    provider: MusicBrainzProvider,
    state: _ImportMusicBrainzState,
) -> bool:
    """Look up the album release MBID by barcode.

    Returns True when the lookup is deferred because MusicBrainz is unavailable.
    """
    release_mbid, deferred = _lookup_import_release_mbid(
        album.mbid, parsed, provider, state
    )
    if release_mbid and not album.mbid:
        album.mbid = release_mbid
    return deferred


def _match_track_import(
    parsed: ParsedTrackFile,
    provider: MusicBrainzProvider,
    state: _ImportMusicBrainzState | None = None,
) -> tuple[str | None, float, str, bool]:
    recording_mbid = _provider_mbid(parsed.recording_mbid)
    if recording_mbid:
        return recording_mbid, CONFIDENCE_TAG, "tag", False
    if state is not None and state.circuit_open:
        return None, 0.0, "deferred", True
    try:
        match: RecordingMatch = provider.match_recording(
            isrc=parsed.isrc,
            title=parsed.title,
            artist=parsed.artist,
            duration=parsed.duration,
        )
    except MusicBrainzProviderError:
        if state is None:
            raise
        state.record_failure()
        return None, 0.0, "deferred", True
    if state is not None:
        state.record_success()
    match_mbid = _provider_mbid(match.mbid)
    if match_mbid:
        if match.matched_by == "isrc":
            confidence = CONFIDENCE_ISRC
            source = "isrc"
        else:
            confidence = CONFIDENCE_NAME_DURATION
            source = "name_duration"
        needs_review = confidence < REVIEW_THRESHOLD
        return match_mbid, confidence, source, needs_review
    return None, 0.0, "none", True


_FileSignature = tuple[int, int, int]


def _import_file_signature(path: Path) -> _FileSignature | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return (info.st_ino, info.st_size, info.st_mtime_ns)


def _import_review_marker(track: Track | None) -> str | None:
    if track is None:
        return None
    extra = track.extra if isinstance(track.extra, dict) else {}
    marker = extra.get("import_review")
    if marker in ("ignored", "matched"):
        return str(marker)
    return None


def _explicit_import_decision(track: Track) -> tuple[str | None, float, str]:
    extra = track.extra if isinstance(track.extra, dict) else {}
    source = extra.get("match_source")
    if not isinstance(source, str) or not source:
        source = "tag" if track.mbid else "none"
    confidence = track.confidence if track.confidence is not None else 0.0
    return track.mbid, float(confidence), source


def _decide_import_track_match(
    parsed: ParsedTrackFile,
    existing: Track | None,
    provider: MusicBrainzProvider,
    state: _ImportMusicBrainzState | None,
) -> tuple[str | None, float, str, bool]:
    if existing is not None and _import_review_marker(existing) is not None:
        mbid, confidence, match_source = _explicit_import_decision(existing)
        return mbid, confidence, match_source, False
    return _match_track_import(parsed, provider, state)


def _reconcile_explicit_import_decision(
    existing: Track | None,
    match_result: tuple[str | None, float, str, bool],
) -> tuple[str | None, float, str, bool, str | None]:
    marker = _import_review_marker(existing)
    if marker is not None and existing is not None:
        mbid, confidence, match_source = _explicit_import_decision(existing)
        return mbid, confidence, match_source, False, marker
    return (*match_result, marker)


def _upsert_import_track(
    db: Session,
    parsed: ParsedTrackFile,
    artist: Artist,
    album: Album,
    provider: MusicBrainzProvider,
    state: _ImportMusicBrainzState | None = None,
    *,
    file_signature: _FileSignature | None = None,
    match_result: tuple[str | None, float, str, bool] | None = None,
    had_existing: bool | None = None,
    locked: bool = False,
) -> Track | None:
    path_key = parsed.relative.as_posix()
    if locked:
        existing = db.execute(
            select(Track)
            .where(Track.path == path_key)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        known_had_existing = (
            bool(had_existing) if had_existing is not None else existing is not None
        )
        if known_had_existing and existing is None:
            return None
        if match_result is None:
            match_result = _decide_import_track_match(parsed, existing, provider, state)
    else:
        with db.no_autoflush:
            existing = db.scalar(
                select(Track)
                .where(Track.path == path_key)
                .execution_options(populate_existing=True)
            )
        known_had_existing = existing is not None if had_existing is None else bool(had_existing)
        if match_result is None:
            match_result = _decide_import_track_match(parsed, existing, provider, state)
        if file_signature is not None:
            album_lock(db, normalize_album_dir(parsed.relative.parent.as_posix()))
            if _import_file_signature(parsed.path) != file_signature:
                return None
            existing = db.execute(
                select(Track)
                .where(Track.path == path_key)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            if known_had_existing and existing is None:
                return None
    mbid, confidence, match_source, needs_review, explicit_marker = (
        _reconcile_explicit_import_decision(existing, match_result)
    )
    extra: dict[str, Any] = dict(existing.extra or {}) if existing is not None else {}
    extra.update(
        {
            "duration": parsed.duration,
            "track_number": parsed.track_no,
            "track_total": parsed.track_total,
            "disc_number": parsed.disc_no,
            "disc_total": parsed.disc_total,
            "quality": parsed.quality,
            "metadata": parsed.tags,
            "match_source": match_source,
            "needs_review": needs_review,
        }
    )
    if match_source == "deferred" and explicit_marker is None:
        extra["mb_lookup"] = "deferred"
        if state is not None:
            state.deferred_tracks.add(path_key)
    else:
        extra.pop("mb_lookup", None)
    if existing is None:
        track = Track(
            album_id=album.id,
            title=parsed.title,
            path=path_key,
            isrc=parsed.isrc,
            mbid=mbid,
            confidence=confidence,
            extra=extra,
        )
        db.add(track)
    else:
        existing.album_id = album.id
        existing.title = parsed.title
        existing.isrc = parsed.isrc
        existing.mbid = mbid
        existing.confidence = confidence
        existing.extra = extra
        track = existing
    if parsed.artist_mbid and not artist.mbid:
        artist.mbid = parsed.artist_mbid
    return track


def _album_root_key(directories: set[str]) -> str:
    unique = sorted(directories)
    if not unique:
        return ""
    if len(unique) == 1:
        return unique[0]
    return normalize_album_dir(posixpath.commonpath(unique))


def _update_import_artwork(
    album_objects: dict[int, Album],
    album_dirs: dict[int, set[str]],
    album_audio: dict[int, list[Path]],
    sidecar_index: dict[str, list[str]],
    root_resolved: Path,
) -> None:
    roots_by_album = {
        album_id: _album_root_key(dirs) for album_id, dirs in album_dirs.items()
    }
    albums_by_dir: dict[str, set[int]] = {}
    for album_id, root_key in roots_by_album.items():
        albums_by_dir.setdefault(root_key, set()).add(album_id)
    for album_id, album in album_objects.items():
        root_key = roots_by_album.get(album_id, "")
        album_dir = (
            (root_resolved / root_key).resolve() if root_key else root_resolved
        )
        detected: dict[str, Any] | None = None
        if album_dir.is_relative_to(root_resolved) and album_dir.is_dir():
            detected = detect_local_art(
                album_dir,
                album_audio.get(album_id, []),
                library_root=root_resolved,
                sidecar_names=sidecar_index.get(root_key, []),
                allow_sidecar=len(albums_by_dir.get(root_key, set())) <= 1,
            )
        extra = dict(album.extra or {})
        if detected is None:
            extra.pop("local_art", None)
        else:
            extra["local_art"] = detected
        album.extra = extra


def _handle_import(db: Session, job: Job, settings: Settings) -> None:
    if _refresh_paused(db, job):
        return
    root = Path(settings.library_path)
    if not root.is_dir():
        raise LibraryJobError(f"Library path does not exist or is not a directory: {root}")
    root_resolved = root.resolve()
    sidecar_index: dict[str, list[str]] = {}
    audio_files = _iter_audio_files(root, sidecar_index)
    total = len(audio_files)
    if total == 0:
        job.progress = 100
        db.commit()
        return

    provider = musicbrainz_provider_for(db, settings)
    mb_state = _ImportMusicBrainzState()
    artist_cache: dict[str, Artist] = {}
    album_cache: dict[tuple[int, str], Album] = {}
    album_objects: dict[int, Album] = {}
    album_dirs: dict[int, set[str]] = {}
    album_audio: dict[int, list[Path]] = {}
    oversized_imports = 0
    try:
        for index, (path, relative) in enumerate(audio_files, start=1):
            file_signature = _import_file_signature(path)
            parsed = _read_track(path, relative) if file_signature is not None else None
            if parsed is not None:
                path_key = relative.as_posix()
                with db.no_autoflush:
                    existing_track = db.scalar(
                        select(Track)
                        .where(Track.path == path_key)
                        .execution_options(populate_existing=True)
                    )
                    pre_artist = _find_artist(db, parsed.albumartist)
                    pre_album = (
                        _find_album(db, int(pre_artist.id), parsed.album)
                        if pre_artist is not None and pre_artist.id is not None
                        else None
                    )
                    lock_key: str | None = None
                    if pre_album is not None and pre_album.id is not None:
                        existing_dir = album_dir_for(db, int(pre_album.id))
                        if existing_dir is not None:
                            lock_key = normalize_album_dir(existing_dir)
                    if lock_key is None:
                        lock_key = normalize_album_dir(relative.parent.as_posix())

                album_mbid = pre_album.mbid if pre_album is not None else None
                if album_mbid is None:
                    album_mbid = parsed.album_mbid
                release_mbid, album_deferred = _lookup_import_release_mbid(
                    album_mbid, parsed, provider, mb_state
                )
                track_match = _decide_import_track_match(
                    parsed, existing_track, provider, mb_state
                )

                album_lock(db, lock_key or "")
                if _import_file_signature(path) == file_signature:
                    artist_key = parsed.albumartist.strip().casefold()
                    artist = artist_cache.get(artist_key)
                    if artist is None:
                        artist = _find_artist(db, parsed.albumartist)
                        if artist is None:
                            artist = Artist(
                                name=parsed.albumartist,
                                mbid=parsed.artist_mbid,
                                monitored=False,
                                policy="all",
                                extra={},
                            )
                            db.add(artist)
                            db.flush()
                        artist_cache[artist_key] = artist
                    elif parsed.artist_mbid and not artist.mbid:
                        artist.mbid = parsed.artist_mbid

                    album_key = (artist.id, parsed.album.strip().casefold())
                    album = album_cache.get(album_key)
                    if album is None:
                        album = _find_album(db, artist.id, parsed.album)
                        if album is None:
                            album = Album(
                                artist_id=artist.id,
                                title=parsed.album,
                                kind=parsed.kind,
                                status="owned",
                                extra={},
                            )
                            db.add(album)
                            db.flush()
                        album_cache[album_key] = album
                    if parsed.album_mbid and not album.mbid:
                        album.mbid = parsed.album_mbid
                    if release_mbid and not album.mbid:
                        album.mbid = release_mbid
                    if parsed.release_date is not None and album.release_date is None:
                        album.release_date = parsed.release_date
                    album.kind = parsed.kind or album.kind
                    album.status = "owned"
                    album_extra = dict(album.extra or {})
                    album_extra.update(
                        {
                            "year": parsed.year,
                            "date": parsed.date_text,
                            "barcode": parsed.barcode,
                            "label": parsed.label,
                            "compilation": parsed.compilation,
                            "explicit": parsed.explicit,
                            "kind": parsed.kind,
                        }
                    )
                    if album_deferred:
                        album_extra["mb_lookup"] = "deferred"
                    else:
                        album_extra.pop("mb_lookup", None)
                    if not album_extra.get("quality"):
                        album_extra["quality"] = _quality_label(parsed.quality)
                    album.extra = album_extra
                    album_identifier = int(album.id or 0)
                    album_objects[album_identifier] = album
                    album_dirs.setdefault(album_identifier, set()).add(
                        normalize_album_dir(relative.parent.as_posix())
                    )
                    album_audio.setdefault(album_identifier, []).append(path)

                    imported = _upsert_import_track(
                        db,
                        parsed,
                        artist,
                        album,
                        provider,
                        mb_state,
                        match_result=track_match,
                        had_existing=existing_track is not None,
                        locked=True,
                    )
                    if imported is not None and parsed.oversized_tags:
                        oversized_imports += 1

            job.progress = int(index * 100 / total)
            db.commit()
            if _refresh_paused(db, job):
                db.commit()
                return
        if oversized_imports:
            _record_warning(
                job,
                f"{oversized_imports} imported files had oversized tags; shortened "
                "display text uses deterministic suffixes and original values "
                "remain in metadata.",
            )
        if mb_state.deferred_tracks:
            _record_warning(
                job,
                "MusicBrainz was unavailable; "
                f"{len(mb_state.deferred_tracks)} tracks were imported without "
                "MusicBrainz IDs. Run the import again later to fill them in.",
            )
        _update_import_artwork(
            album_objects, album_dirs, album_audio, sidecar_index, root_resolved
        )
        job.progress = 100
        db.commit()
    finally:
        _close_provider(provider)


# ---------------------------------------------------------------------------
# Download


def _safe_id(value: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", value).strip("._")
    return cleaned or "unknown"


def _contained(root: Path, candidate: Path, label: str) -> Path:
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise LibraryJobError(f"{label} escapes its root: {candidate}")
    return resolved


def _validate_relative_path(relative: Path) -> Path:
    if relative.is_absolute() or not relative.parts:
        raise LibraryJobError(f"Track path must be relative: {relative}")
    if any(part in ("", ".", "..") for part in relative.parts):
        raise LibraryJobError(f"Track path contains unsafe segments: {relative}")
    return relative


def _string_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        result: list[str] = []
        for item in value:
            if isinstance(item, dict):
                name = item.get("name")
                if isinstance(name, str) and name.strip():
                    result.append(name.strip())
            elif item is not None:
                text = str(item).strip()
                if text:
                    result.append(text)
        return result
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _fetch_cover(db: Session, url: str | None, settings: Settings) -> bytes | None:
    if not url:
        return None
    text = url.strip()
    if not text:
        return None
    host = (urlsplit(text).hostname or "").lower().rstrip(".")
    if host == "resources.tidal.com" or host.endswith(".resources.tidal.com"):
        return fetch_tidal_artwork(db, settings, text, max_bytes=MAX_ARTWORK_BYTES)
    return fetch_bytes(text, allowed_hosts=ARTWORK_HOSTS, max_bytes=MAX_ARTWORK_BYTES)


def _safe_warning(text: str) -> str:
    cleaned = _QUERY_RE.sub(r"\1", str(text)).strip()
    return " ".join(cleaned.split())


def _record_warning(job: Job, warning: str) -> None:
    message = _safe_warning(warning)
    if not message:
        return
    extra = dict(job.extra) if isinstance(job.extra, dict) else {}
    warnings = extra.get("warnings")
    items = list(warnings) if isinstance(warnings, list) else []
    if message not in items:
        items.append(message)
    extra["warnings"] = items
    job.extra = extra


def _normalize_title(value: Any) -> str:
    text = str(value or "").strip().casefold()
    return _WHITESPACE_RE.sub(" ", text)


def _select_album_edition(
    source: Any,
    album: dict[str, Any],
    *,
    requested_id: str | None = None,
) -> dict[str, Any]:
    if requested_id is not None:
        requested = str(requested_id).strip()
        if str(album.get("id") or "") != requested:
            raise LibraryJobError("TIDAL no longer offers this exact release")
        return album
    album_id = str(album["id"])
    album_title = _normalize_title(album.get("title"))
    artist_id = str(album.get("artist_id") or "")
    required = ("explicit", "quality", "immersive", "deluxe", "track_count", "date")
    summaries: list[dict[str, Any]] = []
    if artist_id:
        try:
            raw_summaries = source.discography(artist_id)
        except ProviderBlocked:
            raise
        except Exception:
            raw_summaries = []
        if isinstance(raw_summaries, list):
            for raw in raw_summaries:
                if not isinstance(raw, dict):
                    continue
                candidate_id = str(raw.get("id") or "")
                if not candidate_id:
                    continue
                if _normalize_title(raw.get("title")) != album_title:
                    continue
                if candidate_id == album_id:
                    summaries.append(dict(album))
                    continue
                candidate = dict(raw)
                if any(key not in candidate for key in required):
                    try:
                        detail = source.album(candidate_id)
                    except ProviderBlocked:
                        raise
                    except Exception:
                        detail = None
                    if isinstance(detail, dict):
                        candidate = detail
                summaries.append(candidate)
    if not any(str(item.get("id")) == album_id for item in summaries):
        summaries.append(dict(album))
    selected = pick_version(summaries)
    if selected is None:
        return album
    selected_id = str(selected.get("id"))
    if selected_id == album_id:
        return album
    chosen = source.album(selected_id)
    if not isinstance(chosen, dict):
        raise LibraryJobError(f"TIDAL returned an invalid album for {selected_id}")
    return chosen


def _build_download_plans(
    album: dict[str, Any],
    provider: MusicBrainzProvider,
    root: Path,
) -> tuple[list[DownloadTrackPlan], Path, Path, str | None, dict[str, Any]]:
    album_id = str(album.get("id") or "").strip()
    title = str(album.get("title") or "").strip()
    album_artist = str(album.get("artist") or "").strip() or "Unknown Artist"
    if not album_id:
        raise LibraryJobError("TIDAL album is missing an id")
    if not title:
        raise LibraryJobError("TIDAL album is missing a title")

    date_text = album.get("date")
    if not isinstance(date_text, str) or not date_text.strip():
        date_text = None
    release_date, date_year = _parse_date_text(date_text)
    year_value = _positive_int_or_none(album.get("year"))
    if year_value is None or not (1000 <= year_value <= 9999):
        year_value = date_year if date_year is not None and 1000 <= date_year <= 9999 else None

    barcode = str(album.get("barcode") or "").strip() or None
    explicit = bool(album.get("explicit"))
    kind = _album_kind(str(album.get("kind") or "album"))
    label = str(album.get("label") or "").strip() or None
    compilation = bool(album.get("compilation")) or kind == "compilation"
    path_album_artist = "Various Artists" if compilation else album_artist
    cover_url = album.get("cover")
    cover_url_text = (
        cover_url.strip() if isinstance(cover_url, str) and cover_url.strip() else None
    )

    album_mbid = provider.lookup_release_by_barcode(barcode) if barcode else None
    raw_tracks = album.get("tracks")
    if not isinstance(raw_tracks, list) or not raw_tracks:
        raise LibraryJobError(f"TIDAL album {album_id} has no tracks")
    tracks = [dict(item) for item in raw_tracks if isinstance(item, dict)]
    if not tracks:
        raise LibraryJobError(f"TIDAL album {album_id} has no usable tracks")

    plans: list[DownloadTrackPlan] = []
    album_relative: Path | None = None
    seen_paths: set[str] = set()
    player_artist_names: list[str] = []
    for index, track in enumerate(tracks, start=1):
        tidal_track_id = str(track.get("id") or "").strip()
        if not tidal_track_id:
            raise LibraryJobError(f"TIDAL track in album {album_id} is missing an id")
        track_title = str(track.get("title") or "").strip() or f"Track {index}"
        artist = str(track.get("artist") or "").strip() or album_artist
        artists = _string_list(track.get("artists")) or [artist]
        if artist not in player_artist_names:
            player_artist_names.append(artist)
        disc = _positive_int_or_none(track.get("disc")) or 1
        discs = _positive_int_or_none(track.get("discs")) or max(disc, 1)
        if discs < disc:
            discs = disc
        track_no = _positive_int_or_none(track.get("track")) or index
        raw_isrc = str(track.get("isrc") or "").strip()
        isrc = raw_isrc.upper() if raw_isrc else None

        match = provider.match_recording(
            isrc=isrc, title=track_title, artist=artist, duration=None
        )
        track_mbid = match.mbid
        if match.matched_by == "isrc":
            confidence = CONFIDENCE_ISRC
            match_source = "isrc"
        elif match.matched_by == "name_duration":
            confidence = CONFIDENCE_NAME_DURATION
            match_source = "name_duration"
        else:
            confidence = 0.0
            match_source = "none"
        needs_review = track_mbid is None or confidence < REVIEW_THRESHOLD

        metadata: dict[str, Any] = {
            "albumartist": path_album_artist,
            "album": title,
            "year": year_value,
            "disc": disc,
            "discs": discs,
            "track": track_no,
            "title": track_title,
            "artist": artist,
            "artists": artists,
            "isrc": isrc or "",
            "barcode": barcode or "",
            "explicit": explicit,
            "compilation": compilation,
            "label": label or "",
            "tidal_track_id": tidal_track_id,
            "tidal_album_id": album_id,
            "musicbrainz_albumid": album_mbid or "",
            "musicbrainz_albumartistid": "",
            "musicbrainz_artistid": [],
            "musicbrainz_trackid": track_mbid or "",
            "musicbrainz_recordingid": track_mbid or "",
            "musicbrainz_releasegroupid": "",
        }
        relative = _validate_relative_path(track_path(metadata))
        relative_key = relative.as_posix()
        if relative_key in seen_paths:
            raise LibraryJobError(f"Duplicate destination path for track: {relative_key}")
        seen_paths.add(relative_key)
        if album_relative is None:
            album_relative = relative.parent
        elif relative.parent != album_relative:
            raise LibraryJobError("Tracks resolved to different album folders")
        destination = root / relative
        _contained(root, destination, "Track destination")
        plans.append(
            DownloadTrackPlan(
                tidal_track_id=tidal_track_id,
                title=track_title,
                isrc=isrc,
                mbid=track_mbid,
                confidence=confidence,
                match_source=match_source,
                needs_review=needs_review,
                track_no=track_no,
                disc=disc,
                discs=discs,
                metadata=metadata,
                relative_path=relative,
                destination=destination,
            )
        )

    assert album_relative is not None
    album_destination = root / album_relative
    resolved_album = _contained(root, album_destination, "Album destination")
    if resolved_album == root.resolve():
        raise LibraryJobError("Album destination must be a folder inside the library")

    album_meta: dict[str, Any] = {
        "album_id": album_id,
        "title": title,
        "artist": album_artist,
        "artist_id": str(album.get("artist_id") or "").strip() or None,
        "cover": cover_url_text,
        "release_date": release_date,
        "year": year_value,
        "date": date_text,
        "barcode": barcode,
        "explicit": explicit,
        "kind": kind,
        "label": label,
        "compilation": compilation,
        "mbid": album_mbid,
        "quality": album.get("quality"),
        "immersive": album.get("immersive"),
        "deluxe": album.get("deluxe"),
        "track_count": album.get("track_count"),
    }
    return plans, album_destination, resolved_album, cover_url_text, album_meta


def _existing_track_matches(path: Path, plan: DownloadTrackPlan) -> bool:
    if not path.is_file() or not verify_flac(path):
        return False
    try:
        audio = MutagenFile(str(path))
    except Exception:
        return False
    if audio is None:
        return False
    tags = _normalize_tags(audio)
    existing_tidal = _first_tag(tags, "TIDAL_TRACK_ID", "TIDALTRACKID")
    existing_isrc = _first_tag(tags, "ISRC")
    if existing_tidal:
        if existing_tidal != plan.tidal_track_id:
            return False
        if plan.isrc and existing_isrc:
            return existing_isrc.upper() == plan.isrc.upper()
        return True
    if plan.isrc and existing_isrc:
        return existing_isrc.upper() == plan.isrc.upper()
    return False


@dataclass
class _ExistingTrackFile:
    path: Path
    relative_path: Path
    track_id: int | None
    mbid: str | None
    isrc: str | None
    tidal_track_id: str | None
    disc_no: int | None
    track_no: int | None


@dataclass
class _UpgradeDecision:
    existing: _ExistingTrackFile
    plan: DownloadTrackPlan
    staged_path: Path
    old_quality: dict[str, Any]
    new_quality: dict[str, Any] | None
    better: bool
    op_id: str
    old_sha256: str | None
    already_installed: bool = False
    installed_quality: dict[str, Any] | None = None


@dataclass
class _InstalledTrack:
    plan: DownloadTrackPlan
    relative_path: Path
    quality: dict[str, Any] | None
    track_id: int | None = None
    op_id: str | None = None


def _normalize_mbid(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return text or None


def _normalize_isrc_value(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().upper()
    return text or None


def _normalize_tidal_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _upgrade_track_id(
    existing: _ExistingTrackFile, plan: DownloadTrackPlan
) -> int | str:
    if existing.track_id is not None:
        return existing.track_id
    return plan.tidal_track_id


def _upgrade_relative_path(root: Path, existing: _ExistingTrackFile) -> Path:
    relative = existing.relative_path
    if relative.is_absolute():
        try:
            relative = Path(os.path.abspath(existing.path)).relative_to(
                Path(os.path.abspath(root))
            )
        except ValueError:
            pass
    return relative


def _upgrade_op_id(
    job_id: int | None, root: Path, existing: _ExistingTrackFile
) -> str:
    if existing.track_id is not None:
        return f"upgrade:{job_id}:track:{existing.track_id}"
    relative = _upgrade_relative_path(root, existing).as_posix()
    digest = hashlib.sha1(relative.encode("utf-8")).hexdigest()[:16]
    return f"upgrade:{job_id}:file:{digest}"


def _recycle_intent_path(root: Path, op_id: str) -> Path:
    digest = hashlib.sha256(op_id.encode("utf-8")).hexdigest()[:24]
    return root / recycle.RECYCLE_DIR_NAME / f"upgrade-intent-{digest}.json"


_CHMOD_TOLERATED_ERRNOS = frozenset(
    {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP}
)


def _set_installed_mode(fd: int, mode: int, path: Path) -> None:
    try:
        os.fchmod(fd, mode)
    except OSError as exc:
        if exc.errno not in _CHMOD_TOLERATED_ERRNOS:
            raise
        logger.warning(
            "could not set permissions on %s; the filesystem manages them",
            path,
        )


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_directory(path: Path) -> None:
    fsync_directory(path)


def _write_recycle_manifest(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, sort_keys=True).encode("utf-8")
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        try:
            offset = 0
            while offset < len(data):
                written = os.write(fd, data[offset:])
                if written <= 0:
                    raise OSError("Short write while writing upgrade intent")
                offset += written
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, path)
        _fsync_directory(path.parent)
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_recycle_intent(root: Path, op_id: str) -> dict[str, Any] | None:
    path = _recycle_intent_path(root, op_id)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("op_id") != op_id:
        return None
    return payload


def _update_recycle_intent(
    root: Path,
    op_id: str,
    *,
    state: str,
    old_sha256: str | None = None,
    new_sha256: str | None = None,
) -> None:
    payload = _read_recycle_intent(root, op_id)
    if payload is None:
        payload = {
            "op_id": op_id,
        }
    payload["state"] = state
    if old_sha256 is not None:
        payload["old_sha256"] = old_sha256
    if new_sha256 is not None:
        payload["new_sha256"] = new_sha256
    _write_recycle_manifest(_recycle_intent_path(root, op_id), payload)


def _file_sha256(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _upgrade_manifest_path(root: Path, payload: dict[str, Any]) -> Path | None:
    raw = payload.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return None
    relative = Path(raw.strip())
    if relative.is_absolute() or ".." in relative.parts:
        return None
    return root / relative


def _reconcile_upgrade_manifests(
    root: Path, job_id: int
) -> tuple[set[str], str | None, Path | None]:
    recycle_dir = root / recycle.RECYCLE_DIR_NAME
    if not recycle_dir.is_dir():
        return set(), None, None
    prefix = f"upgrade:{job_id}:"
    states: list[tuple[str, Path, str]] = []
    for entry in sorted(recycle_dir.iterdir()):
        if not entry.name.startswith("upgrade-intent-"):
            continue
        if not entry.name.endswith(recycle.MANIFEST_SUFFIX):
            continue
        try:
            payload = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        op_id = payload.get("op_id")
        if not isinstance(op_id, str) or not op_id.startswith(prefix):
            continue
        live_path = _upgrade_manifest_path(root, payload)
        old_sha256 = payload.get("old_sha256")
        new_sha256 = payload.get("new_sha256")
        if live_path is None or not isinstance(old_sha256, str) or not old_sha256:
            return set(), op_id, live_path
        if not isinstance(new_sha256, str) or not new_sha256:
            return set(), op_id, live_path
        live_exists = live_path.exists() or live_path.is_symlink()
        live_sha256 = _file_sha256(live_path) if live_exists else None
        if live_exists and live_sha256 == new_sha256:
            states.append(("adopt", live_path, op_id))
        elif live_exists and live_sha256 == old_sha256:
            states.append(("redo", live_path, op_id))
        else:
            return set(), op_id, live_path
    adopted: set[str] = set()
    for action, live_path, op_id in states:
        if action != "adopt":
            continue
        _fsync_file(live_path)
        _fsync_directory(live_path.parent)
        adopted.add(op_id)
    return adopted, None, None


def _cleanup_published_upgrade_manifests(root: Path, job_id: int) -> None:
    recycle_dir = root / recycle.RECYCLE_DIR_NAME
    if not recycle_dir.is_dir():
        return
    prefix = f"upgrade:{job_id}:"
    removed = False
    for entry in sorted(recycle_dir.iterdir()):
        if not entry.name.startswith("upgrade-intent-"):
            continue
        if not entry.name.endswith(recycle.MANIFEST_SUFFIX):
            continue
        try:
            payload = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        op_id = payload.get("op_id")
        if not isinstance(op_id, str) or not op_id.startswith(prefix):
            continue
        live_path = _upgrade_manifest_path(root, payload)
        new_sha256 = payload.get("new_sha256")
        if live_path is None or not isinstance(new_sha256, str) or not new_sha256:
            continue
        if not live_path.is_file():
            continue
        if _file_sha256(live_path) != new_sha256:
            continue
        _fsync_file(live_path)
        _fsync_directory(live_path.parent)
        try:
            entry.unlink()
        except FileNotFoundError:
            continue
        removed = True
    if removed:
        _fsync_directory(recycle_dir)


def _remove_install_manifest(root: Path, op_id: str) -> None:
    path = _recycle_intent_path(root, op_id)
    try:
        path.unlink()
    except FileNotFoundError:
        return
    _fsync_directory(path.parent)


def _write_recycle_intent(
    root: Path,
    op_id: str,
    source: Path,
    *,
    old_sha256: str | None = None,
    new_sha256: str | None = None,
    state: str = "preserving",
) -> Path:
    recycle_dir = root / recycle.RECYCLE_DIR_NAME
    recycle_dir.mkdir(parents=True, exist_ok=True)
    root_abs = Path(os.path.abspath(root))
    source_abs = Path(os.path.abspath(source))
    relative = source_abs.relative_to(root_abs).as_posix()
    payload: dict[str, Any] = {
        "op_id": op_id,
        "path": relative,
        "state": state,
    }
    if old_sha256 is not None:
        payload["old_sha256"] = old_sha256
    if new_sha256 is not None:
        payload["new_sha256"] = new_sha256
    path = _recycle_intent_path(root, op_id)
    _write_recycle_manifest(path, payload)
    return path


def _find_existing_album_row(
    db: Session, album_meta: dict[str, Any], album_relative: Path
) -> Album | None:
    album_id = str(album_meta.get("album_id") or "").strip()
    if album_id:
        row = db.execute(
            select(Album)
            .where(Album.tidal_id == album_id)
            .order_by(Album.id)
            .limit(1)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if row is not None:
            return row
    artist_name = str(album_meta.get("artist") or "")
    artist_tidal_id = album_meta.get("artist_id")
    artist: Artist | None = None
    if isinstance(artist_tidal_id, str) and artist_tidal_id.strip():
        artist = db.execute(
            select(Artist)
            .where(Artist.tidal_id == artist_tidal_id.strip())
            .order_by(Artist.id)
            .limit(1)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
    if artist is None and artist_name:
        artist = _find_artist(db, artist_name)
    album_title = str(album_meta.get("title") or "")
    if artist is not None and album_title:
        row = db.execute(
            select(Album)
            .where(
                Album.artist_id == artist.id,
                func.lower(Album.title) == album_title.strip().casefold(),
            )
            .order_by(Album.id)
            .limit(1)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if row is not None:
            return row
    prefix = album_relative.as_posix().rstrip("/") + "/"
    sample = db.execute(
        select(Track)
        .where(Track.path.like(f"{prefix}%"))
        .order_by(Track.id)
        .limit(1)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if sample is not None:
        return db.execute(
            select(Album)
            .where(Album.id == sample.album_id)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
    return None


def _build_existing_upgrade_items(
    db: Session,
    root: Path,
    destination_album: Path,
    album_relative: Path,
    album_row: Album | None,
) -> list[_ExistingTrackFile]:
    items: dict[str, _ExistingTrackFile] = {}
    db_tracks: list[Track] = []
    if album_row is not None:
        db_tracks = list(
            db.execute(
                select(Track)
                .where(Track.album_id == album_row.id)
                .order_by(Track.id)
                .execution_options(populate_existing=True)
            )
            .scalars()
            .all()
        )
    for track in db_tracks:
        rel = Path(track.path)
        abs_path = rel if rel.is_absolute() else root / rel
        parsed = _read_track(abs_path, rel) if abs_path.is_file() else None
        extra = track.extra if isinstance(track.extra, dict) else {}
        meta = extra.get("metadata") if isinstance(extra.get("metadata"), dict) else {}
        mbid = _normalize_mbid(track.mbid) or _normalize_mbid(
            parsed.recording_mbid if parsed is not None else None
        )
        isrc = _normalize_isrc_value(track.isrc) or _normalize_isrc_value(
            parsed.isrc if parsed is not None else None
        )
        tidal_track_id = _normalize_tidal_id(extra.get("tidal_id"))
        if tidal_track_id is None and isinstance(meta, dict):
            tidal_track_id = _normalize_tidal_id(meta.get("tidal_track_id"))
        if tidal_track_id is None and parsed is not None:
            tidal_track_id = _normalize_tidal_id(
                _first_tag(parsed.tags, "TIDAL_TRACK_ID", "TIDALTRACKID")
            )
        disc_no = _positive_int_or_none(extra.get("disc_number"))
        if disc_no is None and parsed is not None:
            disc_no = parsed.disc_no
        track_no = _positive_int_or_none(extra.get("track_number"))
        if track_no is None and parsed is not None:
            track_no = parsed.track_no
        key = (
            abs_path.resolve().as_posix()
            if abs_path.exists()
            else abs_path.absolute().as_posix()
        )
        items[key] = _ExistingTrackFile(
            path=abs_path,
            relative_path=rel,
            track_id=int(track.id),
            mbid=mbid,
            isrc=isrc,
            tidal_track_id=tidal_track_id,
            disc_no=disc_no,
            track_no=track_no,
        )
    for abs_path, rel_in_album in _iter_audio_files(destination_album):
        key = abs_path.resolve().as_posix()
        if key in items:
            continue
        rel = album_relative / rel_in_album
        parsed = _read_track(abs_path, rel)
        mbid = _normalize_mbid(parsed.recording_mbid if parsed is not None else None)
        isrc = _normalize_isrc_value(parsed.isrc if parsed is not None else None)
        tidal_track_id = (
            _normalize_tidal_id(
                _first_tag(parsed.tags, "TIDAL_TRACK_ID", "TIDALTRACKID")
            )
            if parsed is not None
            else None
        )
        items[key] = _ExistingTrackFile(
            path=abs_path,
            relative_path=rel,
            track_id=None,
            mbid=mbid,
            isrc=isrc,
            tidal_track_id=tidal_track_id,
            disc_no=parsed.disc_no if parsed is not None else None,
            track_no=parsed.track_no if parsed is not None else None,
        )
    return list(items.values())


def _match_conflict(
    item: _ExistingTrackFile, plan: DownloadTrackPlan
) -> str | None:
    existing_mbid = _normalize_mbid(item.mbid)
    plan_mbid = _normalize_mbid(plan.mbid)
    if (
        existing_mbid is not None
        and plan_mbid is not None
        and existing_mbid != plan_mbid
    ):
        return "recording MBID differs"
    existing_tidal = _normalize_tidal_id(item.tidal_track_id)
    plan_tidal = _normalize_tidal_id(plan.tidal_track_id)
    if (
        existing_tidal is not None
        and plan_tidal is not None
        and existing_tidal != plan_tidal
    ):
        return "TIDAL track id differs"
    return None


def _match_upgrade_items(
    existing_items: list[_ExistingTrackFile], plans: list[DownloadTrackPlan]
) -> tuple[dict[int, int], list[int], list[int], list[str]]:
    mapping: dict[int, int] = {}
    used_plans: set[int] = set()
    conflicts: list[str] = []
    seen_conflicts: set[tuple[int, int]] = set()

    def assign(
        existing_value: Callable[[_ExistingTrackFile], str | None],
        plan_value: Callable[[DownloadTrackPlan], str | None],
        *,
        label: str,
        check_conflict: bool,
    ) -> None:
        for existing_index, item in enumerate(existing_items):
            if existing_index in mapping:
                continue
            value = existing_value(item)
            if value is None:
                continue
            for plan_index, plan in enumerate(plans):
                if plan_index in used_plans:
                    continue
                if plan_value(plan) != value:
                    continue
                if check_conflict:
                    conflict = _match_conflict(item, plan)
                    if conflict is not None:
                        pair = (existing_index, plan_index)
                        if pair not in seen_conflicts:
                            seen_conflicts.add(pair)
                            conflicts.append(
                                f"Upgrade kept existing album: {label} match for "
                                f"{item.relative_path.as_posix()} conflicts with "
                                f"downloaded track "
                                f"{plan.relative_path.as_posix()}: {conflict}"
                            )
                        continue
                mapping[existing_index] = plan_index
                used_plans.add(plan_index)
                break

    assign(
        lambda item: item.mbid,
        lambda plan: _normalize_mbid(plan.mbid),
        label="recording MBID",
        check_conflict=False,
    )
    assign(
        lambda item: item.isrc,
        lambda plan: _normalize_isrc_value(plan.isrc),
        label="ISRC",
        check_conflict=True,
    )
    assign(
        lambda item: item.tidal_track_id,
        lambda plan: _normalize_tidal_id(plan.tidal_track_id),
        label="TIDAL track id",
        check_conflict=False,
    )
    if len(existing_items) == len(plans):
        for existing_index, item in enumerate(existing_items):
            if existing_index in mapping:
                continue
            if item.disc_no is None or item.track_no is None:
                continue
            for plan_index, plan in enumerate(plans):
                if plan_index in used_plans:
                    continue
                if plan.disc != item.disc_no or plan.track_no != item.track_no:
                    continue
                conflict = _match_conflict(item, plan)
                if conflict is not None:
                    pair = (existing_index, plan_index)
                    if pair not in seen_conflicts:
                        seen_conflicts.add(pair)
                        conflicts.append(
                            f"Upgrade kept existing album: slot match for "
                            f"{item.relative_path.as_posix()} conflicts with "
                            f"downloaded track "
                            f"{plan.relative_path.as_posix()}: {conflict}"
                        )
                    continue
                mapping[existing_index] = plan_index
                used_plans.add(plan_index)
                break
    unmatched_existing = [
        index for index in range(len(existing_items)) if index not in mapping
    ]
    unmatched_plans = [index for index in range(len(plans)) if index not in used_plans]
    return mapping, unmatched_existing, unmatched_plans, conflicts


def _prepare_upgrade_decisions(
    db: Session,
    root: Path,
    destination_album: Path,
    staged_album: Path,
    album_relative: Path,
    plans: list[DownloadTrackPlan],
    album_row: Album | None,
    job_id: int | None,
) -> tuple[list[_UpgradeDecision] | None, list[str], bool]:
    existing_items = _build_existing_upgrade_items(
        db, root, destination_album, album_relative, album_row
    )
    op_ids = [
        _upgrade_op_id(job_id, root, existing_item)
        for existing_item in existing_items
    ]
    seen_op_ids: set[str] = set()
    duplicate_op_id: str | None = None
    for op_id in op_ids:
        if op_id in seen_op_ids:
            duplicate_op_id = op_id
            break
        seen_op_ids.add(op_id)
    if duplicate_op_id is not None:
        return (
            None,
            [
                f"upgrade manifest mismatch for duplicate op id {duplicate_op_id}; "
                "manual reconciliation needed"
            ],
            True,
        )
    mapping, unmatched_existing, unmatched_plans, conflicts = _match_upgrade_items(
        existing_items, plans
    )
    adopted_op_ids: set[str] = set()
    if job_id is not None:
        adopted_op_ids, conflict_op_id, conflict_path = _reconcile_upgrade_manifests(
            root, job_id
        )
        if conflict_op_id is not None:
            identifier: int | str = conflict_op_id
            for existing_index, op_id in enumerate(op_ids):
                if op_id != conflict_op_id:
                    continue
                item = existing_items[existing_index]
                if existing_index in mapping:
                    identifier = _upgrade_track_id(
                        item, plans[mapping[existing_index]]
                    )
                elif item.track_id is not None:
                    identifier = item.track_id
                break
            else:
                prefix = f"upgrade:{job_id}:track:"
                if conflict_op_id.startswith(prefix):
                    identifier = conflict_op_id[len(prefix) :]
                elif conflict_path is not None:
                    try:
                        identifier = conflict_path.relative_to(root).as_posix()
                    except ValueError:
                        identifier = conflict_path.as_posix()
            return (
                None,
                [
                    f"upgrade manifest mismatch for track {identifier}; "
                    "manual reconciliation needed"
                ],
                True,
            )
    warnings: list[str] = list(conflicts)
    if unmatched_existing:
        labels = ", ".join(
            existing_items[index].relative_path.as_posix()
            for index in unmatched_existing
        )
        warnings.append(
            "Upgrade kept existing album: existing track(s) not in downloaded edition: "
            f"{labels}"
        )
    if unmatched_plans:
        labels = ", ".join(
            plans[index].relative_path.as_posix() for index in unmatched_plans
        )
        warnings.append(
            "Upgrade kept existing album: downloaded track(s) not matched to existing: "
            f"{labels}"
        )
    if conflicts or unmatched_existing or unmatched_plans:
        return None, warnings, False
    reconciled_qualities: dict[int, dict[str, Any]] = {}
    old_qualities: list[dict[str, Any] | None] = []
    old_hashes: list[str | None] = []
    for existing_index, item in enumerate(existing_items):
        op_id = op_ids[existing_index]
        if op_id in adopted_op_ids:
            reconciled_quality = _probe_quality(item.path)
            if reconciled_quality is not None:
                reconciled_qualities[existing_index] = reconciled_quality
                old_qualities.append(reconciled_quality)
                old_hashes.append(_file_sha256(item.path))
                continue
        old_quality = _probe_quality(item.path)
        if old_quality is None:
            warnings.append(
                "Upgrade kept existing album: existing file could not be read for "
                f"{item.relative_path.as_posix()}"
            )
        old_qualities.append(old_quality)
        old_hashes.append(_file_sha256(item.path))
    if warnings:
        return None, warnings, False
    decisions: list[_UpgradeDecision] = []
    for existing_index, item in enumerate(existing_items):
        plan = plans[mapping[existing_index]]
        old_quality = old_qualities[existing_index]
        assert old_quality is not None
        staged_target = staged_album / plan.relative_path.relative_to(album_relative)
        op_id = op_ids[existing_index]
        reconciled_quality = reconciled_qualities.get(existing_index)
        if reconciled_quality is not None:
            decisions.append(
                _UpgradeDecision(
                    existing=item,
                    plan=plan,
                    staged_path=staged_target,
                    old_quality=reconciled_quality,
                    new_quality=reconciled_quality,
                    better=True,
                    op_id=op_id,
                    old_sha256=old_hashes[existing_index],
                    already_installed=True,
                    installed_quality=reconciled_quality,
                )
            )
            continue
        new_quality = _probe_quality(staged_target)
        if new_quality is None:
            better = False
            warnings.append(
                f"Upgrade kept existing file for {plan.relative_path.as_posix()}: "
                "downloaded quality could not be read"
            )
        else:
            better = needs_upgrade(old_quality, new_quality)
            if not better:
                warnings.append(
                    f"Upgrade kept existing file for {plan.relative_path.as_posix()}: "
                    f"downloaded {_quality_label(new_quality)} is not better than "
                    f"existing {_quality_label(old_quality)}"
                )
        decisions.append(
            _UpgradeDecision(
                existing=item,
                plan=plan,
                staged_path=staged_target,
                old_quality=old_quality,
                new_quality=new_quality,
                better=better,
                op_id=op_id,
                old_sha256=old_hashes[existing_index],
            )
        )
    return decisions, warnings, False


def _preflight_partial_upgrade(
    root: Path, decisions: list[_UpgradeDecision]
) -> list[str]:
    warnings: list[str] = []
    upgraded_paths = {
        decision.existing.path.absolute()
        for decision in decisions
        if decision.better
    }
    for decision in decisions:
        planned = root / decision.plan.relative_path
        existing_path = decision.existing.path
        if planned.absolute() == existing_path.absolute():
            continue
        try:
            if (
                planned.exists()
                and existing_path.exists()
                and os.path.samefile(planned, existing_path)
            ):
                continue
        except OSError:
            pass
        if planned.exists() or planned.is_symlink():
            if decision.better and planned.absolute() in upgraded_paths:
                continue
            warnings.append(
                "Upgrade kept existing album: planned destination "
                f"{decision.plan.relative_path.as_posix()} is occupied by a "
                "different track"
            )
    return warnings


def _install_upgrade_file(
    root: Path,
    staged_path: Path,
    destination: Path,
    op_id: str,
    old_sha256: str | None,
) -> dict[str, Any]:
    if old_sha256 is None or _file_sha256(destination) != old_sha256:
        raise _UpgradeConflictError(op_id)
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(op_id.encode("utf-8")).hexdigest()[:24]
    temp_path = destination.with_name(
        f".{destination.name}.upgrade-{digest}.tmp"
    )
    try:
        try:
            temp_mode = stat.S_IMODE(os.stat(destination).st_mode)
        except FileNotFoundError:
            temp_mode = 0o644
        shutil.copyfile(staged_path, temp_path)
        fd = os.open(temp_path, os.O_RDONLY)
        try:
            _set_installed_mode(fd, temp_mode, temp_path)
        finally:
            os.close(fd)
        _fsync_file(temp_path)
        _fsync_directory(temp_path.parent)
        new_sha256 = _file_sha256(temp_path)
        if new_sha256 is None:
            raise LibraryJobError(
                f"Staged upgrade file could not be read: {staged_path}"
            )
        _write_recycle_intent(
            root,
            op_id,
            destination,
            old_sha256=old_sha256,
            new_sha256=new_sha256,
            state="preserving",
        )
        recycle.preserve_copy(destination, op_id, library_root=root)
        if _file_sha256(destination) != old_sha256:
            raise _UpgradeConflictError(op_id)
        os.replace(temp_path, destination)
        _fsync_directory(destination.parent)
        _update_recycle_intent(root, op_id, state="installed")
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
    quality = _probe_quality(destination)
    if quality is None:
        raise LibraryJobError(
            f"Installed upgrade file could not be read: {destination}"
        )
    return quality


def _install_partial_upgrade(
    root: Path, decisions: list[_UpgradeDecision], job_id: int | None
) -> list[_InstalledTrack]:
    del job_id
    installed: list[_InstalledTrack] = []
    for decision in decisions:
        if not decision.better:
            continue
        op_id = decision.op_id
        destination = decision.existing.path
        if decision.already_installed:
            quality = decision.installed_quality or _probe_quality(destination)
            if quality is None:
                raise LibraryJobError(
                    "Installed upgrade file could not be read: "
                    f"{destination}"
                )
            installed.append(
                _InstalledTrack(
                    plan=decision.plan,
                    relative_path=decision.existing.relative_path,
                    quality=quality,
                    track_id=decision.existing.track_id,
                    op_id=op_id,
                )
            )
            continue
        identifier = _upgrade_track_id(decision.existing, decision.plan)
        try:
            quality = _install_upgrade_file(
                root, decision.staged_path, destination, op_id, decision.old_sha256
            )
        except (_UpgradeConflictError, recycle.RecycleConflict) as exc:
            raise _UpgradeConflictError(
                identifier, installed=installed, decision=decision
            ) from exc
        installed.append(
            _InstalledTrack(
                plan=decision.plan,
                relative_path=decision.existing.relative_path,
                quality=quality,
                track_id=decision.existing.track_id,
                op_id=op_id,
            )
        )
    return installed


def _revalidate_job_claim(
    db: Session, job: Job, expected_token: str | None
) -> None:
    row = db.execute(
        select(Job)
        .where(Job.id == job.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if row is None:
        raise JobStopped("missing")
    status = str(row.status or "").strip().lower()
    if status != "running" or row.claim_token != expected_token:
        raise JobStopped(status)
    row.heartbeat_at = utcnow()


def _recycle_rejected_staging(
    root: Path, staged_album: Path, *, skip: Path | None = None
) -> None:
    if not staged_album.is_dir():
        return
    candidate = root / f".upgrade-rejected-{uuid.uuid4().hex}"
    skip_abs = Path(os.path.abspath(skip)) if skip is not None else None

    def ignore(directory: str, names: list[str]) -> set[str]:
        if skip_abs is None:
            return set()
        base = Path(directory)
        return {
            name
            for name in names
            if Path(os.path.abspath(base / name)) == skip_abs
        }

    try:
        copy_tree_data(staged_album, candidate, ignore=ignore)
        if skip_abs is not None and not any(
            path.is_file() for path in candidate.rglob("*")
        ):
            shutil.rmtree(candidate, ignore_errors=True)
            return
        recycle.move(root, candidate)
    except BaseException:
        shutil.rmtree(candidate, ignore_errors=True)
        raise


def _cleanup_staging_best_effort(
    db: Session,
    job: Job,
    root: Path,
    staged_album: Path,
    job_staging: Path,
    *,
    recycle_staging: bool,
    skip: Path | None = None,
) -> None:
    job_id = job.id
    try:
        if recycle_staging:
            _recycle_rejected_staging(root, staged_album, skip=skip)
        deletion_errors: list[BaseException] = []

        def _collect_deletion_error(
            _function: Callable[..., Any], _path: str, exc: BaseException
        ) -> None:
            if isinstance(exc, FileNotFoundError):
                return
            deletion_errors.append(exc)

        shutil.rmtree(job_staging, onexc=_collect_deletion_error)
        if deletion_errors:
            raise deletion_errors[0]
    except Exception as exc:
        logger.warning(
            "staging cleanup failed for job %s: %s: %s",
            job_id,
            type(exc).__name__,
            exc,
            exc_info=exc,
        )
        try:
            _record_warning(
                job,
                f"staging cleanup failed: {type(exc).__name__}; "
                "leftover staging files can be removed manually",
            )
            db.commit()
        except Exception as save_exc:
            try:
                db.rollback()
            except Exception:
                logger.exception(
                    "could not roll back staging cleanup warning for job %s",
                    job_id,
                )
            logger.warning(
                "could not record staging cleanup warning for job %s: %s: %s",
                job_id,
                type(save_exc).__name__,
                save_exc,
                exc_info=save_exc,
            )


def _plex_album_path(destination_album: Path, album_relative: Path, settings: Settings) -> Path:
    configured = settings.plex_library_path.strip().replace("\\", "/")
    if not configured:
        return destination_album
    base = configured.rstrip("/")
    relative = album_relative.as_posix().lstrip("/")
    if base == "/":
        return Path(f"/{relative}")
    return Path(f"{base}/{relative}" if relative else base)


def _store_downloaded_album(
    db: Session,
    plans: list[DownloadTrackPlan],
    album_meta: dict[str, Any],
    *,
    installed_tracks: list[_InstalledTrack] | None = None,
    update_album: bool = True,
    resync: bool = False,
    resync_album_id: int | None = None,
    job: Job | None = None,
) -> Album:
    artist_name = str(album_meta["artist"])
    artist_tidal_id = album_meta.get("artist_id")
    album_id = str(album_meta["album_id"])
    album_title = str(album_meta["title"])
    artist: Artist | None = None
    album: Album | None = None
    if resync:
        if resync_album_id is not None:
            album = db.execute(
                select(Album)
                .where(Album.id == resync_album_id)
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
        if album is None:
            album = db.execute(
                select(Album)
                .where(Album.tidal_id == album_id)
                .order_by(Album.id)
                .limit(1)
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
        if album is None:
            raise LibraryJobError(
                f"Reserved album row for TIDAL release {album_id} is missing"
            )
        canonical_artist: Artist | None = None
        if isinstance(artist_tidal_id, str) and artist_tidal_id.strip():
            canonical_artist = db.execute(
                select(Artist)
                .where(Artist.tidal_id == artist_tidal_id.strip())
                .order_by(Artist.id)
                .limit(1)
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
        if canonical_artist is None:
            canonical_artist = _find_artist(db, artist_name)
        if (
            canonical_artist is None
            or int(canonical_artist.id) != int(album.artist_id)
        ) and job is not None:
            _record_warning(
                job,
                f"TIDAL lists {album_title} under a different artist; "
                "keeping the reserved artist",
            )
        artist = db.get(Artist, int(album.artist_id))
    else:
        if isinstance(artist_tidal_id, str) and artist_tidal_id:
            artist = db.execute(
                select(Artist)
                .where(Artist.tidal_id == artist_tidal_id)
                .order_by(Artist.id)
                .limit(1)
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
        if artist is None:
            artist = _find_artist(db, artist_name)
        if artist is None:
            artist = Artist(
                name=artist_name,
                tidal_id=artist_tidal_id if isinstance(artist_tidal_id, str) else None,
                mbid=None,
                monitored=False,
                policy="all",
                extra={},
            )
            db.add(artist)
            db.flush()
        elif (
            update_album
            and isinstance(artist_tidal_id, str)
            and artist_tidal_id
            and not artist.tidal_id
        ):
            # Re-read the identity under a row lock so a manual link committed
            # after lookup is not overwritten by the download candidate.
            db.refresh(
                artist, attribute_names=["tidal_id"], with_for_update=True
            )
            if not artist.tidal_id:
                artist.tidal_id = artist_tidal_id

        album = db.execute(
            select(Album)
            .where(Album.tidal_id == album_id)
            .order_by(Album.id)
            .limit(1)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if album is None:
            album = _find_album(db, artist.id, album_title)
        if album is None:
            album = Album(
                artist_id=artist.id,
                title=album_title,
                tidal_id=album_id,
                kind=str(album_meta["kind"] or "album"),
                status="owned",
                extra={},
            )
            db.add(album)
            db.flush()
    quality = album_meta.get("quality")
    if update_album:
        if not resync:
            assert artist is not None
            album.artist_id = artist.id
        album.title = album_title
        album.tidal_id = album_id
        release_date = album_meta.get("release_date")
        if isinstance(release_date, date):
            album.release_date = release_date
        album_mbid = album_meta.get("mbid")
        if isinstance(album_mbid, str) and album_mbid:
            album.mbid = album_mbid
        album.kind = str(album_meta["kind"] or "album")
        album.status = "owned"
        cover = album_meta.get("cover")
        if isinstance(cover, str):
            album.cover = cover
        album_extra: dict[str, Any] = dict(album.extra or {})
        album_extra.update(
            {
                "year": album_meta.get("year"),
                "date": album_meta.get("date"),
                "barcode": album_meta.get("barcode"),
                "label": album_meta.get("label"),
                "compilation": bool(album_meta.get("compilation")),
                "explicit": bool(album_meta.get("explicit")),
                "kind": album_meta.get("kind"),
                "immersive": album_meta.get("immersive"),
                "deluxe": album_meta.get("deluxe"),
                "track_count": album_meta.get("track_count"),
                "needs_review": any(plan.needs_review for plan in plans),
            }
        )
        if isinstance(quality, str) and quality.strip():
            album_extra["quality"] = quality.strip()
        elif not album_extra.get("quality"):
            album_extra["quality"] = "unknown"
        if plans:
            first_plan = plans[0]
            relative_parts = first_plan.relative_path.parts
            parents = first_plan.destination.parents
            root_index = len(relative_parts) - 1
            if 0 <= root_index < len(parents):
                library_root = parents[root_index].resolve()
                album_dir_key = normalize_album_dir(
                    first_plan.relative_path.parent.as_posix()
                )
                album_dir = (
                    (library_root / album_dir_key).resolve()
                    if album_dir_key
                    else library_root
                )
                detected: dict[str, Any] | None = None
                if album_dir.is_relative_to(library_root):
                    detected = detect_local_art(
                        album_dir,
                        [library_root / plan.relative_path for plan in plans],
                        library_root=library_root,
                    )
                if detected is None:
                    album_extra.pop("local_art", None)
                else:
                    album_extra["local_art"] = detected
        album.extra = album_extra

    target_tracks = (
        [
            _InstalledTrack(
                plan=plan,
                relative_path=plan.relative_path,
                quality=None,
            )
            for plan in plans
        ]
        if installed_tracks is None
        else installed_tracks
    )
    for installed in target_tracks:
        plan = installed.plan
        path_text = installed.relative_path.as_posix()
        if installed.track_id is not None:
            track = db.execute(
                select(Track)
                .where(Track.id == installed.track_id)
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
        else:
            track = db.execute(
                select(Track)
                .where(Track.path == path_text)
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
        extra: dict[str, Any] = dict(track.extra or {}) if track is not None else {}
        if installed.quality is not None:
            stored_quality: Any = installed.quality
        elif isinstance(quality, str):
            stored_quality = quality
        else:
            stored_quality = None
        extra.update(
            {
                "tidal_id": plan.tidal_track_id,
                "tidal_album_id": album_id,
                "track_number": plan.track_no,
                "disc_number": plan.disc,
                "discs": plan.discs,
                "quality": stored_quality,
                "metadata": plan.metadata,
                "match_source": plan.match_source,
                "needs_review": plan.needs_review,
            }
        )
        if track is None:
            db.add(
                Track(
                    album_id=album.id,
                    title=plan.title,
                    path=path_text,
                    isrc=plan.isrc,
                    mbid=plan.mbid,
                    confidence=plan.confidence,
                    extra=extra,
                )
            )
        else:
            track.album_id = album.id
            track.title = plan.title
            track.path = path_text
            track.isrc = plan.isrc
            track.mbid = plan.mbid
            track.confidence = plan.confidence
            track.extra = extra
    db.flush()
    return album


def _download_artist_ids(
    db: Session, album_meta: dict[str, Any]
) -> list[int]:
    """Resolve the artist ids a download must lock, in ascending order."""
    artist_ids: set[int] = set()
    album_tidal_id = str(album_meta.get("album_id") or "").strip()
    if album_tidal_id:
        album = db.execute(
            select(Album.artist_id)
            .where(Album.tidal_id == album_tidal_id)
            .order_by(Album.id)
            .limit(1)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if album is not None:
            artist_ids.add(int(album))
    artist_tidal_id = album_meta.get("artist_id")
    if isinstance(artist_tidal_id, str) and artist_tidal_id.strip():
        artist_id = db.execute(
            select(Artist.id)
            .where(Artist.tidal_id == artist_tidal_id.strip())
            .order_by(Artist.id)
            .limit(1)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if artist_id is not None:
            artist_ids.add(int(artist_id))
    return sorted(artist_ids)


def _active_resync_cleanup(db: Session, artist_id: int) -> bool:
    statement = (
        select(Job.id)
        .where(
            Job.kind == "artist_resync",
            Job.status.in_(_ACTIVE_JOB_STATUSES),
            func.jsonb_extract_path_text(Job.payload, "artist_id")
            == str(artist_id),
            func.jsonb_extract_path_text(Job.extra, "stage") == "cleanup",
        )
        .limit(1)
    )
    return db.scalar(statement) is not None


def _handle_download(db: Session, job: Job, settings: Settings) -> None:
    if not settings.downloads_enabled:
        return
    if _refresh_paused(db, job):
        return
    payload = job.payload if isinstance(job.payload, dict) else {}
    raw_tidal_id = payload.get("tidal_id")
    if not isinstance(raw_tidal_id, str) or not raw_tidal_id.strip():
        raise LibraryJobError("download job requires payload.tidal_id")
    tidal_id = raw_tidal_id.strip()

    library_root = Path(settings.library_path)
    library_root.mkdir(parents=True, exist_ok=True)
    root = library_root.resolve()
    staging_root = Path(settings.staging_path)
    staging_root.mkdir(parents=True, exist_ok=True)
    staging_resolved = staging_root.resolve()

    extra = dict(job.extra) if isinstance(job.extra, dict) else {}
    upgrade = bool(extra.get("upgrade"))
    raw_resync_job_id = extra.get("resync_job_id")
    resync_download = raw_resync_job_id is not None and not isinstance(
        raw_resync_job_id, bool
    )
    resync_album_id: int | None = None
    raw_resync_album_id = extra.get("resync_album_id")
    if raw_resync_album_id is not None and not isinstance(
        raw_resync_album_id, bool
    ):
        try:
            parsed_resync_album = int(str(raw_resync_album_id))
        except (TypeError, ValueError):
            parsed_resync_album = 0
        if parsed_resync_album > 0:
            resync_album_id = parsed_resync_album
    release_id: int | None = None
    for candidate in (extra.get("release_id"), payload.get("release_id")):
        if candidate is None or isinstance(candidate, bool):
            continue
        try:
            release_id = int(str(candidate))
        except (TypeError, ValueError):
            continue
        break
    phase = str(extra.get("phase") or "staging").strip().lower()
    if phase == "confirmed":
        job.progress = 100
        db.commit()
        return
    manifest_conflict = bool(extra.get("upgrade_manifest_conflict"))
    original_claim_token = job.claim_token

    provider: MusicBrainzProvider | None = None
    album_row: Album | None = None
    destination_album: Path | None = None
    album_relative: Path | None = None
    album_title = ""
    album_artist = ""
    try:
        if phase == "published":
            published = extra.get("published")
            if isinstance(published, dict):
                rel_raw = published.get("album_relative")
                title_raw = published.get("title")
                artist_raw = published.get("artist")
                album_id_raw = published.get("album_id") or tidal_id
                published_release = published.get("release_id")
                if (
                    release_id is None
                    and published_release is not None
                    and not isinstance(published_release, bool)
                ):
                    try:
                        release_id = int(str(published_release))
                    except (TypeError, ValueError):
                        release_id = None
                if (
                    isinstance(rel_raw, str)
                    and isinstance(title_raw, str)
                    and isinstance(artist_raw, str)
                ):
                    try:
                        rel = _validate_relative_path(Path(rel_raw))
                        dest = _contained(root, root / rel, "Album destination")
                        row = db.scalar(
                            select(Album)
                            .where(Album.tidal_id == str(album_id_raw))
                            .order_by(Album.id)
                            .limit(1)
                        )
                        if row is not None:
                            album_relative = rel
                            destination_album = dest
                            album_row = row
                            album_title = title_raw
                            album_artist = artist_raw
                            _mark_release_downloaded(
                                db,
                                row,
                                release_id=release_id,
                                tidal_album_id=str(album_id_raw),
                            )
                            enqueue(
                                db,
                                "listen_match",
                                None,
                                {
                                    "trigger": "download",
                                    "job_id": int(job.id),
                                },
                                priority=PRIORITY["backfill"],
                            )
                    except LibraryJobError:
                        album_row = None
            if album_row is None:
                phase = "staging"

        if phase != "published":
            _set_job_extra(job, phase="staging")
            db.commit()
            source = source_for(db, settings)
            provider = musicbrainz_provider_for(db, settings)
            release_id = _resolve_origin_release_id(
                db,
                (extra.get("release_id"), payload.get("release_id")),
                tidal_id,
            )
            try:
                album_raw = source.album(tidal_id)
            except TidalProviderError as exc:
                if resync_download:
                    raise LibraryJobError(
                        "TIDAL no longer offers this exact release"
                    ) from exc
                raise
            if not isinstance(album_raw, dict):
                if resync_download:
                    raise LibraryJobError(
                        "TIDAL no longer offers this exact release"
                    )
                raise LibraryJobError(f"TIDAL returned an invalid album for {tidal_id}")
            album = _select_album_edition(
                source,
                album_raw,
                requested_id=tidal_id if resync_download else None,
            )
            if "complete" in album and not album.get("complete"):
                raise LibraryJobError(
                    f"TIDAL album {album.get('id')!r} ({album.get('title')!r}) is incomplete"
                )
            raw_cover = album.get("cover")
            if isinstance(raw_cover, str) and raw_cover.strip():
                cover_text = raw_cover.strip()
                candidate_ids = list(
                    dict.fromkeys(
                        candidate
                        for candidate in (
                            tidal_id,
                            str(album.get("id") or "").strip(),
                        )
                        if candidate
                    )
                )
                cover_album: Album | None = None
                for candidate_id in candidate_ids:
                    cover_album = db.scalar(
                        select(Album)
                        .where(Album.tidal_id == candidate_id)
                        .order_by(Album.id)
                        .limit(1)
                    )
                    if cover_album is not None:
                        break
                if cover_album is not None and not cover_album.cover:
                    if shutdown_requested():
                        raise ShutdownRequested()
                    _revalidate_job_claim(db, job, original_claim_token)
                    if shutdown_requested():
                        db.rollback()
                        raise ShutdownRequested()
                    fill_album_cover_if_empty(
                        db, int(cover_album.id), cover_text
                    )
                    db.commit()

            plans, _album_destination, resolved_destination, cover_url, album_meta = (
                _build_download_plans(album, provider, root)
            )
            destination_album = resolved_destination
            album_relative = plans[0].relative_path.parent
            album_title = str(album_meta["title"])
            album_artist = str(album_meta["artist"])
            for plan in plans:
                _contained(resolved_destination, plan.destination, "Track destination")

            job_token = (
                str(job.id) if job.id is not None else _safe_id(str(album_meta["album_id"]))
            )
            job_staging = staging_resolved / f".job-{job_token}"
            _contained(staging_resolved, job_staging, "Staging directory")
            staged_album = job_staging / "album"
            sources_dir = job_staging / "sources"
            destination_exists = destination_album.exists()
            requester = db.get(User, int(job.user_id)) if job.user_id is not None else None

            try:
                staged_album.mkdir(parents=True, exist_ok=True)
                sources_dir.mkdir(parents=True, exist_ok=True)
                cover_bytes: bytes | None = None
                if cover_url:
                    try:
                        cover_bytes = _fetch_cover(db, cover_url, settings)
                    except ProviderBlocked:
                        raise
                    except Exception as exc:
                        _record_warning(job, f"Cover artwork unavailable: {exc}")
                        cover_bytes = None
                total_tracks = len(plans)
                processed = 0
                for plan in plans:
                    checkpoint(db, job)
                    app_settings = _ensure_download_allowed(db, settings)
                    dest_target = root / plan.relative_path
                    staged_target = staged_album / plan.relative_path.relative_to(album_relative)
                    staged_target.parent.mkdir(parents=True, exist_ok=True)
                    staged_present = (
                        staged_target.is_file() and staged_target.stat().st_size > 0
                    )
                    if not staged_present:
                        if (
                            not upgrade
                            and dest_target.is_file()
                            and _existing_track_matches(dest_target, plan)
                        ):
                            shutil.copyfile(dest_target, staged_target)
                        else:
                            source_path = sources_dir / f"{_safe_id(plan.tidal_track_id)}.audio"
                            remaining = quota.remaining_bytes(db, requester)
                            meter = _TransferMeter(
                                db,
                                job,
                                plan.tidal_track_id,
                                remaining=remaining,
                            )
                            downloaded = False
                            quota_deferred = False
                            try:
                                source.download(
                                    plan.tidal_track_id,
                                    target=source_path,
                                    on_bytes=meter.on_bytes,
                                )
                                if not source_path.is_file():
                                    raise LibraryJobError(
                                        "TIDAL download did not create a file for track "
                                        f"{plan.tidal_track_id}"
                                    )
                                process_track(
                                    source_path,
                                    staged_target,
                                    plan.metadata,
                                    cover=cover_bytes,
                                )
                                downloaded = True
                                _cleanup_download_source(source_path)
                            except QuotaExceeded:
                                quota_deferred = True
                            finally:
                                meter.flush()
                                _record_transfer_usage(
                                    db,
                                    job,
                                    meter.transferred,
                                    downloaded=downloaded,
                                )
                            if quota_deferred:
                                _defer_for_quota(db, job, app_settings)
                                return
                    processed += 1
                    job.progress = int(processed * 100 / total_tracks)
                    db.commit()
                    _interruptible_pause(float(uniform(*app_settings.track_pause_s)))

                if destination_exists:
                    for cover_name in ("cover.jpg", "cover.png"):
                        existing_cover = destination_album / cover_name
                        staged_cover = staged_album / cover_name
                        if existing_cover.is_file() and not staged_cover.is_file():
                            shutil.copyfile(existing_cover, staged_cover)
                if cover_bytes is not None and not any(
                    (staged_album / name).is_file() for name in ("cover.jpg", "cover.png")
                ):
                    cover_name = (
                        "cover.png"
                        if cover_bytes.startswith(b"\x89PNG\r\n\x1a\n")
                        else "cover.jpg"
                    )
                    (staged_album / cover_name).write_bytes(cover_bytes)

                for plan in plans:
                    staged_target = staged_album / plan.relative_path.relative_to(album_relative)
                    if not (
                        staged_target.is_file() and staged_target.stat().st_size > 0
                    ):
                        raise LibraryJobError(
                            f"Staged album is incomplete: missing {plan.relative_path}"
                        )

                checkpoint(db, job)
                upgrade_rejected = False
                recycle_rejected_staging = False
                recycle_staging_skip: Path | None = None
                destination_artist_ids = _download_artist_ids(db, album_meta)
                for artist_id in destination_artist_ids:
                    lock_artist(db, artist_id)
                for lock_key in sorted(
                    {
                        album_relative.as_posix(),
                        destination_album.as_posix(),
                    }
                ):
                    album_lock(db, lock_key)
                _revalidate_job_claim(db, job, original_claim_token)
                if any(
                    _active_resync_cleanup(db, artist_id)
                    for artist_id in destination_artist_ids
                ):
                    _defer_for_resync_cleanup(db, job)
                    return
                installed_tracks: list[_InstalledTrack] | None = None
                recycle_root = Path(settings.library_path) / ".recycle"
                replace_op_id = f"job{job.id}"
                try:
                    recover_replace(destination_album, replace_op_id, recycle_root)
                except ReplaceRecoveryConflict as exc:
                    _record_warning(job, str(exc))
                    db.commit()
                    raise LibraryJobError(str(exc)) from exc
                destination_exists = destination_exists or destination_album.exists()
                if (
                    resync_download
                    and destination_exists
                    and (
                        not destination_album.is_dir()
                        or any(destination_album.iterdir())
                    )
                ):
                    raise LibraryJobError(
                        "Destination folder already has files; not replacing"
                    )
                if destination_exists and upgrade:
                    existing_album_row = _find_existing_album_row(
                        db, album_meta, album_relative
                    )
                    (
                        decisions,
                        decision_warnings,
                        conflict,
                    ) = _prepare_upgrade_decisions(
                        db,
                        root,
                        destination_album,
                        staged_album,
                        album_relative,
                        plans,
                        existing_album_row,
                        job.id,
                    )
                    if conflict:
                        manifest_conflict = True
                    if decisions is None or not any(
                        decision.better for decision in decisions
                    ):
                        upgrade_rejected = True
                        for warning in decision_warnings:
                            _record_warning(job, warning)
                        if not manifest_conflict:
                            recycle_rejected_staging = True
                    else:
                        for warning in decision_warnings:
                            _record_warning(job, warning)
                        preflight_warnings = _preflight_partial_upgrade(
                            root, decisions
                        )
                        if preflight_warnings:
                            upgrade_rejected = True
                            for warning in preflight_warnings:
                                _record_warning(job, warning)
                            recycle_rejected_staging = True
                        else:
                            try:
                                installed_tracks = _install_partial_upgrade(
                                    root, decisions, job.id
                                )
                            except _UpgradeConflictError as exc:
                                manifest_conflict = True
                                upgrade_rejected = True
                                installed_tracks = exc.installed
                                _record_warning(
                                    job,
                                    f"upgrade manifest mismatch for track "
                                    f"{exc.identifier}; "
                                    "manual reconciliation needed",
                                )
                                if exc.decision is not None:
                                    recycle_rejected_staging = True
                                    recycle_staging_skip = exc.decision.staged_path
                elif destination_exists:
                    replace_album(
                        staged_album,
                        destination_album,
                        recycle_root,
                        op_id=replace_op_id,
                    )
                else:
                    publish_album(staged_album, destination_album)
                if not upgrade_rejected:
                    if installed_tracks is None:
                        verification_paths = [
                            root / plan.relative_path for plan in plans
                        ]
                    else:
                        verification_paths = [
                            root / entry.relative_path
                            for entry in installed_tracks
                        ]
                    for path in verification_paths:
                        if not path.is_file():
                            raise LibraryJobError(
                                f"Album placement is missing track file: {path}"
                            )
                if upgrade_rejected:
                    album_row = _store_downloaded_album(
                        db,
                        plans,
                        album_meta,
                        installed_tracks=installed_tracks or [],
                        update_album=False,
                        resync=resync_download,
                        resync_album_id=resync_album_id,
                        job=job,
                    )
                else:
                    album_row = _store_downloaded_album(
                        db,
                        plans,
                        album_meta,
                        installed_tracks=installed_tracks,
                        resync=resync_download,
                        resync_album_id=resync_album_id,
                        job=job,
                    )
                    _mark_release_downloaded(
                        db,
                        album_row,
                        release_id=release_id,
                        tidal_album_id=str(album_meta["album_id"]),
                    )
                _set_job_extra(
                    job,
                    phase="published",
                    published={
                        "album_id": str(album_meta["album_id"]),
                        "title": str(album_meta["title"]),
                        "artist": str(album_meta["artist"]),
                        "album_relative": album_relative.as_posix(),
                        "release_id": release_id,
                    },
                    **(
                        {"upgrade_manifest_conflict": True}
                        if manifest_conflict
                        else {}
                    ),
                )
                job.progress = 100
                # Publish rows and the history re-link job commit atomically.
                enqueue(
                    db,
                    "listen_match",
                    None,
                    {"trigger": "download", "job_id": int(job.id)},
                    priority=PRIORITY["backfill"],
                )
                db.commit()
                if installed_tracks:
                    for entry in installed_tracks:
                        if entry.op_id:
                            _remove_install_manifest(root, entry.op_id)
                _cleanup_staging_best_effort(
                    db,
                    job,
                    root,
                    staged_album,
                    job_staging,
                    recycle_staging=recycle_rejected_staging,
                    skip=recycle_staging_skip,
                )
                if not upgrade_rejected:
                    _supersede_singles(db, job, album_row, settings)
                publish_settings = settings_store.load(db)
                album_pause = float(uniform(*publish_settings.album_pause_s))
                _set_download_gate(db, utcnow() + timedelta(seconds=album_pause))
                db.commit()
                try:
                    _interruptible_pause(album_pause)
                except ShutdownRequested:
                    _set_download_gate(db, utcnow())
                    db.commit()
                    raise
            except JobStopped as exc:
                status = str(getattr(exc, "status", "") or "").strip().lower()
                if status in _CANCELLED_STATUSES:
                    shutil.rmtree(job_staging, ignore_errors=True)
                raise

        if phase == "published" and not manifest_conflict and job.id is not None:
            _cleanup_published_upgrade_manifests(root, job.id)
        assert album_row is not None
        assert destination_album is not None
        assert album_relative is not None
        plex_provider: PlexLibraryProvider | None = plex_library_provider_for(settings)
        if plex_provider is not None and not manifest_conflict:
            plex_album = _plex_album_path(destination_album, album_relative, settings)
            plex_provider.scan_album(plex_album)
            confirmed = plex_provider.confirm_album(
                plex_album,
                title=album_title,
                artist=album_artist,
            )
            if not confirmed:
                raise LibraryJobError(
                    f"Plex did not confirm the album at {plex_album}"
                )
            final_extra = dict(album_row.extra or {})
            final_extra["plex_confirmed"] = True
            album_row.extra = final_extra
        _set_job_extra(job, phase="confirmed")
        job.progress = 100
        db.commit()
    finally:
        if provider is not None:
            _close_provider(provider)


__all__ = ["LibraryJobError", "handle"]
