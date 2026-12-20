"""Metadata verification job and drift auto-fix (META-01..03)."""

from __future__ import annotations

import errno
import math
import os
import posixpath
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mutagen.flac import FLAC
from sqlalchemy import exists, func, select, update
from sqlalchemy.orm import Session

from musicbuddy.core import settings_store
from musicbuddy.core.album_lock import album_lock_for, normalize_album_dir
from musicbuddy.core.artwork import detect_local_art
from musicbuddy.core.config import Settings
from musicbuddy.core.fetch import ARTWORK_HOSTS, fetch_bytes
from musicbuddy.core.fsutil import fsync_directory
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.db.music import Album, Artist, Job, ReviewItem, Track
from musicbuddy.jobs import control
from musicbuddy.jobs.library import ParsedTrackFile, _read_track
from musicbuddy.pipeline import audio as pipeline_audio
from musicbuddy.pipeline.audio import _set_fd_mode, patch_flac_tags
from musicbuddy.providers.musicbrainz import MusicBrainzProvider, MusicBrainzProviderError
from musicbuddy.providers.musicbrainz import provider_for as musicbrainz_provider_for
from musicbuddy.providers.tidal import (
    SourceProvider,
    TidalProviderError,
    fetch_tidal_artwork,
    source_for,
)

MAX_ARTWORK_BYTES = 20 * 1024 * 1024
ARTWORK_FETCH_FAILED_DETAIL = "Couldn't fetch the artwork. Try again later."
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_MB_RELEASE_FAILURE_LIMIT = 5
MB_SKIPPED_WARNING = (
    "Remaining MusicBrainz release lookups were skipped for this run after "
    "5 failed lookups"
)


class MetadataJobError(RuntimeError):
    """Raised when a metadata verification job cannot be handled."""


class ArtworkFetchError(MetadataJobError):
    """Raised when manual artwork apply cannot fetch the proposed artwork."""


@dataclass
class _TrackState:
    row: Track
    path: Path | None
    relative: Path | None
    parsed: ParsedTrackFile | None


@dataclass(frozen=True)
class _MbTrack:
    disc: int
    position: int
    track: int
    title: str
    mbid: str | None
    isrcs: frozenset[str] = frozenset()


@dataclass
class _MusicBrainzReleaseState:
    """Track MusicBrainz release lookup failures for one verification run."""

    consecutive_failures: int = 0
    circuit_open: bool = False

    def record_failure(self) -> None:
        self.consecutive_failures += 1
        if self.consecutive_failures >= _MB_RELEASE_FAILURE_LIMIT:
            self.circuit_open = True

    def record_success(self) -> None:
        self.consecutive_failures = 0


@dataclass
class _PreparedAlbum:
    mb_release: dict[str, Any] | None
    mb_ok: bool
    tidal_detail: dict[str, Any] | None
    tidal_ok: bool
    warnings: list[str]
    failed: bool
    artwork_candidates: list[tuple[str, str]]
    artwork_bytes: bytes | None
    artwork_source: str | None
    artwork_url: str | None
    artwork_failed: bool
    mb_skipped: bool = False


def _positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        return int(value) if value > 0 else None
    if isinstance(value, str):
        stripped = value.strip().split("/", 1)[0]
        if stripped.isdigit():
            parsed = int(stripped)
            return parsed if parsed > 0 else None
    return None


def _contains(root: Path, candidate: Path) -> bool:
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    return resolved.is_relative_to(root)


def _track_path(root: Path, raw_path: str) -> Path | None:
    if not raw_path:
        return None
    candidate = root / raw_path
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root):
        return None
    return resolved


def _first_tag(tags: dict[str, list[str]], *keys: str) -> str | None:
    for key in keys:
        values = tags.get(key)
        if not values:
            continue
        for value in values:
            text = value.strip()
            if text:
                return text
    return None


def _tag_track_mbid(parsed: ParsedTrackFile | None) -> str | None:
    if parsed is None:
        return None
    return _first_tag(
        parsed.tags,
        "MUSICBRAINZ_TRACKID",
        "MUSICBRAINZ_TRACK_ID",
        "MUSICBRAINZ_RECORDINGID",
        "MUSICBRAINZ_RECORDING_ID",
    )


def _tag_album_mbid(parsed: ParsedTrackFile | None) -> str | None:
    if parsed is None:
        return None
    return _first_tag(
        parsed.tags,
        "MUSICBRAINZ_ALBUMID",
        "MUSICBRAINZ_ALBUM_ID",
        "MUSICBRAINZ_RELEASEID",
        "MUSICBRAINZ_RELEASE_ID",
    )


def _state_numbers(state: _TrackState, index: int) -> tuple[int, int]:
    extra = state.row.extra if isinstance(state.row.extra, dict) else {}
    disc = _positive_int(extra.get("disc_number"))
    track = _positive_int(extra.get("track_number"))
    if state.parsed is not None:
        if disc is None:
            disc = _positive_int(state.parsed.disc_no)
        if track is None:
            track = _positive_int(state.parsed.track_no)
    if disc is None:
        disc = 1
    if track is None:
        track = index + 1
    return disc, track


def _explicit_state_numbers(state: _TrackState) -> tuple[int, int] | None:
    """Return explicit disc and track-number tags, without invented defaults."""
    extra = state.row.extra if isinstance(state.row.extra, dict) else {}
    disc = _positive_int(extra.get("disc_number"))
    track = _positive_int(extra.get("track_number"))
    if state.parsed is not None:
        if disc is None:
            disc = _positive_int(state.parsed.disc_no)
        if track is None:
            track = _positive_int(state.parsed.track_no)
    if disc is None or track is None:
        return None
    return disc, track


def _state_sort_key(state: _TrackState) -> tuple[int, int, int]:
    extra = state.row.extra if isinstance(state.row.extra, dict) else {}
    disc = _positive_int(extra.get("disc_number"))
    track = _positive_int(extra.get("track_number"))
    if state.parsed is not None:
        if disc is None:
            disc = _positive_int(state.parsed.disc_no)
        if track is None:
            track = _positive_int(state.parsed.track_no)
    return (disc or 1, track or int(state.row.id or 0), int(state.row.id or 0))


def _parsed_numbers(state: _TrackState, index: int) -> tuple[int, int] | None:
    if state.parsed is None:
        return None
    disc = _positive_int(state.parsed.disc_no)
    track = _positive_int(state.parsed.track_no)
    if disc is None and track is None:
        return None
    default_disc, default_track = _state_numbers(state, index)
    return (
        disc if disc is not None else default_disc,
        track if track is not None else default_track,
    )


def _current_explicit_value(
    db_explicit: Any,
    tag_values: list[bool],
    expected: bool,
) -> Any:
    if tag_values:
        differing = [value for value in tag_values if value != expected]
        if differing:
            return differing[0]
        if len(set(tag_values)) == 1:
            return tag_values[0]
    if isinstance(db_explicit, bool):
        return db_explicit
    return None


def _readable_state(state: _TrackState, root: Path) -> bool:
    """A state has a readable local audio file inside the library root."""
    path = state.path
    if path is None or not path.is_file():
        return False
    if not _contains(root, path):
        return False
    return state.parsed is not None


def _read_local_tracks(db: Session, album: Album, root: Path) -> list[_TrackState]:
    rows = list(
        db.scalars(
            select(Track)
            .where(Track.album_id == album.id)
            .execution_options(populate_existing=True)
        ).all()
    )
    states: list[_TrackState] = []
    for row in rows:
        path = _track_path(root, row.path)
        relative = Path(row.path) if row.path else None
        parsed: ParsedTrackFile | None = None
        if path is not None and relative is not None and path.is_file():
            parsed = _read_track(path, relative)
        states.append(_TrackState(row=row, path=path, relative=relative, parsed=parsed))
    states.sort(key=_state_sort_key)
    return states


def _normalize_mbid(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip().casefold()
    return None


def _normalize_isrc(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip().upper()
    return None


def _append_isrcs(values: list[str], raw: Any) -> None:
    if isinstance(raw, str):
        normalized = _normalize_isrc(raw)
        if normalized is not None:
            values.append(normalized)
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            _append_isrcs(values, item)


def _mb_track_isrcs(track: dict[str, Any]) -> frozenset[str]:
    values: list[str] = []
    containers: list[dict[str, Any]] = [track]
    recording = track.get("recording")
    if isinstance(recording, dict):
        containers.append(recording)
    for container in containers:
        for key in ("isrc", "isrcs", "ISRC", "ISRCS"):
            if key in container:
                _append_isrcs(values, container.get(key))
    return frozenset(values)


def _state_mbid_keys(state: _TrackState) -> set[str]:
    keys: set[str] = set()
    for raw in (state.row.mbid, _tag_track_mbid(state.parsed)):
        normalized = _normalize_mbid(raw)
        if normalized is not None:
            keys.add(normalized)
    return keys


def _state_isrc_keys(state: _TrackState) -> set[str]:
    keys: set[str] = set()
    parsed_isrc = state.parsed.isrc if state.parsed is not None else None
    for raw in (state.row.isrc, parsed_isrc):
        normalized = _normalize_isrc(raw)
        if normalized is not None:
            keys.add(normalized)
    return keys


def _flatten_release(release: Any) -> list[_MbTrack]:
    if not isinstance(release, dict):
        return []
    media = release.get("media")
    if not isinstance(media, list):
        return []
    rows: list[tuple[int, int, _MbTrack]] = []
    for medium_index, medium in enumerate(media, start=1):
        if not isinstance(medium, dict):
            continue
        disc = _positive_int(medium.get("position")) or medium_index
        tracks = medium.get("tracks")
        if not isinstance(tracks, list):
            continue
        for track_index, track in enumerate(tracks, start=1):
            if not isinstance(track, dict):
                continue
            position = _positive_int(track.get("position")) or track_index
            number = _positive_int(track.get("number")) or position
            title = str(track.get("title") or "").strip()
            raw_mbid = track.get("mbid") or track.get("recording_mbid")
            if not raw_mbid and isinstance(track.get("recording"), dict):
                raw_mbid = track["recording"].get("id")
            mbid = raw_mbid.strip() if isinstance(raw_mbid, str) and raw_mbid.strip() else None
            rows.append(
                (
                    disc,
                    position,
                    _MbTrack(
                        disc=disc,
                        position=position,
                        track=number,
                        title=title,
                        mbid=mbid,
                        isrcs=_mb_track_isrcs(track),
                    ),
                )
            )
    rows.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in rows]


def _match_tracks(
    states: list[_TrackState],
    expected: list[_MbTrack],
) -> tuple[dict[int, _MbTrack], dict[int, str]]:
    expected_by_mbid: dict[str, list[_MbTrack]] = {}
    expected_by_isrc: dict[str, list[_MbTrack]] = {}
    for item in expected:
        mbid_key = _normalize_mbid(item.mbid)
        if mbid_key is not None:
            expected_by_mbid.setdefault(mbid_key, []).append(item)
        for isrc in item.isrcs:
            expected_by_isrc.setdefault(isrc, []).append(item)

    local_slots = [_explicit_state_numbers(state) for state in states]
    expected_slots = [(item.disc, item.track) for item in expected]
    layout_matches = bool(expected) and len(states) == len(expected)
    if layout_matches:
        layout_matches = all(slot is not None for slot in local_slots)
    if layout_matches:
        local_slot_set = {slot for slot in local_slots if slot is not None}
        expected_slot_set = set(expected_slots)
        layout_matches = (
            len(local_slot_set) == len(local_slots)
            and len(expected_slot_set) == len(expected_slots)
            and local_slot_set == expected_slot_set
        )
    position_map: dict[tuple[int, int], _MbTrack] = {}
    if layout_matches:
        for item in expected:
            position_map[(item.disc, item.track)] = item

    def unique(items: list[_MbTrack]) -> list[_MbTrack]:
        result: list[_MbTrack] = []
        seen: set[int] = set()
        for item in items:
            if id(item) in seen:
                continue
            seen.add(id(item))
            result.append(item)
        return result

    mapping: dict[int, _MbTrack] = {}
    reasons: dict[int, str] = {}
    for state in states:
        row_id = int(state.row.id or 0)
        match: _MbTrack | None = None
        reason: str | None = None
        isrc_keys = _state_isrc_keys(state)

        mbid_candidates: list[_MbTrack] = []
        for mbid_key in _state_mbid_keys(state):
            mbid_candidates.extend(expected_by_mbid.get(mbid_key, []))
        mbid_candidates = unique(mbid_candidates)
        if len(mbid_candidates) == 1:
            match = mbid_candidates[0]
        elif len(mbid_candidates) > 1:
            narrowed = unique(
                [
                    candidate
                    for candidate in mbid_candidates
                    if candidate.isrcs.intersection(isrc_keys)
                ]
            )
            if len(narrowed) == 1:
                match = narrowed[0]
            else:
                reason = "ambiguous"

        if match is None and reason is None and isrc_keys:
            isrc_candidates: list[_MbTrack] = []
            for isrc_key in isrc_keys:
                isrc_candidates.extend(expected_by_isrc.get(isrc_key, []))
            isrc_candidates = unique(isrc_candidates)
            if len(isrc_candidates) == 1:
                match = isrc_candidates[0]
            elif len(isrc_candidates) > 1:
                reason = "ambiguous"

        if match is None and reason is None and layout_matches:
            local_slot = _explicit_state_numbers(state)
            if local_slot is None:
                reason = "unmatched"
            else:
                match = position_map.get(local_slot)
                if match is None:
                    reason = "unmatched"

        if match is None and reason is None:
            reason = "unmatched"
        if match is not None:
            mapping[row_id] = match
        else:
            reasons[row_id] = reason or "unmatched"

    claims: dict[int, list[int]] = {}
    for row_id, item in mapping.items():
        claims.setdefault(id(item), []).append(row_id)
    for row_ids in claims.values():
        if len(row_ids) <= 1:
            continue
        for row_id in row_ids:
            mapping.pop(row_id, None)
            reasons[row_id] = "ambiguous"

    return mapping, reasons


def _truthy(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() not in ("", "0", "false", "no", "off")


def _cover_mime_name(cover: bytes) -> str:
    return "cover.png" if cover.startswith(_PNG_SIGNATURE) else "cover.jpg"


def _embedded_cover(path: Path | None) -> bytes | None:
    if path is None or path.suffix.lower() != ".flac" or not path.is_file():
        return None
    try:
        audio = FLAC(str(path))  # type: ignore[no-untyped-call]
        pictures = audio.pictures
    except Exception:
        return None
    for picture in pictures:
        if picture.type == 3 and picture.data:
            return bytes(picture.data)
    for picture in pictures:
        if picture.data:
            return bytes(picture.data)
    return None


def _album_has_cover_file(states: list[_TrackState], root: Path) -> bool:
    directories: set[Path] = set()
    for state in states:
        if state.path is not None:
            directories.add(state.path.parent)
        elif state.relative is not None:
            candidate = (root / state.relative).parent
            if _contains(root, candidate):
                directories.add(candidate.resolve())
    for directory in directories:
        if (directory / "cover.jpg").is_file() or (directory / "cover.png").is_file():
            return True
    return False


def _album_context(
    states: list[_TrackState], root: Path
) -> tuple[Path | None, list[Path], dict[Path, list[Path]]]:
    root_resolved = root.resolve()
    audio_files: list[Path] = []
    audio_by_dir: dict[Path, list[Path]] = {}
    directories: list[str] = []
    for state in states:
        relative: Path | None = None
        audio: Path | None = None
        audio_dir: Path | None = None
        if state.path is not None:
            try:
                resolved = state.path.resolve()
            except OSError:
                resolved = None
            if resolved is not None and resolved.is_relative_to(root_resolved):
                relative = resolved.relative_to(root_resolved)
                if state.path.is_file():
                    audio = state.path
                    audio_dir = resolved.parent
        if relative is None and state.relative is not None:
            candidate = root_resolved / state.relative
            try:
                resolved = candidate.resolve()
            except OSError:
                resolved = None
            if resolved is not None and resolved.is_relative_to(root_resolved):
                relative = resolved.relative_to(root_resolved)
                if resolved.is_file():
                    audio = resolved
                    audio_dir = resolved.parent
        if relative is not None:
            directories.append(
                normalize_album_dir(posixpath.dirname(relative.as_posix()))
            )
            if audio is not None:
                audio_files.append(audio)
                if audio_dir is not None:
                    audio_by_dir.setdefault(audio_dir, []).append(audio)
    unique = sorted(set(directories))
    if not unique:
        album_dir_relative = ""
    elif len(unique) == 1:
        album_dir_relative = unique[0]
    else:
        album_dir_relative = normalize_album_dir(posixpath.commonpath(unique))
    try:
        album_dir = (
            (root_resolved / album_dir_relative).resolve()
            if album_dir_relative
            else root_resolved
        )
    except OSError:
        return None, audio_files, audio_by_dir
    if not album_dir.is_relative_to(root_resolved):
        return None, audio_files, audio_by_dir
    return album_dir, audio_files, audio_by_dir


def _needs_artwork(album: Album, states: list[_TrackState], root: Path) -> bool:
    root_resolved = root.resolve()
    album_dir, audio_files, audio_by_dir = _album_context(states, root_resolved)
    local_art: dict[str, Any] | None = None
    if album_dir is not None and album_dir.is_relative_to(root_resolved):
        if album_dir.is_dir():
            local_art = detect_local_art(
                album_dir,
                audio_files,
                library_root=root_resolved,
            )
        if local_art is None:
            for directory in sorted(audio_by_dir):
                if directory == album_dir or not directory.is_relative_to(album_dir):
                    continue
                if not directory.is_dir():
                    continue
                found = detect_local_art(
                    directory,
                    audio_by_dir[directory],
                    library_root=root_resolved,
                )
                if found is None:
                    continue
                if found.get("source") == "file":
                    try:
                        relative_dir = directory.relative_to(album_dir).as_posix()
                    except ValueError:
                        continue
                    name = found.get("name")
                    if isinstance(name, str) and relative_dir:
                        found = {**found, "name": f"{relative_dir}/{name}"}
                local_art = found
                break
    extra = dict(album.extra or {})
    if extra.get("local_art") != local_art:
        if local_art is None:
            extra.pop("local_art", None)
        else:
            extra["local_art"] = local_art
        album.extra = extra
    return local_art is None


def _artwork_candidates(
    app: settings_store.AppSettings,
    album: Album,
    detail: dict[str, Any] | None,
) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str]] = []
    for source in app.metadata.authority.artwork:
        if source == "tidal":
            if detail is None:
                continue
            raw_cover = detail.get("cover")
            if isinstance(raw_cover, str) and raw_cover.strip():
                candidates.append(("tidal", raw_cover.strip()))
        elif source == "coverartarchive":
            mbid = (album.mbid or "").strip()
            if mbid:
                url = f"https://coverartarchive.org/release/{mbid}/front-500"
                if (source, url) not in candidates:
                    candidates.append((source, url))
    return candidates


def _artwork_proposal(candidates: list[tuple[str, str]]) -> dict[str, Any]:
    ordered = [{"url": url, "source": source} for source, url in candidates]
    if not ordered:
        return {"url": None, "source": None, "candidates": []}
    first = ordered[0]
    return {
        "url": first["url"],
        "source": first["source"],
        "candidates": ordered,
    }


def _album_directory(states: list[_TrackState], root: Path) -> Path | None:
    album_dir, _audio_files, _audio_by_dir = _album_context(states, root.resolve())
    return album_dir


def _fetch_artwork(
    db: Session,
    settings: Settings,
    source: str,
    url: str,
) -> bytes | None:
    try:
        if source == "tidal":
            return fetch_tidal_artwork(db, settings, url, max_bytes=MAX_ARTWORK_BYTES)
        return fetch_bytes(
            url,
            allowed_hosts=ARTWORK_HOSTS,
            max_bytes=MAX_ARTWORK_BYTES,
        )
    except ProviderBlocked:
        raise
    except Exception:
        return None


_LINK_FALLBACK_ERRNOS = frozenset(
    {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV}
)
_RENAME_UNSUPPORTED_ERRNOS = frozenset(
    {
        errno.ENOSYS,
        errno.EINVAL,
        errno.EPERM,
        errno.ENOTSUP,
        errno.EOPNOTSUPP,
        errno.EXDEV,
    }
)
COVER_NOT_WRITTEN_TEMPLATE = (
    "album {album_id}: cover not written; the filesystem can't create files "
    "without risking overwrites"
)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "short write")
        view = view[written:]


def _create_cover_temp(album_dir: Path, name: str, cover: bytes) -> Path:
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{name}.", suffix=".tmp", dir=str(album_dir)
    )
    temp = Path(temp_name)
    try:
        _set_fd_mode(fd, 0o644, temp)
        _write_all(fd, cover)
        os.fsync(fd)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        temp.unlink(missing_ok=True)
        raise
    os.close(fd)
    return temp


def _publish_cover_noreplace(temp: Path, destination: Path) -> bool:
    try:
        pipeline_audio.rename_noreplace_strict(temp, destination)
    except OSError as exc:
        if exc.errno == errno.EEXIST:
            return True
        if exc.errno in _RENAME_UNSUPPORTED_ERRNOS:
            return False
        raise
    return True


def _write_cover_file(album_dir: Path, cover: bytes) -> bool:
    album_dir.mkdir(parents=True, exist_ok=True)
    name = _cover_mime_name(cover)
    destination = album_dir / name
    temp = _create_cover_temp(album_dir, name, cover)
    published = True
    try:
        try:
            os.link(temp, destination)
        except OSError as exc:
            if exc.errno == errno.EEXIST:
                pass
            elif exc.errno in _LINK_FALLBACK_ERRNOS:
                published = _publish_cover_noreplace(temp, destination)
            else:
                raise
    finally:
        temp.unlink(missing_ok=True)
        fsync_directory(album_dir)
    return published


def _rewrite_track(
    path: Path,
    set_tags: dict[str, list[str]],
    picture: bytes | None,
) -> None:
    if path.suffix.lower() != ".flac" or not path.is_file():
        return
    original_mode = stat.S_IMODE(path.stat().st_mode)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".flac.tmp", dir=str(path.parent)
    )
    temp = Path(temp_name)
    try:
        shutil.copyfile(path, temp)
        patch_flac_tags(temp, set_tags, picture=picture)
        _set_fd_mode(fd, original_mode, temp)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(temp, path)
    finally:
        if fd >= 0:
            os.close(fd)
        if temp.exists():
            temp.unlink()


def _apply_track_fixes(
    states: list[_TrackState],
    album: Album,
    artist_name: str,
    fixes: dict[int, dict[str, Any]],
    album_mbid: str | None,
    cover_bytes: bytes | None,
    *,
    force_all: bool = False,
    root: Path | None = None,
) -> None:
    del album, artist_name, force_all
    for index, state in enumerate(states):
        row_id = int(state.row.id or 0)
        fix = fixes.get(row_id, {})
        if not fix and album_mbid is None and cover_bytes is None:
            continue
        if "title" in fix:
            state.row.title = str(fix["title"])
        if "mbid" in fix:
            state.row.mbid = str(fix["mbid"])
        if "track" in fix or "disc" in fix:
            extra = dict(state.row.extra or {})
            disc, track_no = _state_numbers(state, index)
            if "disc" in fix:
                disc = int(fix["disc"])
            if "track" in fix:
                track_no = int(fix["track"])
            extra["disc_number"] = disc
            extra["track_number"] = track_no
            state.row.extra = extra
        if "explicit" in fix:
            extra = dict(state.row.extra or {})
            extra["explicit"] = bool(fix["explicit"])
            state.row.extra = extra
        path = state.path
        if root is not None:
            if state.relative is None:
                path = None
            else:
                path = _track_path(root, state.relative.as_posix())
        if path is None or not path.is_file():
            continue
        set_tags: dict[str, list[str]] = {}
        if "title" in fix:
            set_tags["TITLE"] = [str(fix["title"])]
        if "mbid" in fix:
            mbid = str(fix["mbid"])
            set_tags["MUSICBRAINZ_TRACKID"] = [mbid]
            set_tags["MUSICBRAINZ_RECORDINGID"] = [mbid]
        if album_mbid is not None:
            set_tags["MUSICBRAINZ_ALBUMID"] = [str(album_mbid)]
        if "disc" in fix:
            set_tags["DISCNUMBER"] = [str(int(fix["disc"]))]
        if "track" in fix:
            set_tags["TRACKNUMBER"] = [str(int(fix["track"]))]
        if "explicit" in fix:
            set_tags["EXPLICIT"] = ["1" if bool(fix["explicit"]) else "0"]
        if set_tags or cover_bytes is not None:
            _rewrite_track(path, set_tags, cover_bytes)


def _fresh_album(db: Session, album_id: int) -> Album | None:
    return db.execute(
        select(Album)
        .where(Album.id == album_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _record_warning(job: Job, warning: str) -> None:
    message = " ".join(str(warning).strip().split())
    if not message:
        return
    extra = dict(job.extra) if isinstance(job.extra, dict) else {}
    warnings = extra.get("warnings")
    items = list(warnings) if isinstance(warnings, list) else []
    if message not in items:
        items.append(message)
    extra["warnings"] = items
    job.extra = extra


def _validate_job_claim(
    db: Session,
    job: Job,
    expected_token: str | None,
) -> None:
    row = db.execute(
        select(Job.status, Job.claim_token)
        .where(Job.id == job.id)
        .with_for_update()
    ).one_or_none()
    if row is None:
        db.rollback()
        raise control.JobStopped("missing")
    status = str(row[0] or "").strip().lower()
    if status != "running" or row[1] != expected_token:
        db.rollback()
        raise control.JobStopped(status)
    if control.shutdown_requested():
        db.rollback()
        raise control.ShutdownRequested()
    db.execute(
        update(Job)
        .where(Job.id == job.id)
        .values(heartbeat_at=utcnow())
    )


def _review_exists(db: Session, dedupe_key: str) -> bool:
    existing = db.scalar(
        select(ReviewItem.id)
        .where(ReviewItem.status == "open", ReviewItem.dedupe_key == dedupe_key)
        .limit(1)
    )
    return existing is not None


def _add_drift(
    db: Session,
    *,
    album_id: int,
    track_id: int | None,
    field: str,
    current: Any,
    proposed: Any,
    source: str,
) -> ReviewItem | None:
    dedupe_key = f"drift:{album_id}:{track_id or 0}:{field}"
    if _review_exists(db, dedupe_key):
        return None
    item = ReviewItem(
        kind="drift",
        status="open",
        album_id=album_id,
        track_id=track_id,
        field=field,
        current=current,
        proposed=proposed,
        source=source,
        candidates=[],
        recommended_track_id=None,
        dedupe_key=dedupe_key,
    )
    db.add(item)
    return item


def _prepare_album(
    db: Session,
    settings: Settings,
    app: settings_store.AppSettings,
    album: Album,
    states: list[_TrackState],
    mb_provider: MusicBrainzProvider | None,
    tidal_source: SourceProvider | None,
    root: Path,
    mb_setup_error: str | None,
    tidal_setup_error: str | None,
    mb_state: _MusicBrainzReleaseState | None = None,
) -> _PreparedAlbum:
    warnings: list[str] = []
    failed = False
    mb_release: dict[str, Any] | None = None
    mb_ok = False
    mb_skipped = False
    if album.mbid:
        if mb_setup_error:
            warnings.append(mb_setup_error)
            failed = True
        elif mb_provider is not None:
            if mb_state is not None and mb_state.circuit_open:
                mb_skipped = True
                failed = True
            else:
                try:
                    raw_release = mb_provider.release(album.mbid)
                except ProviderBlocked:
                    raise
                except MusicBrainzProviderError as exc:
                    if mb_state is not None:
                        mb_state.record_failure()
                    warnings.append(
                        f"MusicBrainz release lookup failed for {album.mbid}: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    failed = True
                except Exception as exc:
                    warnings.append(
                        f"MusicBrainz release lookup failed for {album.mbid}: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    failed = True
                else:
                    if mb_state is not None:
                        mb_state.record_success()
                    if raw_release is None:
                        warnings.append(f"MusicBrainz release not found: {album.mbid}")
                        failed = True
                    elif isinstance(raw_release, dict):
                        mb_release = raw_release
                        mb_ok = True
                    else:
                        warnings.append(
                            f"MusicBrainz returned an invalid release: {album.mbid}"
                        )
                        failed = True

    tidal_detail: dict[str, Any] | None = None
    tidal_ok = False
    if album.tidal_id:
        if tidal_setup_error:
            warnings.append(tidal_setup_error)
            failed = True
        elif tidal_source is not None:
            try:
                raw_detail = tidal_source.album(album.tidal_id)
            except ProviderBlocked:
                raise
            except Exception as exc:
                warnings.append(
                    f"TIDAL album lookup failed for {album.tidal_id}: "
                    f"{type(exc).__name__}: {exc}"
                )
                failed = True
            else:
                if raw_detail is None:
                    warnings.append(f"TIDAL album not found: {album.tidal_id}")
                    failed = True
                elif isinstance(raw_detail, dict):
                    tidal_detail = raw_detail
                    tidal_ok = True
                else:
                    warnings.append(f"TIDAL returned an invalid album: {album.tidal_id}")
                    failed = True

    candidates = _artwork_candidates(app, album, tidal_detail)
    artwork_bytes: bytes | None = None
    artwork_source: str | None = None
    artwork_url: str | None = None
    artwork_failed = False
    if "artwork" in app.metadata.autofix and _needs_artwork(album, states, root) and candidates:
        for source, url in candidates:
            try:
                data = _fetch_artwork(db, settings, source, url)
            except ProviderBlocked:
                raise
            except Exception:
                data = None
            if data is not None:
                artwork_bytes = data
                artwork_source = source
                artwork_url = url
                break
        if artwork_bytes is None:
            artwork_failed = True
            failed = True
            warnings.append("Could not fetch artwork from any configured source")
    return _PreparedAlbum(
        mb_release=mb_release,
        mb_ok=mb_ok,
        tidal_detail=tidal_detail,
        tidal_ok=tidal_ok,
        warnings=warnings,
        failed=failed,
        artwork_candidates=candidates,
        artwork_bytes=artwork_bytes,
        artwork_source=artwork_source,
        artwork_url=artwork_url,
        artwork_failed=artwork_failed,
        mb_skipped=mb_skipped,
    )


def _apply_verification(
    db: Session,
    app: settings_store.AppSettings,
    album: Album,
    artist_name: str,
    states: list[_TrackState],
    prepared: _PreparedAlbum,
    root: Path,
    *,
    job: Job | None = None,
) -> None:
    autofix = set(app.metadata.autofix)
    fixes: dict[int, dict[str, Any]] = {}
    reviews: list[dict[str, Any]] = []

    def add_review(
        *,
        track_id: int | None,
        field: str,
        current: Any,
        proposed: Any,
        source: str,
    ) -> None:
        reviews.append(
            {
                "track_id": track_id,
                "field": field,
                "current": current,
                "proposed": proposed,
                "source": source,
            }
        )

    album_mbid_fix: str | None = None
    if prepared.mb_ok and prepared.mb_release is not None:
        expected = _flatten_release(prepared.mb_release)
        album_mbid_key = _normalize_mbid(album.mbid)
        mismatched_album_tags = [
            _tag_album_mbid(state.parsed)
            for state in states
            if state.parsed is not None
            and _normalize_mbid(_tag_album_mbid(state.parsed)) != album_mbid_key
        ]
        if mismatched_album_tags:
            if "ids" in autofix:
                if album.mbid:
                    album_mbid_fix = album.mbid
            else:
                add_review(
                    track_id=None,
                    field="ids",
                    current=mismatched_album_tags[0],
                    proposed=album.mbid,
                    source="musicbrainz",
                )
        if expected and len(states) != len(expected):
            add_review(
                track_id=None,
                field="track_count",
                current=len(states),
                proposed=len(expected),
                source="musicbrainz",
            )
        mapping, reasons = _match_tracks(states, expected)
        for index, state in enumerate(states):
            row_id = int(state.row.id or 0)
            if row_id in reasons:
                current_title = str(
                    state.row.title
                    or (state.parsed.title if state.parsed is not None else "")
                )
                if reasons[row_id] == "ambiguous":
                    proposed_mapping = "Ambiguous MusicBrainz recording match"
                else:
                    proposed_mapping = "No matching MusicBrainz recording"
                add_review(
                    track_id=row_id,
                    field="track_mapping",
                    current=current_title,
                    proposed=proposed_mapping,
                    source="musicbrainz",
                )
                continue
            wanted = mapping.get(row_id)
            if wanted is None:
                continue
            if wanted.mbid:
                wanted_mbid_key = _normalize_mbid(wanted.mbid)
                tag_mbid = _tag_track_mbid(state.parsed)
                mbid_mismatch = _normalize_mbid(state.row.mbid) != wanted_mbid_key or (
                    state.parsed is not None
                    and _normalize_mbid(tag_mbid) != wanted_mbid_key
                )
                if mbid_mismatch:
                    current_ids = {"db": state.row.mbid, "tag": tag_mbid}
                    if "ids" in autofix:
                        fixes.setdefault(row_id, {})["mbid"] = wanted.mbid
                    else:
                        add_review(
                            track_id=row_id,
                            field="ids",
                            current=current_ids,
                            proposed=wanted.mbid,
                            source="musicbrainz",
                        )
            local_disc, local_track = _state_numbers(state, index)
            parsed_numbers = _parsed_numbers(state, index)
            numbers_mismatch = (
                local_disc != wanted.disc
                or local_track != wanted.track
                or (
                    parsed_numbers is not None
                    and parsed_numbers != (wanted.disc, wanted.track)
                )
            )
            if numbers_mismatch:
                current_numbers = {"disc": local_disc, "number": local_track}
                proposed_numbers = {"disc": wanted.disc, "number": wanted.track}
                if "track_numbers" in autofix:
                    fixes.setdefault(row_id, {})["disc"] = wanted.disc
                    fixes[row_id]["track"] = wanted.track
                else:
                    add_review(
                        track_id=row_id,
                        field="track_numbers",
                        current=current_numbers,
                        proposed=proposed_numbers,
                        source="musicbrainz",
                    )
            if wanted.title and (
                state.row.title.strip() != wanted.title
                or (
                    state.parsed is not None
                    and state.parsed.title.strip() != wanted.title
                )
            ):
                current_title = (
                    state.row.title
                    if state.row.title.strip() != wanted.title
                    else (
                        state.parsed.title
                        if state.parsed is not None
                        else state.row.title
                    )
                )
                if "titles" in autofix:
                    fixes.setdefault(row_id, {})["title"] = wanted.title
                else:
                    add_review(
                        track_id=row_id,
                        field="title",
                        current=current_title,
                        proposed=wanted.title,
                        source="musicbrainz",
                    )

    if prepared.tidal_ok and prepared.tidal_detail is not None:
        detail = prepared.tidal_detail
        available = detail.get("complete") is not False
        if "streamable" in detail and not _truthy(detail.get("streamable")):
            available = False
        raw_tracks = detail.get("tracks")
        if isinstance(raw_tracks, list):
            if not raw_tracks:
                available = False
            for raw_track in raw_tracks:
                if isinstance(raw_track, dict) and "streamable" in raw_track:
                    if not _truthy(raw_track.get("streamable")):
                        available = False
        album_extra = album.extra if isinstance(album.extra, dict) else {}
        recorded_available = album_extra.get("available")
        current_available = (
            recorded_available if isinstance(recorded_available, bool) else True
        )
        if current_available != available:
            add_review(
                track_id=None,
                field="availability",
                current={"available": current_available},
                proposed={"available": available},
                source="tidal",
            )

        expected_explicit = _truthy(detail.get("explicit"))
        db_explicit = album_extra.get("explicit")
        db_mismatch = (
            isinstance(db_explicit, bool) and db_explicit != expected_explicit
        )
        tag_values = [
            state.parsed.explicit for state in states if state.parsed is not None
        ]
        tags_mismatch = any(value != expected_explicit for value in tag_values)
        if db_mismatch or tags_mismatch:
            current_explicit = _current_explicit_value(
                db_explicit, tag_values, expected_explicit
            )
            if "explicit" in autofix:
                extra = dict(album_extra)
                extra["explicit"] = expected_explicit
                album.extra = extra
                for state in states:
                    fixes.setdefault(int(state.row.id or 0), {})[
                        "explicit"
                    ] = expected_explicit
            else:
                add_review(
                    track_id=None,
                    field="explicit",
                    current=current_explicit,
                    proposed=expected_explicit,
                    source="tidal",
                )

    needs_artwork = _needs_artwork(album, states, root)
    cover_bytes: bytes | None = None
    if prepared.artwork_candidates and needs_artwork:
        source, _url = prepared.artwork_candidates[0]
        proposal = _artwork_proposal(prepared.artwork_candidates)
        if "artwork" in autofix:
            if (
                prepared.artwork_bytes is not None
                and prepared.artwork_source is not None
                and prepared.artwork_url is not None
            ):
                installed = True
                album_dir = _album_directory(states, root)
                if album_dir is not None and album_dir.is_relative_to(root):
                    installed = (
                        _write_cover_file(album_dir, prepared.artwork_bytes)
                        is not False
                    )
                if installed:
                    cover_bytes = prepared.artwork_bytes
                    album.cover = prepared.artwork_url
                    album_extra = dict(album.extra or {})
                    album_extra["artwork_source"] = prepared.artwork_source
                    album.extra = album_extra
                    _needs_artwork(album, states, root)
                else:
                    if job is not None:
                        _record_warning(
                            job,
                            COVER_NOT_WRITTEN_TEMPLATE.format(
                                album_id=int(album.id or 0)
                            ),
                        )
                    add_review(
                        track_id=None,
                        field="artwork",
                        current={"cover": album.cover},
                        proposed=proposal,
                        source=source,
                    )
            else:
                add_review(
                    track_id=None,
                    field="artwork",
                    current={"cover": album.cover},
                    proposed=proposal,
                    source=source,
                )
        else:
            add_review(
                track_id=None,
                field="artwork",
                current={"cover": album.cover},
                proposed=proposal,
                source=source,
            )

    _apply_track_fixes(
        states,
        album,
        artist_name,
        fixes,
        album_mbid_fix,
        cover_bytes,
        root=root,
    )

    for review in reviews:
        _add_drift(
            db,
            album_id=int(album.id),
            track_id=review["track_id"],
            field=review["field"],
            current=review["current"],
            proposed=review["proposed"],
            source=review["source"],
        )

    if not prepared.failed and any(_readable_state(state, root) for state in states):
        album.verified_at = utcnow()


def _verify_album(
    db: Session,
    settings: Settings,
    app: settings_store.AppSettings,
    album: Album,
    mb_provider: MusicBrainzProvider | None,
    tidal_source: SourceProvider | None,
    root: Path,
    *,
    job: Job | None = None,
    expected_token: str | None = None,
    mb_setup_error: str | None = None,
    tidal_setup_error: str | None = None,
    mb_state: _MusicBrainzReleaseState | None = None,
) -> None:
    album_id = int(album.id or 0)
    if album_lock_for(db, album_id) is None:
        return
    fresh_album = _fresh_album(db, album_id)
    if fresh_album is None:
        return
    initial_states = _read_local_tracks(db, fresh_album, root)
    if not initial_states:
        return
    if not any(_readable_state(state, root) for state in initial_states):
        if job is not None:
            _record_warning(
                job,
                f"Skipping album {album_id}: no readable local audio files",
            )
        return
    artist = db.get(Artist, fresh_album.artist_id)
    artist_name = artist.name if artist is not None else "Unknown Artist"
    prepared = _prepare_album(
        db,
        settings,
        app,
        fresh_album,
        initial_states,
        mb_provider,
        tidal_source,
        root,
        mb_setup_error,
        tidal_setup_error,
        mb_state=mb_state,
    )
    if job is not None:
        _validate_job_claim(db, job, expected_token)
        for warning in prepared.warnings:
            _record_warning(job, warning)
        if prepared.mb_skipped:
            _record_warning(job, MB_SKIPPED_WARNING)
        fresh_album = _fresh_album(db, album_id)
        if fresh_album is None:
            return
        states = _read_local_tracks(db, fresh_album, root)
    else:
        states = initial_states
    if not states:
        return
    if not any(_readable_state(state, root) for state in states):
        if job is not None:
            _record_warning(
                job,
                f"Skipping album {album_id}: no readable local audio files",
            )
        return
    _apply_verification(
        db,
        app,
        fresh_album,
        artist_name,
        states,
        prepared,
        root,
        job=job,
    )


def _albums_due(db: Session, nights: int) -> list[int]:
    has_local_track = exists().where(Track.album_id == Album.id)
    total = int(
        db.scalar(
            select(func.count(Album.id)).where(has_local_track)
        )
        or 0
    )
    if total <= 0:
        return []
    batches = max(1, int(nights))
    limit = math.ceil(total / batches)
    album_ids = db.scalars(
        select(Album.id)
        .where(has_local_track)
        .order_by(
            func.greatest(Album.verified_at, Album.verify_attempted_at)
            .asc()
            .nullsfirst(),
            Album.id,
        )
        .limit(limit)
    ).all()
    return [int(album_id) for album_id in album_ids]


def _close_provider(provider: MusicBrainzProvider | None) -> None:
    if provider is None:
        return
    close = getattr(provider, "close", None)
    if callable(close):
        close()


def handle(db: Session, job: Job, settings: Settings) -> None:
    """Verify a nightly fraction of library albums against metadata authorities."""
    kind = str(job.kind or "").strip().lower()
    if kind != "metadata_verify":
        raise MetadataJobError(f"Unsupported metadata job kind: {job.kind!r}")
    original_token = job.claim_token
    app = settings_store.load(db, settings.app_key)
    album_ids = _albums_due(db, app.metadata.nights)
    if not album_ids:
        return
    mb_provider: MusicBrainzProvider | None = None
    mb_setup_error: str | None = None
    try:
        mb_provider = musicbrainz_provider_for(db, settings)
    except ProviderBlocked:
        raise
    except Exception as exc:
        mb_provider = None
        mb_setup_error = (
            f"MusicBrainz provider unavailable: {type(exc).__name__}: {exc}"
        )
    tidal_source: SourceProvider | None = None
    tidal_setup_error: str | None = None
    try:
        tidal_source = source_for(db, settings)
    except ProviderBlocked:
        raise
    except TidalProviderError as exc:
        tidal_source = None
        tidal_setup_error = f"TIDAL provider unavailable: {type(exc).__name__}: {exc}"
    except Exception as exc:
        tidal_source = None
        tidal_setup_error = f"TIDAL provider unavailable: {type(exc).__name__}: {exc}"
    root = Path(settings.library_path).resolve()
    mb_state = _MusicBrainzReleaseState()
    try:
        for album_id in album_ids:
            _validate_job_claim(db, job, original_token)
            db.commit()
            album = _fresh_album(db, album_id)
            if album is None:
                continue
            album.verify_attempted_at = utcnow()
            db.commit()
            try:
                _verify_album(
                    db,
                    settings,
                    app,
                    album,
                    mb_provider,
                    tidal_source,
                    root,
                    job=job,
                    expected_token=original_token,
                    mb_setup_error=mb_setup_error,
                    tidal_setup_error=tidal_setup_error,
                    mb_state=mb_state,
                )
                _validate_job_claim(db, job, original_token)
                db.commit()
            except (ProviderBlocked, control.JobStopped):
                raise
            except Exception as exc:
                db.rollback()
                _validate_job_claim(db, job, original_token)
                _record_warning(job, f"album {album_id}: {type(exc).__name__}")
                db.commit()
        db.commit()
    finally:
        _close_provider(mb_provider)


def _drift_track_states(
    db: Session,
    album: Album,
    root: Path,
    track_id: int | None,
) -> list[_TrackState]:
    states = _read_local_tracks(db, album, root)
    if track_id is None:
        return states
    return [state for state in states if int(state.row.id or 0) == int(track_id)]


def _proposed_track_mbid(proposed: Any) -> str | None:
    if isinstance(proposed, str):
        value = proposed.strip()
        return value or None
    if isinstance(proposed, dict):
        for key in (
            "mbid",
            "musicbrainz_recording",
            "musicbrainz_track",
            "recording_mbid",
            "id",
        ):
            raw = proposed.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return None


def _proposed_album_mbid(proposed: Any) -> str | None:
    if isinstance(proposed, str):
        value = proposed.strip()
        return value or None
    if isinstance(proposed, dict):
        for key in ("album_mbid", "musicbrainz_release", "mbid", "id"):
            raw = proposed.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return None


def _proposed_bool(value: Any) -> bool | None:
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


def _artwork_apply_candidates(
    proposed: Any,
    fallback_source: Any,
) -> list[tuple[str, str]]:
    default_source: str | None = None
    if isinstance(fallback_source, str) and fallback_source.strip():
        default_source = fallback_source.strip()

    def parse_url(raw: Any) -> str | None:
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return None

    def parse_source(raw: Any) -> str | None:
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return None

    candidates: list[tuple[str, str]] = []
    if isinstance(proposed, dict):
        raw_candidates = proposed.get("candidates")
        if isinstance(raw_candidates, list):
            for entry in raw_candidates:
                url: str | None = None
                source: str | None = None
                if isinstance(entry, dict):
                    url = parse_url(entry.get("url") or entry.get("cover"))
                    source = parse_source(entry.get("source"))
                elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
                    source = parse_source(entry[0])
                    url = parse_url(entry[1])
                elif isinstance(entry, str):
                    url = parse_url(entry)
                if source is None:
                    source = default_source
                if url is not None and source is not None:
                    candidates.append((source, url))
        if not candidates:
            url = parse_url(proposed.get("url") or proposed.get("cover"))
            source = parse_source(proposed.get("source")) or default_source
            if url is not None and source is not None:
                candidates.append((source, url))
    elif isinstance(proposed, str):
        url = parse_url(proposed)
        if url is not None and default_source is not None:
            candidates.append((default_source, url))
    return candidates


def apply_drift(
    db: Session,
    settings: Settings,
    item: ReviewItem,
    *,
    resolved_by: int | None = None,
) -> ReviewItem:
    """Apply a drift item's proposed value to the database and file tags."""
    if item.kind != "drift":
        raise ValueError(f"Review item is not a drift item: {item.kind!r}")
    root = Path(settings.library_path).resolve()
    if item.id is not None:
        fresh_item = db.execute(
            select(ReviewItem)
            .where(ReviewItem.id == item.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if fresh_item is not None:
            item = fresh_item

    album: Album | None = None
    states: list[_TrackState] = []
    track: Track | None = None
    artist_name = "Unknown Artist"
    if item.album_id is not None:
        album_lock_for(db, int(item.album_id))
        album = _fresh_album(db, int(item.album_id))
        if album is not None:
            artist = db.get(Artist, album.artist_id)
            artist_name = artist.name if artist is not None else "Unknown Artist"
            states = _drift_track_states(db, album, root, item.track_id)
            if item.track_id is not None:
                track = db.execute(
                    select(Track)
                    .where(Track.id == item.track_id)
                    .execution_options(populate_existing=True)
                ).scalar_one_or_none()

    if album is not None:
        proposed = item.proposed
        field = item.field or ""
        fixes: dict[int, dict[str, Any]]
        if field == "ids":
            if item.track_id is not None:
                mbid = _proposed_track_mbid(proposed)
                if mbid is not None and track is not None:
                    track.mbid = mbid
                    fixes = {int(track.id or 0): {"mbid": mbid}}
                    _apply_track_fixes(
                        states, album, artist_name, fixes, None, None, root=root
                    )
            else:
                mbid = _proposed_album_mbid(proposed)
                if mbid is not None:
                    album.mbid = mbid
                    _apply_track_fixes(
                        states, album, artist_name, {}, mbid, None, root=root
                    )
        elif field == "title" and track is not None:
            title = proposed if isinstance(proposed, str) else None
            if title:
                track.title = title
                fixes = {int(track.id or 0): {"title": title}}
                _apply_track_fixes(
                    states, album, artist_name, fixes, None, None, root=root
                )
        elif field == "track_numbers" and track is not None and isinstance(proposed, dict):
            disc = _positive_int(proposed.get("disc"))
            track_no = _positive_int(proposed.get("number"))
            if track_no is None:
                track_no = _positive_int(proposed.get("track"))
            fix: dict[str, Any] = {}
            if disc is not None:
                fix["disc"] = disc
            if track_no is not None:
                fix["track"] = track_no
            if fix:
                fixes = {int(track.id or 0): fix}
                _apply_track_fixes(
                    states, album, artist_name, fixes, None, None, root=root
                )
        elif field == "explicit":
            explicit = _proposed_bool(proposed)
            if explicit is not None:
                album_extra = dict(album.extra or {})
                album_extra["explicit"] = explicit
                album.extra = album_extra
                fixes = {
                    int(state.row.id or 0): {"explicit": explicit}
                    for state in states
                }
                _apply_track_fixes(
                    states, album, artist_name, fixes, None, None, root=root
                )
        elif field == "artwork":
            candidates = _artwork_apply_candidates(proposed, item.source)
            if not candidates:
                raise ArtworkFetchError(ARTWORK_FETCH_FAILED_DETAIL)
            cover_bytes: bytes | None = None
            chosen_source: str | None = None
            chosen_url: str | None = None
            for source, url in candidates:
                try:
                    data = _fetch_artwork(db, settings, source, url)
                except ProviderBlocked:
                    data = None
                if data is not None:
                    cover_bytes = data
                    chosen_source = source
                    chosen_url = url
                    break
            if cover_bytes is None or chosen_source is None or chosen_url is None:
                raise ArtworkFetchError(ARTWORK_FETCH_FAILED_DETAIL)
            album_dir = _album_directory(states, root)
            installed = True
            if album_dir is not None and album_dir.is_relative_to(root):
                installed = _write_cover_file(album_dir, cover_bytes) is not False
            if not installed:
                return item
            album.cover = chosen_url
            album_extra = dict(album.extra or {})
            album_extra["artwork_source"] = chosen_source
            album.extra = album_extra
            if album_dir is not None and album_dir.is_relative_to(root):
                _needs_artwork(album, states, root)
            _apply_track_fixes(
                states,
                album,
                artist_name,
                {},
                None,
                cover_bytes,
                force_all=True,
                root=root,
            )

    item.status = "applied"
    item.resolved_at = utcnow()
    item.resolved_by = resolved_by
    db.flush()
    return item


__all__ = ["ArtworkFetchError", "MetadataJobError", "apply_drift", "handle"]
