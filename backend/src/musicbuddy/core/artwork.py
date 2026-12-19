"""Local album artwork detection, URL resolution and loading helpers."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
from collections import OrderedDict
from collections.abc import Iterable
from pathlib import Path
from threading import Lock
from typing import Any

from sqlalchemy.orm import object_session

from musicbuddy.core.album_lock import album_dir_for
from musicbuddy.db.music import Album

logger = logging.getLogger(__name__)

MAX_ARTWORK_BYTES = 10 * 1024 * 1024
MAX_EMBEDDED_CACHE_BYTES = 64 * 1024 * 1024
_MAX_FLAC_METADATA_BYTES = 16 * 1024 * 1024
_MAX_MP3_TAG_BYTES = 16 * 1024 * 1024
_MAX_MP4_ATOM_BYTES = 32 * 1024 * 1024
_MAX_MIME_BYTES = 64
_MAX_DESCRIPTION_BYTES = 1024
_EMBEDDED_CACHE_SIZE = 128
_COVER_STEMS = ("cover", "folder", "front", "album")
_COVER_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
_EMBEDDED_CACHE: OrderedDict[tuple[int, str], tuple[bytes, str] | None] = OrderedDict()
_EMBEDDED_CACHE_LOCK = Lock()


def local_art_hash(local_art: dict[str, Any]) -> str:
    """Return a short stable hash of local artwork metadata."""
    payload = json.dumps(local_art, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _sidecar_priority(name: str) -> int | None:
    stem, extension = os.path.splitext(name.lower())
    if stem not in _COVER_STEMS or extension not in _COVER_EXTENSIONS:
        return None
    return _COVER_STEMS.index(stem) * len(_COVER_EXTENSIONS) + _COVER_EXTENSIONS.index(
        extension
    )


def order_sidecar_names(names: Iterable[str]) -> list[str]:
    """Return matching cover filenames in cover-file preference order."""
    matched: list[tuple[int, str]] = []
    for name in names:
        priority = _sidecar_priority(name)
        if priority is not None:
            matched.append((priority, name))
    matched.sort(key=lambda item: (item[0], item[1]))
    return [name for _priority, name in matched]


def scan_sidecar_names(directory: Path) -> list[str]:
    """Scan one directory and return matching cover filenames in priority order."""
    names: list[str] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    if entry.is_file():
                        names.append(entry.name)
                except OSError:
                    continue
    except OSError:
        return []
    return order_sidecar_names(names)


def _open_inside(path: Path, root: Path | None) -> tuple[int, os.stat_result] | None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(path, flags)
    except (OSError, ValueError):
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            return None
        proc_dir = "/proc/self/fd"
        proc_path = f"{proc_dir}/{fd}"
        if not os.path.isdir(proc_dir) or not os.path.exists(proc_path):
            os.close(fd)
            return None
        real = os.path.realpath(proc_path)
        if not os.path.isabs(real):
            os.close(fd)
            return None
        if root is not None:
            root_real = os.path.realpath(root)
            if not Path(real).is_relative_to(Path(root_real)):
                os.close(fd)
                return None
        return fd, info
    except (OSError, ValueError):
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def _pread_exact(
    fd: int, offset: int, length: int, file_size: int
) -> bytes | None:
    if (
        offset < 0
        or length < 0
        or offset > file_size
        or length > file_size - offset
    ):
        return None
    if length == 0:
        return b""
    chunks: list[bytes] = []
    remaining = length
    position = offset
    while remaining > 0:
        try:
            chunk = os.pread(fd, remaining, position)
        except (OSError, OverflowError, ValueError):
            return None
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
        position += len(chunk)
    return b"".join(chunks)


def _pread_uint(
    fd: int, offset: int, length: int, file_size: int
) -> int | None:
    raw = _pread_exact(fd, offset, length, file_size)
    if raw is None:
        return None
    return int.from_bytes(raw, "big", signed=False)


def _decode_synchsafe(raw: bytes) -> int | None:
    if len(raw) != 4 or any(byte & 0x80 for byte in raw):
        return None
    return (
        ((raw[0] & 0x7F) << 21)
        | ((raw[1] & 0x7F) << 14)
        | ((raw[2] & 0x7F) << 7)
        | (raw[3] & 0x7F)
    )


def _parse_flac_picture_block(
    fd: int, start: int, end: int, file_size: int
) -> tuple[int, bytes] | None:
    position = start

    def take_uint() -> int | None:
        nonlocal position
        if position > end - 4:
            return None
        value = _pread_uint(fd, position, 4, file_size)
        if value is None:
            return None
        position += 4
        return value

    picture_type = take_uint()
    if picture_type is None:
        return None
    mime_length = take_uint()
    if mime_length is None or mime_length > end - position:
        return None
    position += mime_length
    description_length = take_uint()
    if description_length is None or description_length > end - position:
        return None
    position += description_length
    for _field in range(4):
        if take_uint() is None:
            return None
    data_length = take_uint()
    if data_length is None:
        return None
    if data_length > MAX_ARTWORK_BYTES or data_length > end - position:
        return None
    data = _pread_exact(fd, position, data_length, file_size)
    if data is None:
        return None
    return picture_type, data


def _flac_picture(fd: int, file_size: int) -> bytes | None:
    if _pread_exact(fd, 0, 4, file_size) != b"fLaC":
        return None
    offset = 4
    total = 4
    first_picture: bytes | None = None
    front_picture: bytes | None = None
    while True:
        header = _pread_exact(fd, offset, 4, file_size)
        if header is None:
            return None
        last = bool(header[0] & 0x80)
        block_type = header[0] & 0x7F
        length = int.from_bytes(header[1:4], "big", signed=False)
        block_start = offset + 4
        block_end = block_start + length
        total += 4 + length
        if total > _MAX_FLAC_METADATA_BYTES or block_end > file_size:
            return None
        if block_type == 6:
            parsed = _parse_flac_picture_block(fd, block_start, block_end, file_size)
            if parsed is None:
                return None
            picture_type, data = parsed
            if data:
                if picture_type == 3:
                    front_picture = data
                elif first_picture is None:
                    first_picture = data
        offset = block_end
        if last:
            return front_picture or first_picture


def _parse_apic_frame(
    fd: int, start: int, end: int, file_size: int
) -> tuple[int, bytes] | None:
    if start >= end:
        return None
    encoding_raw = _pread_exact(fd, start, 1, file_size)
    if encoding_raw is None:
        return None
    encoding = encoding_raw[0]
    if encoding not in (0, 1, 2, 3):
        return None
    position = start + 1
    remaining = end - position
    if remaining <= 0:
        return None
    mime = _pread_exact(
        fd, position, min(_MAX_MIME_BYTES + 1, remaining), file_size
    )
    if mime is None:
        return None
    mime_end = mime.find(b"\0")
    if mime_end < 0 or mime_end > _MAX_MIME_BYTES:
        return None
    position += mime_end + 1
    if position >= end:
        return None
    type_raw = _pread_exact(fd, position, 1, file_size)
    if type_raw is None:
        return None
    picture_type = type_raw[0]
    position += 1
    remaining = end - position
    if remaining <= 0:
        return None
    description = _pread_exact(
        fd,
        position,
        min(_MAX_DESCRIPTION_BYTES + 2, remaining),
        file_size,
    )
    if description is None:
        return None
    if encoding in (0, 3):
        terminator = description.find(b"\0")
        if terminator < 0 or terminator > _MAX_DESCRIPTION_BYTES:
            return None
        description_length = terminator + 1
    else:
        description_length = 0
        found = False
        index = 0
        while index + 1 < len(description):
            if description[index] == 0 and description[index + 1] == 0:
                if index > _MAX_DESCRIPTION_BYTES:
                    return None
                description_length = index + 2
                found = True
                break
            index += 2
        if not found:
            return None
    position += description_length
    if position > end:
        return None
    data_length = end - position
    if data_length <= 0 or data_length > MAX_ARTWORK_BYTES:
        return None
    data = _pread_exact(fd, position, data_length, file_size)
    if data is None:
        return None
    return picture_type, data


def _mp3_picture(fd: int, file_size: int) -> bytes | None:
    header = _pread_exact(fd, 0, 10, file_size)
    if header is None or header[:3] != b"ID3":
        return None
    major = header[3]
    if major not in (3, 4):
        return None
    flags = header[5]
    if flags & 0x80:
        return None
    tag_size = _decode_synchsafe(header[6:10])
    if tag_size is None or tag_size > _MAX_MP3_TAG_BYTES:
        return None
    tag_start = 10
    tag_end = tag_start + tag_size
    if tag_end > file_size:
        return None
    position = tag_start
    if flags & 0x40:
        if tag_end - position < 4:
            return None
        if major == 3:
            ext_size = _pread_uint(fd, position, 4, file_size)
            if ext_size is None or ext_size > tag_end - (position + 4):
                return None
            position += 4 + ext_size
        else:
            ext_raw = _pread_exact(fd, position, 4, file_size)
            if ext_raw is None:
                return None
            ext_size = _decode_synchsafe(ext_raw)
            if ext_size is None or ext_size < 4 or ext_size > tag_end - position:
                return None
            position += ext_size
    first_picture: bytes | None = None
    while position + 10 <= tag_end:
        frame_header = _pread_exact(fd, position, 10, file_size)
        if frame_header is None:
            return None
        frame_id = frame_header[:4]
        if frame_id == b"\0\0\0\0":
            break
        frame_size: int
        if major == 3:
            frame_size = int.from_bytes(frame_header[4:8], "big", signed=False)
        else:
            decoded_size = _decode_synchsafe(frame_header[4:8])
            if decoded_size is None:
                return None
            frame_size = decoded_size
        body_start = position + 10
        if frame_size > tag_end - body_start:
            return None
        body_end = body_start + frame_size
        position = body_end
        if frame_id != b"APIC":
            continue
        format_flags = frame_header[9]
        if major == 3:
            if format_flags & (0x80 | 0x40):
                continue
            if format_flags & 0x20:
                body_start += 1
        else:
            if format_flags & (0x08 | 0x04 | 0x02):
                continue
            if format_flags & 0x40:
                body_start += 1
            if format_flags & 0x01:
                body_start += 4
        if body_start > body_end:
            continue
        parsed = _parse_apic_frame(fd, body_start, body_end, file_size)
        if parsed is None:
            continue
        picture_type, data = parsed
        if not data:
            continue
        if picture_type == 3:
            return data
        if first_picture is None:
            first_picture = data
    return first_picture


def _mp4_atom(
    fd: int,
    offset: int,
    parent_end: int,
    file_size: int,
    *,
    max_size: int | None = None,
) -> tuple[bytes, int, int] | None:
    if (
        file_size < 0
        or offset < 0
        or parent_end < offset
        or parent_end > file_size
        or parent_end - offset < 8
    ):
        return None
    header = _pread_exact(fd, offset, 8, file_size)
    if header is None:
        return None
    size = int.from_bytes(header[:4], "big", signed=False)
    box_type = header[4:8]
    header_size = 8
    if size == 1:
        if parent_end - offset < 16:
            return None
        extended = _pread_exact(fd, offset + 8, 8, file_size)
        if extended is None:
            return None
        size = int.from_bytes(extended, "big", signed=False)
        header_size = 16
    elif size == 0:
        size = parent_end - offset
    if size < header_size or size > parent_end - offset:
        return None
    if max_size is not None and size > max_size:
        return None
    return box_type, offset + header_size, offset + size


def _mp4_child(
    fd: int,
    start: int,
    end: int,
    box_type: bytes,
    file_size: int,
) -> tuple[int, int] | None:
    if file_size < 0 or start < 0 or end < start or end > file_size:
        return None
    offset = start
    while offset < end:
        parsed = _mp4_atom(
            fd,
            offset,
            end,
            file_size,
            max_size=_MAX_MP4_ATOM_BYTES,
        )
        if parsed is None:
            return None
        current_type, data_start, atom_end = parsed
        if current_type == box_type:
            return data_start, atom_end
        offset = atom_end
    return None


def _mp4_picture(fd: int, file_size: int) -> bytes | None:
    offset = 0
    while offset < file_size:
        atom_start = offset
        parsed = _mp4_atom(fd, offset, file_size, file_size)
        if parsed is None:
            return None
        box_type, data_start, atom_end = parsed
        offset = atom_end
        if box_type != b"moov":
            continue
        if atom_end - atom_start > _MAX_MP4_ATOM_BYTES:
            return None
        udta = _mp4_child(fd, data_start, atom_end, b"udta", file_size)
        if udta is None:
            return None
        meta = _mp4_child(fd, udta[0], udta[1], b"meta", file_size)
        if meta is None:
            return None
        meta_start = meta[0] + 4
        if meta_start > meta[1]:
            return None
        ilst = _mp4_child(fd, meta_start, meta[1], b"ilst", file_size)
        if ilst is None:
            return None
        covr = _mp4_child(fd, ilst[0], ilst[1], b"covr", file_size)
        if covr is None:
            return None
        child_offset = covr[0]
        while child_offset < covr[1]:
            data_atom = _mp4_atom(
                fd,
                child_offset,
                covr[1],
                file_size,
                max_size=_MAX_MP4_ATOM_BYTES,
            )
            if data_atom is None:
                return None
            child_type, payload_start, child_end = data_atom
            child_offset = child_end
            if child_type != b"data":
                continue
            payload_length = child_end - payload_start
            if payload_length <= 8:
                continue
            data_length = payload_length - 8
            if data_length > MAX_ARTWORK_BYTES:
                continue
            data = _pread_exact(fd, payload_start + 8, data_length, file_size)
            if data:
                return data
        return None
    return None


def _embedded_picture(fd: int, suffix: str, file_size: int) -> bytes | None:
    try:
        if suffix == ".flac":
            return _flac_picture(fd, file_size)
        if suffix == ".mp3":
            return _mp3_picture(fd, file_size)
        if suffix in (".m4a", ".mp4"):
            return _mp4_picture(fd, file_size)
        return None
    except Exception:
        logger.debug("Could not parse embedded artwork", exc_info=True)
        return None


def _sniff_content_type(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


def _read_sidecar_bytes(
    directory: Path, name: str, root: Path | None
) -> tuple[bytes, str, os.stat_result] | None:
    opened = _open_inside(directory / name, root)
    if opened is None:
        return None
    fd, info = opened
    if info.st_size > MAX_ARTWORK_BYTES:
        os.close(fd)
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(MAX_ARTWORK_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_ARTWORK_BYTES:
        return None
    content_type = _sniff_content_type(data)
    if content_type is None:
        return None
    return data, content_type, info


def _load_embedded_path(
    path: Path, root: Path | None
) -> tuple[bytes, str, os.stat_result] | None:
    opened = _open_inside(path, root)
    if opened is None:
        return None
    fd, info = opened
    try:
        picture = _embedded_picture(fd, path.suffix.lower(), int(info.st_size))
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if picture is None or len(picture) > MAX_ARTWORK_BYTES:
        return None
    content_type = _sniff_content_type(picture)
    if content_type is None:
        return None
    return picture, content_type, info


def detect_local_art(
    album_dir: Path,
    audio_files: list[Path],
    *,
    library_root: Path | None = None,
    sidecar_names: list[str] | None = None,
    allow_sidecar: bool = True,
) -> dict[str, Any] | None:
    """Detect an existing cover file or embedded picture for an album."""
    root_resolved = library_root.resolve() if library_root is not None else None
    sidecar_root = root_resolved
    if sidecar_root is None:
        try:
            sidecar_root = album_dir.resolve()
        except OSError:
            sidecar_root = album_dir
    if allow_sidecar:
        names = (
            sidecar_names
            if sidecar_names is not None
            else scan_sidecar_names(album_dir)
        )
        for name in order_sidecar_names(names):
            if not name or "/" in name or "\\" in name:
                continue
            read = _read_sidecar_bytes(album_dir, name, sidecar_root)
            if read is None:
                continue
            _data, _content_type, info = read
            return {
                "source": "file",
                "name": name,
                "mtime": int(info.st_mtime),
                "size": int(info.st_size),
            }

    for audio in audio_files[:3]:
        candidate = audio
        if not candidate.is_absolute():
            options = [album_dir / candidate]
            if root_resolved is not None:
                options.append(root_resolved / candidate)
            candidate = next(
                (option for option in options if option.is_file()), options[0]
            )
        extracted = _load_embedded_path(candidate, root_resolved)
        if extracted is None:
            continue
        _picture, _content_type, info = extracted
        if root_resolved is not None:
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(root_resolved):
                continue
            relative_text = resolved.relative_to(root_resolved).as_posix()
        else:
            relative_text = str(audio)
        return {
            "source": "embedded",
            "file": relative_text,
            "mtime": int(info.st_mtime),
        }
    return None


def album_cover_url(album: Album) -> str | None:
    """Return the library cover route when local artwork exists, else remote cover."""
    extra = album.extra if isinstance(album.extra, dict) else {}
    local_art = extra.get("local_art")
    if isinstance(local_art, dict) and local_art:
        version = local_art_hash(local_art)
        return f"/api/library/albums/{album.id}/cover?v={version}"
    return album.cover


def _safe_relative_name(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if value.startswith("/") or "\\" in value or "\x00" in value:
        return None
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return "/".join(parts)


def _album_relative_dir(album: Album) -> str | None:
    session = object_session(album)
    if session is None or album.id is None:
        return None
    return album_dir_for(session, int(album.id))


def _embedded_cache_bytes() -> int:
    return sum(
        len(value[0])
        for value in _EMBEDDED_CACHE.values()
        if value is not None
    )


def _cache_embedded(key: tuple[int, str], value: tuple[bytes, str] | None) -> None:
    with _EMBEDDED_CACHE_LOCK:
        _EMBEDDED_CACHE[key] = value
        _EMBEDDED_CACHE.move_to_end(key)
        while (
            len(_EMBEDDED_CACHE) > _EMBEDDED_CACHE_SIZE
            or _embedded_cache_bytes() > MAX_EMBEDDED_CACHE_BYTES
        ):
            _EMBEDDED_CACHE.popitem(last=False)


def load_local_art(
    library_root: Path,
    album: Album,
    local_art: dict[str, Any],
) -> tuple[bytes, str] | None:
    """Load local artwork bytes and content type from inside the library."""
    if not isinstance(local_art, dict):
        return None
    try:
        root = Path(library_root).resolve()
    except OSError:
        return None
    source = local_art.get("source")
    if source == "file":
        raw_name = _safe_relative_name(local_art.get("name"))
        if raw_name is None:
            return None
        album_relative = _album_relative_dir(album)
        if album_relative is None:
            return None
        try:
            album_dir = (root / album_relative).resolve()
        except OSError:
            return None
        if not album_dir.is_relative_to(root):
            return None
        read = _read_sidecar_bytes(album_dir, raw_name, root)
        if read is None:
            return None
        data, content_type, _info = read
        return data, content_type

    if source == "embedded":
        raw_file = _safe_relative_name(local_art.get("file"))
        if raw_file is None:
            return None
        key = (int(album.id or 0), local_art_hash(local_art))
        with _EMBEDDED_CACHE_LOCK:
            if key in _EMBEDDED_CACHE:
                cached = _EMBEDDED_CACHE[key]
                _EMBEDDED_CACHE.move_to_end(key)
                return cached
        loaded = _load_embedded_path(root / raw_file, root)
        result: tuple[bytes, str] | None = None
        if loaded is not None:
            picture, content_type, _info = loaded
            result = (picture, content_type)
        _cache_embedded(key, result)
        return result
    return None


__all__ = [
    "MAX_ARTWORK_BYTES",
    "MAX_EMBEDDED_CACHE_BYTES",
    "album_cover_url",
    "detect_local_art",
    "load_local_art",
    "local_art_hash",
    "order_sidecar_names",
    "scan_sidecar_names",
]
