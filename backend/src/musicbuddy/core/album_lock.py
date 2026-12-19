"""Per-album advisory locking for library file mutations.

Every code path that writes, moves or replaces files in an album directory must
hold ``album_lock`` (or ``album_lock_for``) for its transaction. After taking
the lock, re-read the album's database rows and re-stat its files before acting
on them so decisions are based on the committed state.
"""

from __future__ import annotations

import posixpath
import re

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from musicbuddy.db.music import Track

_DISC_DIR_RE = re.compile(r"^(?:disc|cd)\s*\d+$", re.IGNORECASE)


def normalize_album_dir(album_dir: str) -> str:
    """Normalize a library-relative path to an album root lock key.

    Disc subdirectories such as ``Disc 2`` or ``CD 1`` are folded into the
    album root so every writer of the album uses the same advisory lock.
    """
    value = str(album_dir or "").replace("\\", "/").strip()
    if not value:
        return ""
    normalized = posixpath.normpath(value)
    if normalized in ("", "."):
        return ""
    normalized = normalized.lstrip("/")
    if not normalized:
        return ""
    head, tail = posixpath.split(normalized)
    if _DISC_DIR_RE.match(tail):
        return head
    return normalized


def album_dir_for(db: Session, album_id: int) -> str | None:
    """Return the normalized library-relative directory for an album's tracks."""
    paths = [
        str(path).replace("\\", "/")
        for path in db.scalars(select(Track.path).where(Track.album_id == album_id)).all()
        if path
    ]
    if not paths:
        return None
    directories = [normalize_album_dir(posixpath.dirname(path)) for path in paths]
    unique = sorted({directory for directory in directories})
    if not unique:
        return ""
    if len(unique) == 1:
        return unique[0]
    return normalize_album_dir(posixpath.commonpath(unique))


def album_lock(db: Session, album_dir: str) -> None:
    """Acquire the transaction-scoped advisory lock for an album directory."""
    key = normalize_album_dir(album_dir)
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('album'), hashtext(:album_dir))"),
        {"album_dir": key},
    )


def album_lock_for(db: Session, album_id: int) -> str | None:
    """Resolve an album's directory from its track paths and lock it."""
    directory = album_dir_for(db, album_id)
    if directory is None:
        return None
    album_lock(db, directory)
    return directory


__all__ = ["album_dir_for", "album_lock", "album_lock_for", "normalize_album_dir"]
