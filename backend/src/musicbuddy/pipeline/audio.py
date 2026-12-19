"""Lossless audio processing, tagging and atomic library placement (LIB-07)."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from mutagen.flac import FLAC, Picture

from musicbuddy.core import recycle

LOSSLESS_CODECS = frozenset({"flac", "alac"})
DEFAULT_TOOL_TIMEOUT = 600.0
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_RENAME_EXCHANGE = 2


class AudioProcessingError(RuntimeError):
    """Raised when tooling fails or audio fails a lossless verification check."""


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


def _write_cover_file(target: Path, cover: bytes) -> None:
    _, name = _cover_mime(cover)
    cover_path = target.parent / name
    temp_cover = target.parent / f".{name}.{uuid.uuid4().hex}.tmp"
    try:
        temp_cover.write_bytes(cover)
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
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".flac.tmp", dir=str(target.parent)
    )
    os.close(fd)
    temp_path = _absolute(Path(temp_name))
    try:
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


def _chmod_tree(root: Path) -> None:
    os.chmod(root, 0o755)
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        if current_path != root:
            os.chmod(current_path, 0o755)
        for dirname in dirs:
            os.chmod(current_path / dirname, 0o755)
        for filename in files:
            os.chmod(current_path / filename, 0o644)


def _fsync_tree(root: Path) -> None:
    open_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    for current, _dirs, files in os.walk(root, topdown=False, followlinks=False):
        current_path = Path(current)
        for filename in files:
            file_path = current_path / filename
            fd = os.open(file_path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        dir_fd = os.open(current_path, open_flags)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def _rename_noreplace(source: Path, destination: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is not None:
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
        if error not in (errno.ENOSYS, errno.EINVAL):
            if error == errno.EEXIST:
                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(destination))
            raise OSError(error, os.strerror(error), str(source), None, str(destination))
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
    if error in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
        detail = f"renameat2 RENAME_EXCHANGE unsupported: {detail}"
    raise OSError(error, detail, str(first), None, str(second))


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
        shutil.copytree(staged, temp_dir, symlinks=False)
        _chmod_tree(temp_dir)
        _fsync_tree(temp_dir)
        _rename_noreplace(temp_dir, destination)
    except BaseException:
        if os.path.lexists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def replace_album(staged: Path, destination: Path, recycle_root: Path) -> None:
    """Atomically replace an existing album and move the old tree to recycle."""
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
    swapped = False
    try:
        temp_parent.mkdir()
        shutil.copytree(staged, temp_dir, symlinks=False)
        _chmod_tree(temp_dir)
        _fsync_tree(temp_dir)
        _rename_exchange(temp_dir, destination)
        swapped = True
        recycle.move(library_root, temp_dir)
        try:
            temp_parent.rmdir()
        except OSError:
            pass
    except BaseException:
        if swapped:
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
