"""Filesystem helpers tolerant of network filesystem behavior (SMB/CIFS, NFS)."""

from __future__ import annotations

import errno
import os
from pathlib import Path

# Directory fsync is meaningless or unsupported on CIFS/NFS mounts.
DIRECTORY_FSYNC_ERRNOS = frozenset(
    {
        errno.EINVAL,
        errno.ENOTSUP,
        errno.EOPNOTSUPP,
    }
)


def fsync_directory_fd(fd: int) -> None:
    """Fsync an open directory fd, ignoring unsupported-operation errors."""
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in DIRECTORY_FSYNC_ERRNOS:
            raise


def fsync_directory(path: Path) -> None:
    """Fsync a directory, ignoring errors from filesystems without dir fsync."""
    open_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path, open_flags)
    try:
        fsync_directory_fd(fd)
    finally:
        os.close(fd)


__all__ = [
    "DIRECTORY_FSYNC_ERRNOS",
    "fsync_directory",
    "fsync_directory_fd",
]
