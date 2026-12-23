"""Safe recycle bin operations for the music library (LIB-04)."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import logging
import os
import stat
import threading
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from musicbuddy.core.fsutil import fsync_directory_fd

logger = logging.getLogger(__name__)

RECYCLE_DIR_NAME = ".recycle"
MANIFEST_SUFFIX = ".json"
LOCK_NAME = ".lock"
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
_NOFOLLOW_DIR_FLAGS = _DIR_FLAGS | os.O_NOFOLLOW
_STATE_MOVING = "moving"
_STATE_DONE = "done"
_STATE_CONFLICT = "conflict"
_RENAME_NOREPLACE = 1
_FALLBACK_LINK_ERRNOS = {
    errno.EXDEV,
    errno.EPERM,
    errno.ENOTSUP,
    errno.EMLINK,
}
_CHMOD_TOLERATED_ERRNOS = frozenset(
    {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP}
)
_MAX_RECYCLE_NAME_BYTES = 200
_PROCESS_LOCK = threading.Lock()


class RecycleConflict(RuntimeError):
    """Raised when an op id is already recorded with different content."""


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path)))


def _recycle_name(stamp: str, token: str, name: str) -> str:
    prefix = f"{stamp}-{token}-"
    full = f"{prefix}{name}"
    if len(os.fsencode(full)) <= _MAX_RECYCLE_NAME_BYTES:
        return full
    digest = hashlib.sha256(os.fsencode(name)).hexdigest()[:8]
    suffix = f"-{digest}"
    budget = (
        _MAX_RECYCLE_NAME_BYTES
        - len(os.fsencode(prefix))
        - len(os.fsencode(suffix))
    )
    kept: list[str] = []
    used = 0
    for character in name:
        size = len(os.fsencode(character))
        if used + size > budget:
            break
        kept.append(character)
        used += size
    return f"{prefix}{''.join(kept)}{suffix}"


def _utc(moment: datetime | None) -> datetime:
    if moment is None:
        return datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _exists(name: str, dir_fd: int) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _open_recycle(root_fd: int, *, create: bool) -> int:
    try:
        return os.open(RECYCLE_DIR_NAME, _NOFOLLOW_DIR_FLAGS, dir_fd=root_fd)
    except FileNotFoundError:
        if not create:
            raise
    try:
        os.mkdir(RECYCLE_DIR_NAME, 0o755, dir_fd=root_fd)
    except FileExistsError:
        pass
    try:
        return os.open(RECYCLE_DIR_NAME, _NOFOLLOW_DIR_FLAGS, dir_fd=root_fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise OSError(
                errno.ENOTDIR,
                f"{RECYCLE_DIR_NAME} is not a real directory",
                str(RECYCLE_DIR_NAME),
            ) from exc
        raise


@contextlib.contextmanager
def _exclusive_lock(recycle_fd: int) -> Iterator[None]:
    """Serialize recycle mutations across processes and local threads.

    ``fcntl.lockf`` uses POSIX record locks, which are honored across NFSv4
    clients but only serialize separate processes. The process-local lock
    covers simultaneous requests in one web worker.
    NFSv3 mounts without ``lockd`` are unsupported.
    """
    with _PROCESS_LOCK:
        fd = os.open(
            LOCK_NAME,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o644,
            dir_fd=recycle_fd,
        )
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.lockf(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)


def _relative_inside(root: Path, source: Path) -> Path:
    try:
        relative = source.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Recycle source is outside the library: {source}") from exc
    if relative == Path("."):
        raise ValueError(f"Recycle source must be strictly inside the library: {source}")
    if RECYCLE_DIR_NAME in relative.parts:
        raise ValueError(f"Recycle source is already inside {RECYCLE_DIR_NAME}: {source}")
    return relative


def _open_parent_chain(
    root_fd: int, relative: Path, opened: list[int]
) -> tuple[int, str]:
    parent_fd = root_fd
    parts = relative.parts
    for part in parts[:-1]:
        child_fd = os.open(part, _NOFOLLOW_DIR_FLAGS, dir_fd=parent_fd)
        opened.append(child_fd)
        parent_fd = child_fd
    return parent_fd, parts[-1]


def _source_stat(
    parent_fd: int,
    name: str,
    source: Path,
    *,
    require_regular: bool,
) -> os.stat_result:
    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Recycle source must not be a symlink: {source}")
    if require_regular and not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Recycle source must be a regular file: {source}")
    return info


def _fingerprint(relative: Path, info: os.stat_result) -> str:
    digest = hashlib.sha256()
    digest.update(b"musicbuddy-recycle-v1\0")
    digest.update(os.fsencode(relative.as_posix()))
    # ``st_ctime_ns`` changes when the entry is renamed, so the version must
    # stay stable across the move into the recycle bin.
    for value in (info.st_ino, info.st_size, info.st_mtime_ns):
        digest.update(b"\0")
        digest.update(str(value).encode("ascii"))
    return digest.hexdigest()


def _file_version(relative: Path, info: os.stat_result) -> str:
    return _fingerprint(relative, info)


def file_version(library_path: Path, src: Path) -> str:
    """Return a read-only opaque fingerprint for a regular library file."""
    root = _absolute(Path(library_path))
    source = _absolute(Path(src))
    relative = _relative_inside(root, source)
    opened: list[int] = []
    try:
        root_fd = os.open(root, _DIR_FLAGS)
        opened.append(root_fd)
        parent_fd, name = _open_parent_chain(root_fd, relative, opened)
        info = _source_stat(parent_fd, name, source, require_regular=True)
        return _file_version(relative, info)
    finally:
        for fd in reversed(opened):
            os.close(fd)


def _write_manifest(
    recycle_fd: int,
    manifest_name: str,
    payload: dict[str, Any],
) -> None:
    data = json.dumps(payload, sort_keys=True).encode("utf-8")
    temp_name = f".{manifest_name}.{uuid.uuid4().hex}.tmp"
    fd = os.open(
        temp_name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o644,
        dir_fd=recycle_fd,
    )
    try:
        try:
            offset = 0
            while offset < len(data):
                written = os.write(fd, data[offset:])
                if written <= 0:
                    raise OSError(errno.EIO, "Short write while writing manifest")
                offset += written
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(temp_name, manifest_name, src_dir_fd=recycle_fd, dst_dir_fd=recycle_fd)
        fsync_directory_fd(recycle_fd)
    except BaseException:
        try:
            os.unlink(temp_name, dir_fd=recycle_fd)
        except FileNotFoundError:
            pass
        raise


def _read_manifest(recycle_fd: int, manifest_name: str) -> dict[str, Any] | None:
    try:
        fd = os.open(
            manifest_name,
            os.O_RDONLY | os.O_NOFOLLOW,
            dir_fd=recycle_fd,
        )
    except OSError:
        return None
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        payload = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _manifest_state(payload: dict[str, Any]) -> str:
    raw = payload.get("state")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    # Manifests written before crash-safety states existed are complete.
    return _STATE_DONE


def _parse_recycled_at(payload: dict[str, Any]) -> datetime | None:
    raw = payload.get("recycled_at")
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _rename_data(parent_fd: int, name: str, recycle_fd: int, dest_name: str) -> None:
    os.rename(name, dest_name, src_dir_fd=parent_fd, dst_dir_fd=recycle_fd)


def _mark_done(
    recycle_fd: int,
    manifest_name: str,
    payload: dict[str, Any],
) -> None:
    _write_manifest(recycle_fd, manifest_name, payload)


def _rename_noreplace(
    src_fd: int,
    src_name: str,
    dst_fd: int,
    dst_name: str,
) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        renameat2 = libc.renameat2
    except AttributeError as exc:
        raise OSError(errno.ENOSYS, "renameat2 is not available") from exc
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    result = renameat2(
        src_fd,
        os.fsencode(src_name),
        dst_fd,
        os.fsencode(dst_name),
        _RENAME_NOREPLACE,
    )
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), src_name, None, dst_name)


def _rollback_move(
    recycle_fd: int,
    dest_name: str,
    parent_fd: int,
    name: str,
    manifest_name: str,
) -> None:
    try:
        _rename_noreplace(recycle_fd, dest_name, parent_fd, name)
    except OSError:
        # The original path was recreated; leave both entries untouched and let
        # reconcile mark the moving manifest done. Never clobber the source.
        return
    try:
        fsync_directory_fd(parent_fd)
    except OSError:
        pass
    try:
        fsync_directory_fd(recycle_fd)
    except OSError:
        pass
    try:
        os.unlink(manifest_name, dir_fd=recycle_fd)
        fsync_directory_fd(recycle_fd)
    except OSError:
        pass


def _resolve_post_rename_conflict(
    recycle_fd: int,
    manifest_name: str,
    manifest: dict[str, Any],
    dest_name: str,
    parent_fd: int,
    name: str,
    source: Path,
) -> None:
    try:
        _rename_noreplace(recycle_fd, dest_name, parent_fd, name)
    except OSError:
        # The original path was recreated; keep the moved entry and record the
        # conflict so reconcile and purge leave it alone.
        conflict = dict(manifest)
        conflict["state"] = _STATE_CONFLICT
        _write_manifest(recycle_fd, manifest_name, conflict)
        raise ValueError(f"Recycle source changed: {source}") from None
    try:
        fsync_directory_fd(parent_fd)
    except OSError:
        pass
    try:
        fsync_directory_fd(recycle_fd)
    except OSError:
        pass
    _discard_manifest(recycle_fd, manifest_name)
    raise ValueError(f"Recycle source changed: {source}")


def _discard_manifest(recycle_fd: int, manifest_name: str) -> None:
    try:
        os.unlink(manifest_name, dir_fd=recycle_fd)
        fsync_directory_fd(recycle_fd)
    except OSError:
        pass


def move(
    library_path: Path,
    src: Path,
    *,
    now: datetime | None = None,
    op_id: str | None = None,
    expected_version: str | None = None,
) -> Path:
    """Move ``src`` into ``library_path/.recycle`` with a crash-safe manifest."""
    root = _absolute(Path(library_path))
    source = _absolute(Path(src))
    relative = _relative_inside(root, source)
    moment = _utc(now)
    stamp = moment.strftime("%Y%m%dT%H%M%S%fZ")

    opened: list[int] = []
    try:
        root_fd = os.open(root, _DIR_FLAGS)
        opened.append(root_fd)
        recycle_fd = _open_recycle(root_fd, create=True)
        opened.append(recycle_fd)

        with _exclusive_lock(recycle_fd):
            if op_id:
                existing = _find_locked(root, recycle_fd, op_id)
                if existing is not None:
                    return existing

            parent_fd, name = _open_parent_chain(root_fd, relative, opened)
            info = _source_stat(parent_fd, name, source, require_regular=False)
            version: str | None = None
            if expected_version is not None:
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError(
                        f"Recycle source must be a regular file: {source}"
                    )
                version = _file_version(relative, info)
                if version != expected_version:
                    raise ValueError(f"Recycle source changed: {source}")

            dest_name = ""
            for _ in range(100):
                candidate = _recycle_name(stamp, uuid.uuid4().hex[:8], name)
                if not _exists(candidate, recycle_fd) and not _exists(
                    candidate + MANIFEST_SUFFIX, recycle_fd
                ):
                    dest_name = candidate
                    break
            if not dest_name:
                raise OSError(
                    errno.EEXIST, "Could not allocate a recycle destination", str(source)
                )

            manifest_name = dest_name + MANIFEST_SUFFIX
            manifest: dict[str, Any] = {
                "state": _STATE_MOVING,
                "recycled_at": moment.isoformat(),
                "original_path": relative.as_posix(),
                "op_id": op_id,
            }
            _write_manifest(recycle_fd, manifest_name, manifest)
            if version is not None:
                try:
                    current = _source_stat(
                        parent_fd, name, source, require_regular=True
                    )
                    current_version = _file_version(relative, current)
                except OSError as exc:
                    _discard_manifest(recycle_fd, manifest_name)
                    raise ValueError(f"Recycle source changed: {source}") from exc
                except ValueError:
                    _discard_manifest(recycle_fd, manifest_name)
                    raise
                if current_version != expected_version:
                    _discard_manifest(recycle_fd, manifest_name)
                    raise ValueError(f"Recycle source changed: {source}")
            _rename_data(parent_fd, name, recycle_fd, dest_name)
            fsync_directory_fd(parent_fd)
            fsync_directory_fd(recycle_fd)

            if version is not None:
                try:
                    moved = os.stat(
                        dest_name, dir_fd=recycle_fd, follow_symlinks=False
                    )
                    moved_version = (
                        _file_version(relative, moved)
                        if stat.S_ISREG(moved.st_mode)
                        else None
                    )
                except OSError:
                    moved_version = None
                if moved_version != expected_version:
                    _resolve_post_rename_conflict(
                        recycle_fd,
                        manifest_name,
                        manifest,
                        dest_name,
                        parent_fd,
                        name,
                        source,
                    )

            done = dict(manifest)
            done["state"] = _STATE_DONE
            try:
                _mark_done(recycle_fd, manifest_name, done)
            except OSError:
                _rollback_move(recycle_fd, dest_name, parent_fd, name, manifest_name)
                raise
            return root / RECYCLE_DIR_NAME / dest_name
    finally:
        for fd in reversed(opened):
            os.close(fd)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_recycle_dir(recycle_fd: int) -> None:
    fsync_directory_fd(recycle_fd)


def _copy_into_recycle(
    source: Path, recycle_fd: int, dest_name: str, recycle_dir: Path
) -> None:
    temp_name = f".{dest_name}.{uuid.uuid4().hex}.tmp"
    source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        dest_fd = os.open(
            temp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o644,
            dir_fd=recycle_fd,
        )
        try:
            info = os.fstat(source_fd)
            try:
                os.fchmod(dest_fd, stat.S_IMODE(info.st_mode))
            except OSError as exc:
                if exc.errno not in _CHMOD_TOLERATED_ERRNOS:
                    raise
                logger.warning(
                    "could not set permissions on %s; the filesystem manages them",
                    recycle_dir / dest_name,
                )
            while True:
                chunk = os.read(source_fd, 1024 * 1024)
                if not chunk:
                    break
                offset = 0
                while offset < len(chunk):
                    written = os.write(dest_fd, chunk[offset:])
                    if written <= 0:
                        raise OSError(errno.EIO, "Short write while copying recycle entry")
                    offset += written
            os.fsync(dest_fd)
        finally:
            os.close(dest_fd)
        os.rename(
            temp_name,
            dest_name,
            src_dir_fd=recycle_fd,
            dst_dir_fd=recycle_fd,
        )
    except BaseException:
        try:
            os.unlink(temp_name, dir_fd=recycle_fd)
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(source_fd)


def preserve_copy(
    path: Path,
    op_id: str,
    *,
    library_root: Path,
    now: datetime | None = None,
) -> Path:
    """Preserve a copy of ``path`` in the recycle bin without moving it."""
    root = _absolute(Path(library_root))
    source = _absolute(Path(path))
    relative = _relative_inside(root, source)
    moment = _utc(now)
    stamp = moment.strftime("%Y%m%dT%H%M%S%fZ")

    opened: list[int] = []
    try:
        root_fd = os.open(root, _DIR_FLAGS)
        opened.append(root_fd)
        recycle_fd = _open_recycle(root_fd, create=True)
        opened.append(recycle_fd)

        with _exclusive_lock(recycle_fd):
            existing = _find_locked(root, recycle_fd, op_id)
            if existing is not None:
                if _file_sha256(existing) == _file_sha256(source):
                    _fsync_file(existing)
                    manifest_path = existing.with_name(
                        existing.name + MANIFEST_SUFFIX
                    )
                    _fsync_file(manifest_path)
                    _fsync_recycle_dir(recycle_fd)
                    return existing
                raise RecycleConflict(
                    f"Recycle entry for op id {op_id!r} has different content"
                )

            parent_fd, name = _open_parent_chain(root_fd, relative, opened)
            _source_stat(parent_fd, name, source, require_regular=False)

            dest_name = ""
            for _ in range(100):
                candidate = _recycle_name(stamp, uuid.uuid4().hex[:8], name)
                if not _exists(candidate, recycle_fd) and not _exists(
                    candidate + MANIFEST_SUFFIX, recycle_fd
                ):
                    dest_name = candidate
                    break
            if not dest_name:
                raise OSError(
                    errno.EEXIST,
                    "Could not allocate a recycle destination",
                    str(source),
                )

            manifest_name = dest_name + MANIFEST_SUFFIX
            manifest: dict[str, Any] = {
                "state": _STATE_MOVING,
                "recycled_at": moment.isoformat(),
                "original_path": relative.as_posix(),
                "op_id": op_id,
            }
            _write_manifest(recycle_fd, manifest_name, manifest)
            try:
                try:
                    os.link(
                        source,
                        dest_name,
                        dst_dir_fd=recycle_fd,
                        follow_symlinks=False,
                    )
                except OSError as exc:
                    if exc.errno not in _FALLBACK_LINK_ERRNOS:
                        raise
                    _copy_into_recycle(
                        source, recycle_fd, dest_name, root / RECYCLE_DIR_NAME
                    )
                fsync_directory_fd(recycle_fd)
                done = dict(manifest)
                done["state"] = _STATE_DONE
                _mark_done(recycle_fd, manifest_name, done)
            except BaseException:
                if not _exists(dest_name, recycle_fd):
                    try:
                        os.unlink(manifest_name, dir_fd=recycle_fd)
                        fsync_directory_fd(recycle_fd)
                    except OSError:
                        pass
                raise
            return root / RECYCLE_DIR_NAME / dest_name
    finally:
        for fd in reversed(opened):
            os.close(fd)


def _relative_parts_inside(root_fd: int, relative_text: str) -> list[str] | None:
    relative = Path(relative_text)
    if relative.is_absolute() or not relative.parts:
        return None
    parts = list(relative.parts)
    if any(part in ("", ".", "..") for part in parts):
        return None
    return parts


def _original_exists(root_fd: int, relative_text: str) -> bool:
    parts = _relative_parts_inside(root_fd, relative_text)
    if not parts:
        return False
    current_fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            try:
                child_fd = os.open(part, _NOFOLLOW_DIR_FLAGS, dir_fd=current_fd)
            except OSError:
                return False
            os.close(current_fd)
            current_fd = child_fd
        try:
            os.stat(parts[-1], dir_fd=current_fd, follow_symlinks=False)
        except OSError:
            return False
        return True
    finally:
        os.close(current_fd)


def _reconcile_locked(root_fd: int, recycle_fd: int) -> int:
    resolved = 0
    for entry in sorted(os.listdir(recycle_fd)):
        if not entry.endswith(MANIFEST_SUFFIX):
            continue
        payload = _read_manifest(recycle_fd, entry)
        if payload is None or _manifest_state(payload) != _STATE_MOVING:
            continue
        dest_name = entry[: -len(MANIFEST_SUFFIX)]
        if _exists(dest_name, recycle_fd):
            done = dict(payload)
            done["state"] = _STATE_DONE
            try:
                _write_manifest(recycle_fd, entry, done)
            except OSError as exc:
                logger.warning("Failed to mark recycle entry %s done: %s", dest_name, exc)
                continue
            resolved += 1
            continue
        original = payload.get("original_path")
        if isinstance(original, str) and original.strip():
            if _original_exists(root_fd, original.strip()):
                try:
                    os.unlink(entry, dir_fd=recycle_fd)
                    fsync_directory_fd(recycle_fd)
                except OSError as exc:
                    logger.warning("Failed to remove recycle intent %s: %s", entry, exc)
                    continue
                resolved += 1
    return resolved


def reconcile(library_path: Path) -> int:
    """Resolve interrupted recycle moves without overwriting any file."""
    root = _absolute(Path(library_path))
    root_fd = os.open(root, _DIR_FLAGS)
    try:
        try:
            recycle_fd = _open_recycle(root_fd, create=False)
        except FileNotFoundError:
            return 0
        try:
            with _exclusive_lock(recycle_fd):
                return _reconcile_locked(root_fd, recycle_fd)
        finally:
            os.close(recycle_fd)
    finally:
        os.close(root_fd)


def _find_locked(root: Path, recycle_fd: int, op_id: str) -> Path | None:
    for entry in sorted(os.listdir(recycle_fd)):
        if not entry.endswith(MANIFEST_SUFFIX):
            continue
        payload = _read_manifest(recycle_fd, entry)
        if payload is None or payload.get("op_id") != op_id:
            continue
        if _manifest_state(payload) not in (_STATE_MOVING, _STATE_DONE):
            continue
        dest_name = entry[: -len(MANIFEST_SUFFIX)]
        if not _exists(dest_name, recycle_fd):
            continue
        return root / RECYCLE_DIR_NAME / dest_name
    return None


def find(library_path: Path, op_id: str) -> Path | None:
    """Return the destination recorded for ``op_id`` if its data exists."""
    if not op_id:
        return None
    root = _absolute(Path(library_path))
    root_fd = os.open(root, _DIR_FLAGS)
    try:
        try:
            recycle_fd = _open_recycle(root_fd, create=False)
        except FileNotFoundError:
            return None
        try:
            with _exclusive_lock(recycle_fd):
                return _find_locked(root, recycle_fd, op_id)
        finally:
            os.close(recycle_fd)
    finally:
        os.close(root_fd)


def _remove_tree_contents(parent_fd: int) -> None:
    for child in os.listdir(parent_fd):
        info = os.stat(child, dir_fd=parent_fd, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            child_fd = os.open(child, _NOFOLLOW_DIR_FLAGS, dir_fd=parent_fd)
            try:
                _remove_tree_contents(child_fd)
            finally:
                os.close(child_fd)
            os.rmdir(child, dir_fd=parent_fd)
        else:
            os.unlink(child, dir_fd=parent_fd)


def _remove_entry(recycle_fd: int, name: str, info: os.stat_result) -> None:
    if stat.S_ISDIR(info.st_mode):
        entry_fd = os.open(name, _NOFOLLOW_DIR_FLAGS, dir_fd=recycle_fd)
        try:
            _remove_tree_contents(entry_fd)
        finally:
            os.close(entry_fd)
        os.rmdir(name, dir_fd=recycle_fd)
    else:
        os.unlink(name, dir_fd=recycle_fd)


def purge(
    library_path: Path,
    days: int,
    *,
    now: datetime | None = None,
    keep: Callable[[dict[str, Any]], bool] | None = None,
) -> int:
    """Delete recycle entries whose manifest time is older than ``days``."""
    root = _absolute(Path(library_path))
    moment = _utc(now)
    cutoff = moment - timedelta(days=days)
    root_fd = os.open(root, _DIR_FLAGS)
    try:
        try:
            recycle_fd = _open_recycle(root_fd, create=False)
        except FileNotFoundError:
            return 0
        try:
            with _exclusive_lock(recycle_fd):
                _reconcile_locked(root_fd, recycle_fd)
                return _purge_locked(recycle_fd, cutoff, keep=keep)
        finally:
            os.close(recycle_fd)
    finally:
        os.close(root_fd)


def _purge_locked(
    recycle_fd: int,
    cutoff: datetime,
    *,
    keep: Callable[[dict[str, Any]], bool] | None = None,
) -> int:
    names = sorted(os.listdir(recycle_fd))
    manifest_names: set[str] = set()
    name_set = set(names)
    for name in names:
        if name.endswith(MANIFEST_SUFFIX) and name[: -len(MANIFEST_SUFFIX)] in name_set:
            manifest_names.add(name)

    purged = 0
    missing_manifests = 0
    for name in names:
        if name == LOCK_NAME or name in manifest_names:
            continue
        info = os.stat(name, dir_fd=recycle_fd, follow_symlinks=False)
        manifest_name = name + MANIFEST_SUFFIX
        payload = _read_manifest(recycle_fd, manifest_name)
        if payload is None:
            missing_manifests += 1
            continue
        if _manifest_state(payload) != _STATE_DONE:
            continue
        recycled_at = _parse_recycled_at(payload)
        if recycled_at is None:
            missing_manifests += 1
            continue
        if recycled_at >= cutoff:
            continue
        if keep is not None and keep(payload):
            continue
        try:
            _remove_entry(recycle_fd, name, info)
            try:
                os.unlink(manifest_name, dir_fd=recycle_fd)
            except FileNotFoundError:
                pass
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("Failed to purge recycle entry %s: %s", name, exc)
            continue
        purged += 1
    if missing_manifests:
        logger.info("Left %d recycle entries without a manifest in place", missing_manifests)
    return purged


__all__ = [
    "RecycleConflict",
    "file_version",
    "find",
    "move",
    "preserve_copy",
    "purge",
    "reconcile",
]
