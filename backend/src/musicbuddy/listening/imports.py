"""One-off listening history imports (SCR-01): ListenBrainz exports and Last.fm CSVs."""

from __future__ import annotations

import csv
import dataclasses
import hashlib
import json
import re
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from musicbuddy.db.listening import Listen
from musicbuddy.listening import rules
from musicbuddy.listening.record import ListenInput, record_listen

MAX_ZIP_MEMBERS = 10_000
MAX_ZIP_TOTAL_UNCOMPRESSED = 2 * 1024**3
MAX_ZIP_MEMBER_UNCOMPRESSED = 256 * 1024**2
MAX_JSONL_LINE_BYTES = 1024**2
MAX_SINGLE_JSON_BYTES = 64 * 1024**2
CHECKPOINT_EVERY = 500
IMPORT_FORMATS = ("listenbrainz_zip", "lastfm_csv")
_LARGE_JSON_MESSAGE = (
    "Single JSON import is over 64 MiB; use the ListenBrainz zip export instead"
)
_LISTEN_INPUT_SUPPORTS_EVENT_KEY = any(
    field.name == "event_key" for field in dataclasses.fields(ListenInput)
)

_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_DATE_RE = re.compile(
    r"^\s*(\d{1,2})\s+([A-Za-z]{3,})\s+(\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$"
)


class ListenImportError(RuntimeError):
    """Raised when an import file cannot be read or validated."""


def _event_key(user_id: int, format_name: str, listen: ListenInput) -> str:
    epoch = int(listen.listened_at.timestamp())
    artist = rules.normalize_text(listen.artist_name)
    track = rules.normalize_text(listen.track_name)
    digest = hashlib.sha256(f"{artist}|{track}".encode()).hexdigest()[:32]
    return f"import:{user_id}:{format_name}:{epoch}:{digest}"


@dataclass
class _ImportState:
    db: Session
    user_id: int
    max_id: int
    checkpoint: Callable[[], None] | None
    format: str = ""
    imported: int = 0
    skipped: int = 0
    duplicates: int = 0
    processed: int = 0

    def _bump(self) -> None:
        self.processed += 1
        if self.checkpoint is not None and self.processed % CHECKPOINT_EVERY == 0:
            self.checkpoint()

    def skip(self) -> None:
        self.skipped += 1
        self._bump()

    def record(self, listen: ListenInput) -> None:
        try:
            if _LISTEN_INPUT_SUPPORTS_EVENT_KEY:
                listen = dataclasses.replace(
                    listen,
                    event_key=_event_key(self.user_id, self.format, listen),
                )
            row = record_listen(self.db, listen)
        except ValueError:
            self.skipped += 1
        else:
            if row is None:
                self.skipped += 1
            elif int(row.id) > self.max_id:
                self.imported += 1
                self.max_id = int(row.id)
            else:
                self.duplicates += 1
        self._bump()

    def as_dict(self) -> dict[str, int]:
        return {
            "imported": self.imported,
            "skipped": self.skipped,
            "duplicates": self.duplicates,
        }


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _clean_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _mbid_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [
            str(item).strip()
            for item in value
            if isinstance(item, str) and item.strip()
        ]
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                return _mbid_list(parsed)
        if "," in stripped or ";" in stripped:
            return [
                part.strip()
                for part in re.split(r"[,;]", stripped)
                if part.strip()
            ]
        return [stripped]
    return []


def _lb_listen_input(obj: Any, user_id: int) -> ListenInput:
    if not isinstance(obj, dict):
        raise ValueError("listen must be an object")
    item: dict[str, Any] = obj
    if "track_metadata" not in item:
        payload = item.get("payload")
        if isinstance(payload, dict) and "track_metadata" in payload:
            item = payload
    metadata = item.get("track_metadata")
    if not isinstance(metadata, dict):
        raise ValueError("track_metadata is required")
    listened_raw = item.get("listened_at")
    timestamp = _as_number(listened_raw)
    if timestamp is None:
        raise ValueError("listened_at is required")
    try:
        listened_at = datetime.fromtimestamp(timestamp, tz=UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError("invalid listened_at") from exc
    artist = _clean_str(metadata.get("artist_name"))
    track = _clean_str(metadata.get("track_name"))
    if artist is None or track is None:
        raise ValueError("artist_name and track_name are required")
    release = _clean_str(metadata.get("release_name"))
    additional_raw = metadata.get("additional_info")
    additional: dict[str, Any] = (
        additional_raw if isinstance(additional_raw, dict) else {}
    )
    duration_ms: int | None = None
    if additional.get("duration_ms") is not None:
        number = _as_number(additional.get("duration_ms"))
        if number is None:
            raise ValueError("invalid duration_ms")
        duration_ms = int(round(number))
    elif additional.get("duration") is not None:
        number = _as_number(additional.get("duration"))
        if number is None:
            raise ValueError("invalid duration")
        duration_ms = int(round(number * 1000))
    return ListenInput(
        user_id=user_id,
        server_account_id=None,
        source="import_listenbrainz",
        client="other",
        listened_at=listened_at,
        artist_name=artist,
        track_name=track,
        release_name=release,
        duration_ms=duration_ms,
        played_ms=None,
        recording_mbid=_clean_str(additional.get("recording_mbid")),
        release_mbid=_clean_str(additional.get("release_mbid")),
        artist_mbids=_mbid_list(
            additional.get("artist_mbids")
            if additional.get("artist_mbids") is not None
            else additional.get("artist_mbid")
        ),
        isrc=_clean_str(additional.get("isrc")),
    )


def _extract_json_items(parsed: Any) -> list[Any] | None:
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        if "track_metadata" in parsed:
            return [parsed]
        listens = parsed.get("listens")
        if isinstance(listens, list):
            return listens
        payload = parsed.get("payload")
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            if "track_metadata" in payload:
                return [payload]
            nested = payload.get("listens")
            if isinstance(nested, list):
                return nested
    return None


def _process_payload(parsed: Any, state: _ImportState) -> None:
    items = _extract_json_items(parsed)
    if items is None:
        state.skip()
        return
    for obj in items:
        try:
            listen = _lb_listen_input(obj, state.user_id)
        except (ValueError, TypeError, OverflowError):
            state.skip()
            continue
        state.record(listen)


def _process_json_bytes(data: bytes, state: _ImportState) -> None:
    text = data.decode("utf-8-sig", errors="replace")
    try:
        parsed = json.loads(text)
    except ValueError:
        state.skip()
        return
    _process_payload(parsed, state)


def _validate_zip_name(name: str) -> None:
    if not name or "\x00" in name:
        raise ListenImportError("Invalid zip member name")
    if "\\" in name:
        raise ListenImportError("Invalid zip member name")
    if name.startswith("/"):
        raise ListenImportError("Invalid zip member name")
    parts = name.split("/")
    if any(part == ".." for part in parts):
        raise ListenImportError("Invalid zip member name")
    if len(parts[0]) >= 2 and parts[0][1] == ":":
        raise ListenImportError("Invalid zip member name")


def _is_lb_listen_member(name: str) -> bool:
    lowered = name.lower()
    if not lowered.startswith("listens/"):
        return False
    return lowered.endswith(".jsonl") or lowered.endswith(".json")


def _check_actual_sizes(member_bytes: int, total_actual: int) -> None:
    if member_bytes > MAX_ZIP_MEMBER_UNCOMPRESSED:
        raise ListenImportError("Zip member too large")
    if total_actual > MAX_ZIP_TOTAL_UNCOMPRESSED:
        raise ListenImportError("Zip archive too large")


def _read_jsonl_line(
    stream: Any, max_bytes: int
) -> tuple[bytes | None, int] | None:
    """Read one line without buffering more than the cap.

    Returns ``(content, size)`` for a line within the cap, ``(None, size)`` for
    an oversize line that should be skipped, or ``None`` at end of stream.
    """
    limit = max_bytes + 2
    chunk = stream.readline(limit)
    if not chunk:
        return None
    size = len(chunk)
    if chunk.endswith(b"\n"):
        content = chunk[:-1]
        if content.endswith(b"\r"):
            content = content[:-1]
        if len(content) <= max_bytes:
            return content, size
        return None, size
    if len(chunk) >= limit:
        while True:
            more = stream.readline(65536)
            if not more:
                break
            size += len(more)
            if more.endswith(b"\n"):
                break
        return None, size
    content = chunk[:-1] if chunk.endswith(b"\r") else chunk
    if len(content) <= max_bytes:
        return content, size
    return None, size


def _process_jsonl_lines(
    raw_lines: Any,
    state: _ImportState,
    *,
    total_actual: list[int] | None = None,
    member_bytes: list[int] | None = None,
) -> None:
    first_line = True
    while True:
        read = _read_jsonl_line(raw_lines, MAX_JSONL_LINE_BYTES)
        if read is None:
            break
        raw_line, line_bytes = read
        if total_actual is not None:
            total_actual[0] += line_bytes
        if member_bytes is not None:
            member_bytes[0] += line_bytes
            _check_actual_sizes(member_bytes[0], total_actual[0] if total_actual else 0)
        if raw_line is None:
            state.skip()
            first_line = False
            continue
        line = raw_line.decode("utf-8", errors="replace")
        if first_line:
            line = line.lstrip("\ufeff")
            first_line = False
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError:
            state.skip()
            continue
        _process_payload(parsed, state)


def _import_lb_member(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    state: _ImportState,
    total_actual: list[int],
) -> None:
    name = info.filename.lower()
    try:
        with archive.open(info, "r") as raw:
            if name.endswith(".jsonl"):
                _process_jsonl_lines(
                    raw,
                    state,
                    total_actual=total_actual,
                    member_bytes=[0],
                )
            else:
                if int(info.file_size) > MAX_SINGLE_JSON_BYTES:
                    raise ListenImportError(_LARGE_JSON_MESSAGE)
                member_bytes = 0
                chunks: list[bytes] = []
                while True:
                    chunk = raw.read(65536)
                    if not chunk:
                        break
                    member_bytes += len(chunk)
                    total_actual[0] += len(chunk)
                    _check_actual_sizes(member_bytes, total_actual[0])
                    if member_bytes > MAX_SINGLE_JSON_BYTES:
                        raise ListenImportError(_LARGE_JSON_MESSAGE)
                    chunks.append(chunk)
                _process_json_bytes(b"".join(chunks), state)
    except ListenImportError:
        raise
    except (OSError, RuntimeError, zipfile.BadZipFile, EOFError) as exc:
        raise ListenImportError("Invalid ListenBrainz export") from exc


def _import_lb_zip(path: Path, state: _ImportState) -> None:
    try:
        archive = zipfile.ZipFile(path, "r")
    except (zipfile.BadZipFile, OSError) as exc:
        raise ListenImportError("Invalid ListenBrainz export") from exc
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ZIP_MEMBERS:
            raise ListenImportError("Zip archive has too many entries")
        total_declared = 0
        for info in infos:
            _validate_zip_name(info.filename)
            if info.file_size > MAX_ZIP_MEMBER_UNCOMPRESSED:
                raise ListenImportError("Zip member too large")
            total_declared += int(info.file_size)
            if total_declared > MAX_ZIP_TOTAL_UNCOMPRESSED:
                raise ListenImportError("Zip archive too large")
        total_actual = [0]
        members = sorted(
            (
                info
                for info in infos
                if not info.is_dir() and _is_lb_listen_member(info.filename)
            ),
            key=lambda item: item.filename,
        )
        for info in members:
            _import_lb_member(archive, info, state, total_actual)


def _import_lb_single(path: Path, state: _ImportState) -> None:
    suffix = path.suffix.lower()
    if suffix == ".jsonl":
        try:
            with path.open("rb") as handle:
                _process_jsonl_lines(handle, state)
        except OSError as exc:
            raise ListenImportError("Unable to read ListenBrainz export") from exc
    elif suffix == ".json":
        try:
            if path.stat().st_size > MAX_SINGLE_JSON_BYTES:
                raise ListenImportError(_LARGE_JSON_MESSAGE)
            with path.open("rb") as handle:
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = handle.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_SINGLE_JSON_BYTES:
                        raise ListenImportError(_LARGE_JSON_MESSAGE)
                    chunks.append(chunk)
        except OSError as exc:
            raise ListenImportError("Unable to read ListenBrainz export") from exc
        _process_json_bytes(b"".join(chunks), state)
    else:
        raise ListenImportError("Invalid ListenBrainz export")


def _parse_lastfm_date(value: str) -> datetime:
    match = _DATE_RE.match(value)
    if match is None:
        raise ValueError("invalid Last.fm date")
    day = int(match.group(1))
    month = _MONTHS.get(match.group(2).lower()[:3])
    if month is None:
        raise ValueError("invalid Last.fm date")
    year = int(match.group(3))
    hour = int(match.group(4))
    minute = int(match.group(5))
    second = int(match.group(6) or 0)
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=UTC)
    except ValueError as exc:
        raise ValueError("invalid Last.fm date") from exc


def _parse_uts(value: str) -> datetime:
    number = _as_number(value)
    if number is None:
        raise ValueError("invalid uts")
    try:
        return datetime.fromtimestamp(number, tz=UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError("invalid uts") from exc


def _csv_listen_input(
    *,
    user_id: int,
    artist: str,
    album: str,
    track: str,
    listened_at: datetime,
    recording_mbid: str | None,
    release_mbid: str | None,
    artist_mbids: list[str],
    isrc: str | None,
) -> ListenInput:
    return ListenInput(
        user_id=user_id,
        server_account_id=None,
        source="import_lastfm",
        client="other",
        listened_at=listened_at,
        artist_name=artist,
        track_name=track,
        release_name=album or None,
        duration_ms=None,
        played_ms=None,
        recording_mbid=recording_mbid,
        release_mbid=release_mbid,
        artist_mbids=artist_mbids,
        isrc=isrc,
    )


def _import_lastfm_csv(path: Path, state: _ImportState) -> None:
    try:
        handle = path.open(
            "r", encoding="utf-8-sig", errors="replace", newline=""
        )
    except OSError as exc:
        raise ListenImportError("Unable to read Last.fm CSV") from exc
    with handle:
        reader = csv.reader(handle)
        try:
            first = next(reader, None)
        except csv.Error as exc:
            raise ListenImportError("Invalid Last.fm CSV") from exc
        if first is None:
            return
        names = [item.strip().lower() for item in first]
        is_header = (
            "artist" in names
            and "album" in names
            and "track" in names
            and ("uts" in names or "date" in names)
        )
        if is_header:
            index = {name: position for position, name in enumerate(names)}
            required = {"artist", "album", "track"}
            if not required.issubset(index) or not (
                "uts" in index or "date" in index
            ):
                raise ListenImportError("Invalid Last.fm CSV header")

            def cell(row: list[str], name: str) -> str:
                position = index.get(name)
                if position is None or position >= len(row):
                    return ""
                return row[position].strip()

            def first_cell(row: list[str], *keys: str) -> str:
                for key in keys:
                    if key in index:
                        value = cell(row, key)
                        if value:
                            return value
                return ""

            try:
                for row in reader:
                    if not row or not any(item.strip() for item in row):
                        continue
                    artist = cell(row, "artist")
                    album = cell(row, "album")
                    track = cell(row, "track")
                    if not artist or not track:
                        state.skip()
                        continue
                    try:
                        if "uts" in index:
                            listened_at = _parse_uts(cell(row, "uts"))
                        else:
                            listened_at = _parse_lastfm_date(cell(row, "date"))
                        listen = _csv_listen_input(
                            user_id=state.user_id,
                            artist=artist,
                            album=album,
                            track=track,
                            listened_at=listened_at,
                            recording_mbid=first_cell(
                                row, "track_mbid", "recording_mbid", "mbid"
                            )
                            or None,
                            release_mbid=first_cell(
                                row, "album_mbid", "release_mbid"
                            )
                            or None,
                            artist_mbids=_mbid_list(
                                first_cell(row, "artist_mbids", "artist_mbid")
                            ),
                            isrc=first_cell(row, "isrc") or None,
                        )
                    except (ValueError, TypeError, OverflowError):
                        state.skip()
                        continue
                    state.record(listen)
            except csv.Error as exc:
                raise ListenImportError("Invalid Last.fm CSV") from exc
            return

        def process_row(row: list[str]) -> None:
            if not row or not any(item.strip() for item in row):
                return
            if len(row) < 4:
                state.skip()
                return
            artist = row[0].strip()
            album = row[1].strip()
            track = row[2].strip()
            raw_date = row[3].strip()
            if not artist or not track:
                state.skip()
                return
            try:
                listened_at = _parse_lastfm_date(raw_date)
                listen = _csv_listen_input(
                    user_id=state.user_id,
                    artist=artist,
                    album=album,
                    track=track,
                    listened_at=listened_at,
                    recording_mbid=None,
                    release_mbid=None,
                    artist_mbids=[],
                    isrc=None,
                )
            except (ValueError, TypeError, OverflowError):
                state.skip()
                return
            state.record(listen)

        process_row(first)
        try:
            for row in reader:
                process_row(row)
        except csv.Error as exc:
            raise ListenImportError("Invalid Last.fm CSV") from exc


def import_file(
    db: Session,
    path: str | Path,
    user_id: int,
    format: str,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, int]:
    """Import a ListenBrainz export or Last.fm CSV into listens for one user."""
    if format not in IMPORT_FORMATS:
        raise ListenImportError(f"Unsupported import format: {format!r}")
    source_path = Path(path)
    if not source_path.is_file():
        raise ListenImportError("Import file not found")
    max_id = db.scalar(select(func.max(Listen.id))) or 0
    state = _ImportState(
        db=db,
        user_id=user_id,
        max_id=int(max_id),
        checkpoint=checkpoint,
        format=format,
    )
    if format == "listenbrainz_zip":
        if zipfile.is_zipfile(source_path):
            _import_lb_zip(source_path, state)
        elif source_path.suffix.lower() in (".json", ".jsonl"):
            _import_lb_single(source_path, state)
        else:
            raise ListenImportError("Invalid ListenBrainz export")
    else:
        _import_lastfm_csv(source_path, state)
    db.flush()
    return state.as_dict()


__all__ = [
    "CHECKPOINT_EVERY",
    "IMPORT_FORMATS",
    "MAX_JSONL_LINE_BYTES",
    "MAX_SINGLE_JSON_BYTES",
    "MAX_ZIP_MEMBERS",
    "MAX_ZIP_MEMBER_UNCOMPRESSED",
    "MAX_ZIP_TOTAL_UNCOMPRESSED",
    "ListenImportError",
    "import_file",
]
