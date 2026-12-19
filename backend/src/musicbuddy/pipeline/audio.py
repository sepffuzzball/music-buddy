"""Lossless audio processing, tagging and atomic library placement (LIB-07)."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import logging
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mutagen.flac import FLAC, Picture

from musicbuddy.core import recycle
from musicbuddy.core.fsutil import fsync_directory

logger = logging.getLogger(__name__)

LOSSLESS_CODECS = frozenset({"flac", "alac"})
DEFAULT_TOOL_TIMEOUT = 600.0
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_RENAME_EXCHANGE = 2
_UNSUPPORTED_RENAME_ERRNOS = frozenset(
    {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}
)
_CHMOD_TOLERATED_ERRNOS = frozenset(
    {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP}
)
_OP_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
_REPLACE_MARKER_NAME = ".mb-replace-op"


class AudioProcessingError(RuntimeError):
    """Raised when tooling fails or audio fails a lossless verification check."""


class ReplaceRecoveryConflict(RuntimeError):
    """Raised when an interrupted album replacement cannot be recovered safely."""


def _absolute(path: Path) -> Path:
    return path if path.is_absolute() else path.absolute()


def _minimal_env() -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", os.defpath)}


def _run_tool(
    args: list[str],
    cwd: Path | None = None,
    timeout: float = DEFAULT_TOOL_TIMEOUT,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_minimal_env(),
            cwd=None if cwd is None else str(cwd),
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise AudioProcessingError(f"Required tool not found: {args[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise AudioProcessingError(f"{args[0]} timed out after {timeout:g} s") from exc
    except OSError as exc:
        raise AudioProcessingError(f"Failed to run {args[0]}: {exc}") from exc


def _input_demuxer(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            header = handle.read(12)
    except OSError as exc:
        raise AudioProcessingError(f"Could not read audio file {path.name}: {exc}") from exc
    if header.startswith(b"fLaC"):
        return "flac"
    if len(header) >= 8 and header[4:8] == b"ftyp":
        return "mov"
    raise AudioProcessingError(f"Unrecognized audio container: {path.name}")


def _probe_audio(path: Path) -> tuple[str, int]:
    path = _absolute(path)
    demuxer = _input_demuxer(path)
    result = _run_tool(
        [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-f",
            demuxer,
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_name,channels",
            "-of",
            "json",
            str(path),
        ],
        cwd=path.parent,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise AudioProcessingError(f"ffprobe failed for {path.name}: {detail}")
    try:
        payload = json.loads(result.stdout)
        streams = payload.get("streams", [])
        if not streams:
            raise ValueError("no audio streams")
        stream = streams[0]
        codec = str(stream["codec_name"]).strip().lower()
        channels = int(stream["channels"])
    except (ValueError, KeyError, TypeError) as exc:
        raise AudioProcessingError(f"Could not inspect audio stream in {path.name}") from exc
    return codec, channels


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            process.kill()
        except ProcessLookupError:
            pass


def _decoded_pcm_sha256(path: Path, timeout: float = DEFAULT_TOOL_TIMEOUT) -> str:
    path = _absolute(path)
    demuxer = _input_demuxer(path)
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file",
        "-f",
        demuxer,
        "-i",
        str(path),
        "-map",
        "0:a:0",
        "-f",
        "s32le",
        "-acodec",
        "pcm_s32le",
        "-",
    ]
    try:
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_minimal_env(),
            cwd=str(path.parent),
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        raise AudioProcessingError("Required tool not found: ffmpeg") from exc
    except OSError as exc:
        raise AudioProcessingError(f"Failed to run ffmpeg: {exc}") from exc
    stdout = process.stdout
    stderr = process.stderr
    assert stdout is not None and stderr is not None

    stderr_chunks: list[bytes] = []

    def _drain_stderr() -> None:
        while True:
            chunk = stderr.read(65536)
            if not chunk:
                break
            stderr_chunks.append(chunk)

    stderr_thread = threading.Thread(target=_drain_stderr, name="ffmpeg-stderr", daemon=True)
    stderr_thread.start()
    digest = hashlib.sha256()
    deadline = time.monotonic() + timeout
    selector = selectors.DefaultSelector()
    selector.register(stdout, selectors.EVENT_READ)
    returncode: int | None = None
    timed_out = False
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            if not selector.select(remaining):
                timed_out = True
                break
            chunk = os.read(stdout.fileno(), 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        if not timed_out:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
            else:
                try:
                    returncode = process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    timed_out = True
        if timed_out:
            _kill_process_group(process)
            process.wait()
            raise AudioProcessingError(
                f"ffmpeg decode timed out after {timeout:g} s for {path.name}"
            )
    except BaseException:
        if process.poll() is None:
            _kill_process_group(process)
        try:
            process.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass
        raise
    finally:
        selector.close()
        stdout.close()
        stderr_thread.join(timeout=5.0)
        if not stderr_thread.is_alive():
            stderr.close()

    assert returncode is not None
    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    if returncode != 0:
        detail = stderr_text.strip() or f"exit {returncode}"
        raise AudioProcessingError(f"ffmpeg decode failed for {path.name}: {detail}")
    return digest.hexdigest()


def _require_metadata_text(metadata: dict[str, Any], field: str) -> str:
    value = metadata.get(field)
    if value is None:
        raise ValueError(f"Missing required metadata field: {field}")
    text = str(value).strip()
    if not text:
        raise ValueError(f"Empty metadata field: {field}")
    return text


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def _tag_values(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item is not None and str(item).strip()]
    if value is None:
        return []
    text = str(value).strip()
    return [text] if text else []


def _cover_mime(cover: bytes) -> tuple[str, str]:
    if cover.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "cover.png"
    if cover.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "cover.jpg"
    return "image/jpeg", "cover.jpg"


def _write_tags(path: Path, metadata: dict[str, Any], cover: bytes | None) -> None:
    albumartist = _require_metadata_text(metadata, "albumartist")
    album = _require_metadata_text(metadata, "album")
    title = _require_metadata_text(metadata, "title")
    compilation = _truthy(metadata.get("compilation", False))

    audio = FLAC(str(path))  # type: ignore[no-untyped-call]
    audio.clear()  # type: ignore[no-untyped-call]
    audio.clear_pictures()  # type: ignore[no-untyped-call]

    audio["TITLE"] = title
    audio["ALBUM"] = album
    audio["ALBUMARTIST"] = "Various Artists" if compilation else albumartist

    artists = _tag_values(metadata.get("artists"))
    if not artists:
        artists = _tag_values(metadata.get("artist")) or [albumartist]
    audio["ARTISTS"] = artists
    primary_artist = metadata.get("artist")
    if primary_artist is not None and str(primary_artist).strip():
        audio["ARTIST"] = str(primary_artist).strip()
    else:
        audio["ARTIST"] = artists[0]

    year = metadata.get("year")
    if year is not None and str(year).strip():
        audio["DATE"] = str(year).strip()
    for field, tag in (
        ("track", "TRACKNUMBER"),
        ("disc", "DISCNUMBER"),
        ("discs", "DISCTOTAL"),
    ):
        value = metadata.get(field)
        if value is not None and str(value).strip():
            audio[tag] = str(value).strip()

    for field, tag in (
        ("isrc", "ISRC"),
        ("barcode", "BARCODE"),
        ("label", "LABEL"),
        ("tidal_track_id", "TIDAL_TRACK_ID"),
        ("tidal_album_id", "TIDAL_ALBUM_ID"),
    ):
        value = metadata.get(field)
        if value is not None and str(value).strip():
            audio[tag] = str(value).strip()

    if "explicit" in metadata:
        audio["EXPLICIT"] = "1" if _truthy(metadata["explicit"]) else "0"
    if "compilation" in metadata or compilation:
        audio["COMPILATION"] = "1" if compilation else "0"

    for key, value in metadata.items():
        if key.lower().startswith("musicbrainz_") and value is not None:
            values = _tag_values(value)
            if values:
                audio[key.upper()] = values

    if cover:
        mime, _ = _cover_mime(cover)
        picture = Picture()  # type: ignore[no-untyped-call]
        picture.type = 3  # Front cover.
        picture.mime = mime
        picture.data = cover
        audio.add_picture(picture)  # type: ignore[no-untyped-call]

    audio.save()


def patch_flac_tags(
    path: Path,
    set_tags: dict[str, list[str]],
    remove_tags: list[str] = [],  # noqa: B006 - matches the public patch signature
    picture: bytes | None = None,
    picture_type: int = 3,
) -> None:
    """Patch selected Vorbis comments and optionally one picture in a FLAC file.

    All other comments (such as ReplayGain and custom tags) and all pictures
    whose type differs from ``picture_type`` are preserved untouched.
    """
    audio = FLAC(str(Path(path)))  # type: ignore[no-untyped-call]

    for key in remove_tags:
        folded = str(key).casefold()
        for existing in list(audio.keys()):
            if str(existing).casefold() == folded:
                del audio[existing]  # type: ignore[no-untyped-call]

    for key, values in set_tags.items():
        tag = str(key).upper()
        cleaned = [str(value) for value in values if value is not None]
        for existing in list(audio.keys()):
            if str(existing).casefold() == tag.casefold():
                del audio[existing]  # type: ignore[no-untyped-call]
        if cleaned:
            audio[tag] = cleaned

    if picture is not None:
        existing_pictures = list(audio.pictures)
        audio.clear_pictures()  # type: ignore[no-untyped-call]
        for existing_picture in existing_pictures:
            if existing_picture.type != picture_type:
                audio.add_picture(existing_picture)  # type: ignore[no-untyped-call]
        new_picture = Picture()  # type: ignore[no-untyped-call]
        new_picture.type = picture_type
        mime, _ = _cover_mime(picture)
        new_picture.mime = mime
        new_picture.data = picture
        audio.add_picture(new_picture)  # type: ignore[no-untyped-call]

    audio.save()


def _set_fd_mode(fd: int, mode: int, label: Path) -> None:
    try:
        os.fchmod(fd, mode)
    except OSError as exc:
        if exc.errno not in _CHMOD_TOLERATED_ERRNOS:
            raise
        logger.warning(
            "could not set permissions on %s; the filesystem manages them",
            label,
        )


def _write_cover_file(target: Path, cover: bytes) -> None:
    _, name = _cover_mime(cover)
    cover_path = target.parent / name
    temp_cover = target.parent / f".{name}.{uuid.uuid4().hex}.tmp"
    try:
        try:
            cover_mode = stat.S_IMODE(os.stat(cover_path).st_mode)
        except FileNotFoundError:
            cover_mode = 0o644
        fd = os.open(temp_cover, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            _set_fd_mode(fd, cover_mode, temp_cover)
            offset = 0
            while offset < len(cover):
                written = os.write(fd, cover[offset:])
                if written <= 0:
                    raise OSError(errno.EIO, "Short write while writing cover")
                offset += written
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp_cover, cover_path)
    finally:
        if temp_cover.exists():
            temp_cover.unlink()


def process_track(
    source: Path,
    target: Path,
    metadata: dict[str, Any],
    cover: bytes | None = None,
) -> None:
    """Verify lossless audio, remux to FLAC, tag it, and atomically place it."""
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be a mapping")
    _require_metadata_text(metadata, "albumartist")
    _require_metadata_text(metadata, "album")
    _require_metadata_text(metadata, "title")

    source = Path(source)
    target = Path(target)
    if not source.is_file():
        raise AudioProcessingError(f"Source file does not exist: {source}")

    source = _absolute(source)
    target = _absolute(target)
    demuxer = _input_demuxer(source)
    codec, channels = _probe_audio(source)
    if codec not in LOSSLESS_CODECS:
        raise AudioProcessingError(f"Unsupported lossy or unknown codec: {codec}")
    if channels != 2:
        raise AudioProcessingError(f"Expected stereo audio, got {channels} channel(s)")

    source_hash = _decoded_pcm_sha256(source)

    parent_existed = target.parent.exists()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        temp_mode = stat.S_IMODE(os.stat(target).st_mode)
    except FileNotFoundError:
        temp_mode = 0o644
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".flac.tmp", dir=str(target.parent)
    )
    temp_path = _absolute(Path(temp_name))
    try:
        try:
            _set_fd_mode(fd, temp_mode, temp_path)
        finally:
            os.close(fd)
        encode_args = ["-c:a", "copy"] if codec == "flac" else ["-c:a", "flac"]
        if codec == "alac":
            encode_args += ["-compression_level", "8"]
        result = _run_tool(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-protocol_whitelist",
                "file",
                "-f",
                demuxer,
                "-i",
                str(source),
                "-map",
                "0:a:0",
                "-vn",
                "-map_metadata",
                "-1",
                *encode_args,
                "-f",
                "flac",
                str(temp_path),
            ],
            cwd=source.parent,
        )
        if result.returncode != 0:
            detail = result.stderr.strip() or f"exit {result.returncode}"
            raise AudioProcessingError(f"ffmpeg remux failed: {detail}")

        checked = _run_tool(["flac", "-t", "-s", str(temp_path)], cwd=temp_path.parent)
        if checked.returncode != 0:
            detail = (checked.stderr or checked.stdout).strip() or f"exit {checked.returncode}"
            raise AudioProcessingError(f"flac -t failed: {detail}")

        temp_hash = _decoded_pcm_sha256(temp_path)
        if temp_hash != source_hash:
            raise AudioProcessingError("Decoded audio hash mismatch after lossless remux")

        _write_tags(temp_path, metadata, cover)
        os.replace(temp_path, target)
    except BaseException:
        if temp_path.exists():
            temp_path.unlink()
        if not parent_existed:
            try:
                target.parent.rmdir()
            except OSError:
                pass
        raise

    if cover:
        _write_cover_file(target, cover)


def verify_flac(path: Path) -> bool:
    """Return True when path passes flac integrity and is stereo-or-more FLAC."""
    path = Path(path)
    if not path.is_file():
        return False
    path = _absolute(path)
    try:
        if _input_demuxer(path) != "flac":
            return False
        checked = _run_tool(["flac", "-t", "-s", str(path)], cwd=path.parent)
        if checked.returncode != 0:
            return False
        codec, channels = _probe_audio(path)
    except AudioProcessingError:
        return False
    return codec == "flac" and channels >= 2


def _run_rsgain(staged: Path) -> None:
    executable = shutil.which("rsgain")
    if executable is None:
        return
    staged = _absolute(staged)
    result = _run_tool([executable, "easy", str(staged)], cwd=staged.parent)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
        raise AudioProcessingError(f"rsgain failed: {detail}")


def copy_tree_data(
    source: Path,
    destination: Path,
    *,
    ignore: Callable[[str, list[str]], set[str]] | None = None,
) -> None:
    """Copy a directory tree's file contents without copying any metadata."""
    source = Path(source)
    destination = Path(destination)
    if source.is_symlink():
        raise ValueError(f"Symlinks are not supported in album tree: {source}")
    if not source.exists():
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(source))
    if not source.is_dir():
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(source))

    def raise_walk_error(error: OSError) -> None:
        raise error

    destination.mkdir(parents=True, exist_ok=True)
    for current, dirs, files in os.walk(
        source,
        topdown=True,
        onerror=raise_walk_error,
        followlinks=False,
    ):
        current_path = Path(current)
        relative = current_path.relative_to(source)
        target_dir = destination if relative == Path(".") else destination / relative
        target_dir.mkdir(parents=True, exist_ok=True)
        names = [*dirs, *files]
        ignored = ignore(str(current_path), names) if ignore is not None else set()
        if ignored:
            dirs[:] = [name for name in dirs if name not in ignored]
            files = [name for name in files if name not in ignored]
        for dirname in dirs:
            child = current_path / dirname
            if child.is_symlink():
                raise ValueError(f"Symlinks are not supported in album tree: {child}")
            (target_dir / dirname).mkdir(exist_ok=True)
        for filename in files:
            child = current_path / filename
            if child.is_symlink():
                raise ValueError(f"Symlinks are not supported in album tree: {child}")
            shutil.copyfile(child, target_dir / filename)


def _chmod_tree(root: Path) -> None:
    warned = False

    def set_mode(path: Path, mode: int) -> None:
        nonlocal warned
        try:
            os.chmod(path, mode)
        except OSError as exc:
            if exc.errno not in _CHMOD_TOLERATED_ERRNOS:
                raise
            if not warned:
                logger.warning(
                    "could not set permissions on %s; the filesystem manages them",
                    root,
                )
                warned = True

    set_mode(root, 0o755)
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        if current_path != root:
            set_mode(current_path, 0o755)
        for dirname in dirs:
            set_mode(current_path / dirname, 0o755)
        for filename in files:
            set_mode(current_path / filename, 0o644)


def _fsync_tree(root: Path) -> None:
    for current, _dirs, files in os.walk(root, topdown=False, followlinks=False):
        current_path = Path(current)
        for filename in files:
            file_path = current_path / filename
            fd = os.open(file_path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        fsync_directory(current_path)


def rename_noreplace_strict(source: Path, destination: Path) -> None:
    """Rename source to destination with renameat2 RENAME_NOREPLACE only."""
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError(
            errno.ENOSYS,
            "renameat2 is not available",
            str(source),
            None,
            str(destination),
        )
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    ctypes.set_errno(0)
    result = renameat2(
        _AT_FDCWD,
        os.fsencode(source),
        _AT_FDCWD,
        os.fsencode(destination),
        _RENAME_NOREPLACE,
    )
    if result == 0:
        return
    error = ctypes.get_errno()
    if error == errno.EEXIST:
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(destination))
    raise OSError(error, os.strerror(error), str(source), None, str(destination))


def _rename_noreplace(source: Path, destination: Path) -> None:
    """Rename source to destination without overwriting an existing path.

    Callers hold the album lock, so the check-then-rename fallback used when
    the filesystem does not support renameat2 RENAME_NOREPLACE is safe from
    concurrent publishers.
    """
    try:
        rename_noreplace_strict(source, destination)
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED_RENAME_ERRNOS:
            raise
    else:
        return
    if os.path.lexists(destination):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(destination))
    os.rename(source, destination)


def _rename_exchange(first: Path, second: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError(
            errno.ENOSYS,
            "renameat2 RENAME_EXCHANGE is not available",
            str(first),
            None,
            str(second),
        )
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    ctypes.set_errno(0)
    result = renameat2(
        _AT_FDCWD,
        os.fsencode(first),
        _AT_FDCWD,
        os.fsencode(second),
        _RENAME_EXCHANGE,
    )
    if result == 0:
        return
    error = ctypes.get_errno()
    detail = os.strerror(error)
    if error in _UNSUPPORTED_RENAME_ERRNOS:
        detail = f"renameat2 RENAME_EXCHANGE unsupported: {detail}"
    raise OSError(error, detail, str(first), None, str(second))


def _validate_op_id(op_id: str) -> None:
    assert isinstance(op_id, str) and _OP_ID_RE.fullmatch(op_id), (
        f"op_id must match [A-Za-z0-9_-]{{1,40}}: {op_id!r}"
    )


def _replace_aside_path(destination: Path, op_id: str) -> Path:
    _validate_op_id(op_id)
    digest = hashlib.sha1(os.fsencode(destination.name)).hexdigest()[:12]
    return destination.parent / f".mb-replace-{op_id}-{digest}"


def _replace_intent_path(destination: Path, op_id: str) -> Path:
    aside = _replace_aside_path(destination, op_id)
    return aside.with_name(aside.name + ".json")


def _write_intent_file(intent_path: Path, payload: dict[str, str]) -> None:
    data = json.dumps(payload, sort_keys=True).encode("utf-8")
    temp_path = intent_path.with_name(
        f".{intent_path.name}.{uuid.uuid4().hex}.tmp"
    )
    fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        try:
            _set_fd_mode(fd, 0o644, temp_path)
            offset = 0
            while offset < len(data):
                written = os.write(fd, data[offset:])
                if written <= 0:
                    raise OSError(errno.EIO, "Short write while writing replace intent")
                offset += written
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(temp_path, intent_path)
        fsync_directory(intent_path.parent)
    except BaseException:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass
        raise


def _write_replace_intent(destination: Path, op_id: str, state: str) -> None:
    _write_intent_file(
        _replace_intent_path(destination, op_id),
        {"op_id": op_id, "destination": destination.name, "state": state},
    )


def _write_replace_marker(album: Path, op_id: str) -> None:
    _validate_op_id(op_id)
    marker = album / _REPLACE_MARKER_NAME
    data = op_id.encode("utf-8")
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        _set_fd_mode(fd, 0o644, marker)
        offset = 0
        while offset < len(data):
            written = os.write(fd, data[offset:])
            if written <= 0:
                raise OSError(errno.EIO, "Short write while writing replace marker")
            offset += written
        os.fsync(fd)
    finally:
        os.close(fd)
    fsync_directory(album)


def _replace_marker_matches(destination: Path, op_id: str) -> bool:
    marker = destination / _REPLACE_MARKER_NAME
    try:
        info = os.lstat(marker)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    try:
        return marker.read_bytes() == op_id.encode("utf-8")
    except OSError:
        return False


def _remove_replace_marker(destination: Path) -> None:
    marker = destination / _REPLACE_MARKER_NAME
    try:
        os.unlink(marker)
    except FileNotFoundError:
        pass
    fsync_directory(destination)


def _delete_intent_file(intent_path: Path) -> None:
    try:
        os.unlink(intent_path)
    except FileNotFoundError:
        return
    fsync_directory(intent_path.parent)


def _infer_recycle_root(destination: Path) -> Path | None:
    for parent in destination.parents:
        candidate = parent / recycle.RECYCLE_DIR_NAME
        if candidate.is_dir():
            return candidate
    return None


def _is_real_directory(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode)


def _contains_regular_file(path: Path) -> bool:
    for current, _dirs, files in os.walk(path, followlinks=False):
        current_path = Path(current)
        for filename in files:
            if filename == _REPLACE_MARKER_NAME:
                continue
            try:
                info = os.lstat(current_path / filename)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                return True
    return False


def _read_replace_intent(intent_path: Path) -> dict[str, Any]:
    try:
        raw = intent_path.read_bytes()
    except OSError as exc:
        raise ReplaceRecoveryConflict(
            f"Could not read replace intent {intent_path.name}: {exc}"
        ) from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ReplaceRecoveryConflict(
            f"Malformed replace intent {intent_path.name}: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise ReplaceRecoveryConflict(
            f"Malformed replace intent {intent_path.name}: expected an object"
        )
    return payload


def _verify_placed_destination(destination: Path, op_id: str) -> None:
    if not _is_real_directory(destination) or not _contains_regular_file(
        destination
    ):
        raise ReplaceRecoveryConflict(
            f"Cannot recover placed album {destination}: destination is not "
            "a real directory containing a regular file"
        )
    if not _replace_marker_matches(destination, op_id):
        raise ReplaceRecoveryConflict(
            f"Cannot recover placed album {destination}: placement marker "
            f"{_REPLACE_MARKER_NAME} is missing or does not match {op_id!r}"
        )


def recover_replace(
    destination: Path,
    op_id: str,
    recycle_root: Path | None = None,
) -> None:
    """Recover an interrupted replacement using only ``op_id``'s artifacts."""
    destination = Path(destination)
    _validate_op_id(op_id)
    aside = _replace_aside_path(destination, op_id)
    intent_path = _replace_intent_path(destination, op_id)
    aside_exists = os.path.lexists(aside)
    intent_exists = os.path.lexists(intent_path)

    if aside_exists and not intent_exists:
        raise ReplaceRecoveryConflict(
            f"Replace aside {aside.name} has no intent file {intent_path.name}"
        )
    if not aside_exists and not intent_exists:
        if _is_real_directory(destination) and _replace_marker_matches(
            destination, op_id
        ):
            _remove_replace_marker(destination)
        return

    payload = _read_replace_intent(intent_path)
    if payload.get("op_id") != op_id:
        raise ReplaceRecoveryConflict(
            f"Replace intent {intent_path.name} belongs to op_id "
            f"{payload.get('op_id')!r}, not {op_id!r}"
        )
    if payload.get("destination") != destination.name:
        raise ReplaceRecoveryConflict(
            f"Replace intent {intent_path.name} is for destination "
            f"{payload.get('destination')!r}, not {destination.name!r}"
        )
    state = payload.get("state")
    if state == "placed":
        _verify_placed_destination(destination, op_id)
        if aside_exists:
            root = recycle_root
            if root is None:
                root = _infer_recycle_root(destination)
            if root is None:
                raise ReplaceRecoveryConflict(
                    f"Cannot recycle replaced album {aside}: recycle root not found"
                )
            recycle.move(Path(root).parent, aside)
        _delete_intent_file(intent_path)
        _remove_replace_marker(destination)
        return
    if state == "aside":
        if not aside_exists:
            return
        if os.path.lexists(destination):
            raise ReplaceRecoveryConflict(
                f"Cannot recover album {destination}: destination exists while "
                "the replace intent is still 'aside'"
            )
        os.rename(aside, destination)
        fsync_directory(destination.parent)
        _delete_intent_file(intent_path)
        return
    raise ReplaceRecoveryConflict(
        f"Malformed replace intent {intent_path.name}: invalid state {state!r}"
    )


def publish_album(staged: Path, destination: Path) -> None:
    """ReplayGain-tag staged files and atomically place them without overwriting."""
    staged = Path(staged)
    destination = Path(destination)
    if not staged.exists():
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(staged))
    if not staged.is_dir():
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(staged))
    if os.path.lexists(destination):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(destination))

    _run_rsgain(staged)

    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = destination.parent / f".{destination.name}.{uuid.uuid4().hex}.tmp"
    try:
        copy_tree_data(staged, temp_dir)
        _chmod_tree(temp_dir)
        _fsync_tree(temp_dir)
        _rename_noreplace(temp_dir, destination)
    except BaseException:
        if os.path.lexists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def replace_album(
    staged: Path,
    destination: Path,
    recycle_root: Path,
    *,
    op_id: str,
) -> None:
    """Atomically replace an existing album and move the old tree to recycle."""
    _validate_op_id(op_id)
    staged = Path(staged)
    destination = Path(destination)
    recycle_root = Path(recycle_root)
    if not staged.exists():
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(staged))
    if not staged.is_dir():
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(staged))
    if not os.path.lexists(destination):
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(destination))

    library_root = recycle_root.parent
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_parent = destination.parent / f".{destination.name}.{uuid.uuid4().hex}.tmp"
    temp_dir = temp_parent / destination.name
    aside = _replace_aside_path(destination, op_id)
    intent_path = _replace_intent_path(destination, op_id)
    exchanged = False
    try:
        temp_parent.mkdir()
        copy_tree_data(staged, temp_dir)
        _chmod_tree(temp_dir)
        _fsync_tree(temp_dir)
        try:
            _rename_exchange(temp_dir, destination)
        except OSError as exc:
            if exc.errno not in _UNSUPPORTED_RENAME_ERRNOS:
                raise
            _write_replace_intent(destination, op_id, "aside")
            _rename_noreplace(destination, aside)
            _write_replace_marker(temp_dir, op_id)
            try:
                _rename_noreplace(temp_dir, destination)
            except BaseException:
                try:
                    os.rename(aside, destination)
                except OSError:
                    pass
                else:
                    fsync_directory(destination.parent)
                    _delete_intent_file(intent_path)
                raise
            fsync_directory(temp_parent)
            fsync_directory(destination.parent)
            _write_replace_intent(destination, op_id, "placed")
            recycle.move(library_root, aside)
            _delete_intent_file(intent_path)
            _remove_replace_marker(destination)
        else:
            exchanged = True
            recycle.move(library_root, temp_dir)
        try:
            temp_parent.rmdir()
        except OSError:
            pass
    except BaseException:
        if exchanged:
            try:
                if os.path.lexists(temp_dir):
                    _rename_exchange(temp_dir, destination)
            except OSError:
                pass
        if os.path.lexists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
        if os.path.lexists(temp_parent):
            try:
                temp_parent.rmdir()
            except OSError:
                pass
        raise
