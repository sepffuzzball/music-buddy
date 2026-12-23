from __future__ import annotations

import errno
import json
import logging
import multiprocessing
import os
import re
import stat
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from musicbuddy.core import recycle


def _write(path: Path, data: bytes = b"audio") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_move_renames_into_recycle_and_writes_manifest(tmp_path: Path) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Album" / "01 - Song.flac", b"audio-bytes")
    now = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)

    destination = recycle.move(library, source, now=now)

    assert destination.parent == library / ".recycle"
    assert destination.is_file()
    assert not source.exists()
    assert destination.read_bytes() == b"audio-bytes"
    assert re.fullmatch(r"\d{8}T\d{6}\d{6}Z-[0-9a-f]{8}-01 - Song\.flac", destination.name)
    manifest_path = destination.parent / (destination.name + ".json")
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["original_path"] == "Artist/Album/01 - Song.flac"
    recorded = datetime.fromisoformat(manifest["recycled_at"])
    assert recorded.tzinfo is not None
    assert recorded == now


def test_move_creates_recycle_dir_when_missing(tmp_path: Path) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac")
    assert not (library / ".recycle").exists()

    recycle.move(library, source)

    assert (library / ".recycle").is_dir()
    assert not source.exists()


def test_move_rejects_symlinked_recycle(tmp_path: Path) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac")
    outside = tmp_path / "outside"
    outside.mkdir()
    (library / ".recycle").symlink_to(outside, target_is_directory=True)

    with pytest.raises(OSError):
        recycle.move(library, source)

    assert source.exists()
    assert list(outside.iterdir()) == []


def test_move_refuses_non_directory_recycle(tmp_path: Path) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac")
    (library / ".recycle").write_bytes(b"not a dir")

    with pytest.raises(OSError):
        recycle.move(library, source)

    assert source.exists()


def test_move_validates_source_is_real_file_inside_library(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    outside = _write(tmp_path / "outside.flac")
    with pytest.raises(ValueError):
        recycle.move(library, outside)

    link = library / "link.flac"
    target = _write(library / "Artist" / "target.flac")
    link.symlink_to(target)
    with pytest.raises(ValueError):
        recycle.move(library, link)
    assert target.exists()

    with pytest.raises(ValueError):
        recycle.move(library, library)

    inside_recycle = _write(library / ".recycle" / "old" / "file.flac")
    with pytest.raises(ValueError):
        recycle.move(library, inside_recycle)


def test_move_refuses_symlinked_parent_inside_library(tmp_path: Path) -> None:
    library = tmp_path / "library"
    outside_dir = tmp_path / "outside"
    _write(outside_dir / "Song.flac")
    library.mkdir()
    (library / "Artist").symlink_to(outside_dir, target_is_directory=True)

    with pytest.raises(OSError):
        recycle.move(library, library / "Artist" / "Song.flac")


def test_reconcile_removes_intent_when_crash_before_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"audio-bytes")

    def crash_rename(parent_fd: int, name: str, recycle_fd: int, dest_name: str) -> None:
        raise RuntimeError("crash after intent")

    monkeypatch.setattr(recycle, "_rename_data", crash_rename)
    with pytest.raises(RuntimeError):
        recycle.move(library, source)
    monkeypatch.undo()

    manifest_path = next((library / ".recycle").glob("*.json"))
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["state"] == "moving"
    assert source.read_bytes() == b"audio-bytes"

    assert recycle.reconcile(library) == 1

    assert not manifest_path.exists()
    assert source.read_bytes() == b"audio-bytes"
    assert [p.name for p in (library / ".recycle").iterdir() if p.name != recycle.LOCK_NAME] == []


def test_reconcile_marks_done_when_crash_after_rename_before_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    old_now = datetime(2026, 1, 1, tzinfo=UTC)
    source = _write(library / "Artist" / "Song.flac", b"audio-bytes")

    def crash_done(recycle_fd: int, manifest_name: str, payload: dict[str, object]) -> None:
        raise RuntimeError("crash before done")

    monkeypatch.setattr(recycle, "_mark_done", crash_done)
    with pytest.raises(RuntimeError):
        recycle.move(library, source, now=old_now)
    monkeypatch.undo()

    assert not source.exists()
    entries = list((library / ".recycle").iterdir())
    data = [
        entry
        for entry in entries
        if entry.name != recycle.LOCK_NAME and not entry.name.endswith(".json")
    ]
    assert len(data) == 1
    destination = data[0]
    manifest_path = destination.with_name(destination.name + ".json")
    assert destination.read_bytes() == b"audio-bytes"
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["state"] == "moving"

    assert recycle.reconcile(library) == 1

    assert json.loads(manifest_path.read_text(encoding="utf-8"))["state"] == "done"
    assert recycle.purge(library, 14, now=old_now + timedelta(days=30)) == 1
    assert not destination.exists()
    assert not manifest_path.exists()


def test_rollback_restore_is_no_clobber_when_source_recreated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")

    def fail_done(
        recycle_fd: int, manifest_name: str, payload: dict[str, object]
    ) -> None:
        source.write_bytes(b"new-audio")
        raise OSError("cannot mark done")

    monkeypatch.setattr(recycle, "_mark_done", fail_done)
    with pytest.raises(OSError):
        recycle.move(library, source)

    assert source.read_bytes() == b"new-audio"
    entries = list((library / ".recycle").iterdir())
    data = [
        entry
        for entry in entries
        if entry.name != recycle.LOCK_NAME and not entry.name.endswith(".json")
    ]
    assert len(data) == 1
    destination = data[0]
    assert destination.read_bytes() == b"old-audio"
    manifest_path = destination.with_name(destination.name + ".json")
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["state"] == "moving"
    assert recycle.reconcile(library) == 1
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["state"] == "done"
    assert source.read_bytes() == b"new-audio"


def test_purge_uses_manifest_time_not_mtime(tmp_path: Path) -> None:
    library = tmp_path / "library"
    now = datetime(2026, 6, 1, tzinfo=UTC)

    old_manifest_source = _write(library / "Artist" / "Old.flac")
    old_destination = recycle.move(
        library, old_manifest_source, now=now - timedelta(days=30)
    )
    # Fresh mtime on an entry whose manifest says it is old: still purged.
    fresh_time = now.timestamp()
    os.utime(old_destination, (fresh_time, fresh_time))

    # Old mtime on a freshly recycled entry: must not be purged early.
    recent_source = _write(library / "Artist" / "Recent.flac")
    stale_time = (now - timedelta(days=90)).timestamp()
    os.utime(recent_source, (stale_time, stale_time))
    recent_destination = recycle.move(library, recent_source, now=now - timedelta(days=2))

    purged = recycle.purge(library, 14, now=now)

    assert purged == 1
    assert not old_destination.exists()
    assert not (old_destination.parent / (old_destination.name + ".json")).exists()
    assert recent_destination.exists()
    assert (recent_destination.parent / (recent_destination.name + ".json")).exists()


def test_purge_refuses_symlinked_recycle(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    outside = tmp_path / "outside"
    (outside / "old").mkdir(parents=True)
    (outside / "old" / "keep.flac").write_bytes(b"keep")
    old_time = (datetime.now(UTC) - timedelta(days=30)).timestamp()
    os.utime(outside / "old", (old_time, old_time))
    (library / ".recycle").symlink_to(outside, target_is_directory=True)

    with pytest.raises(OSError):
        recycle.purge(library, 14)

    assert (outside / "old" / "keep.flac").read_bytes() == b"keep"


def test_purge_refuses_non_directory_recycle(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    (library / ".recycle").write_bytes(b"file")
    with pytest.raises(OSError):
        recycle.purge(library, 14)


def test_purge_missing_recycle_returns_zero(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    assert recycle.purge(library, 14) == 0


def test_purge_leaves_entries_without_manifest_and_outside_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    library = tmp_path / "library"
    now = datetime(2026, 6, 1, tzinfo=UTC)
    recycle_dir = library / ".recycle"
    recycle_dir.mkdir(parents=True)
    stray = recycle_dir / "stray-dir"
    stray.mkdir()
    (stray / "file.flac").write_bytes(b"stray")
    old_time = (now - timedelta(days=40)).timestamp()
    os.utime(stray, (old_time, old_time))
    outside = _write(library / "keep.flac", b"keep")
    os.utime(outside, (old_time, old_time))
    outside_dir = _write(tmp_path / "outside" / "keep.flac", b"outside")
    os.utime(outside_dir, (old_time, old_time))

    old_source = _write(library / "Artist" / "Old.flac")
    old_destination = recycle.move(library, old_source, now=now - timedelta(days=30))

    with caplog.at_level(logging.INFO, logger="musicbuddy.core.recycle"):
        purged = recycle.purge(library, 14, now=now)

    assert purged == 1
    assert not old_destination.exists()
    assert stray.exists()
    assert (stray / "file.flac").read_bytes() == b"stray"
    assert outside.read_bytes() == b"keep"
    assert outside_dir.read_bytes() == b"outside"
    assert "without a manifest" in caplog.text


def test_purge_never_follows_symlinks(tmp_path: Path) -> None:
    library = tmp_path / "library"
    now = datetime(2026, 6, 1, tzinfo=UTC)
    outside = tmp_path / "outside"
    outside_file = _write(outside / "keep.txt", b"keep")

    tree = library / "Artist" / "Album"
    tree.mkdir(parents=True)
    (tree / "old.flac").write_bytes(b"old")
    (tree / "link-to-outside").symlink_to(outside, target_is_directory=True)
    (tree / "link-file").symlink_to(outside_file)
    destination = recycle.move(library, tree, now=now - timedelta(days=30))

    recycle_dir = library / ".recycle"
    link_entry = recycle_dir / "old-link"
    link_entry.symlink_to(outside, target_is_directory=True)
    (recycle_dir / "old-link.json").write_text(
        json.dumps(
            {
                "recycled_at": (now - timedelta(days=30)).isoformat(),
                "original_path": "Artist/old-link",
            }
        ),
        encoding="utf-8",
    )

    purged = recycle.purge(library, 14, now=now)

    assert purged == 2
    assert not destination.exists()
    assert not os.path.lexists(link_entry)
    assert outside_file.read_bytes() == b"keep"
    assert (outside / "keep.txt").exists()


def test_move_records_op_id_and_find_locates_destination(tmp_path: Path) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"audio")

    destination = recycle.move(library, source, op_id="op-123")

    manifest_path = destination.with_name(destination.name + recycle.MANIFEST_SUFFIX)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["op_id"] == "op-123"
    assert recycle.find(library, "op-123") == destination
    assert recycle.find(library, "unknown") is None


def test_find_locates_moving_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"audio")

    def crash_done(recycle_fd: int, manifest_name: str, payload: dict[str, object]) -> None:
        raise RuntimeError("crash before done")

    monkeypatch.setattr(recycle, "_mark_done", crash_done)
    with pytest.raises(RuntimeError):
        recycle.move(library, source, op_id="op-moving")
    monkeypatch.undo()

    destination = recycle.find(library, "op-moving")
    assert destination is not None
    assert destination.is_file()
    manifest = json.loads(
        destination.with_name(destination.name + recycle.MANIFEST_SUFFIX).read_text(
            encoding="utf-8"
        )
    )
    assert manifest["state"] == "moving"


def _slow_crashing_move(
    library_text: str,
    source_text: str,
    ready: multiprocessing.Event,
    proceed: multiprocessing.Event,
) -> None:
    library = Path(library_text)
    source = Path(source_text)
    original_write = recycle._write_manifest

    def write_then_pause(
        recycle_fd: int, manifest_name: str, payload: dict[str, object]
    ) -> None:
        original_write(recycle_fd, manifest_name, payload)
        if payload.get("state") == "moving":
            ready.set()
            proceed.wait(10)

    def rename_then_crash(
        parent_fd: int, name: str, recycle_fd: int, dest_name: str
    ) -> None:
        os.rename(name, dest_name, src_dir_fd=parent_fd, dst_dir_fd=recycle_fd)
        raise RuntimeError("crash after rename before done")

    recycle._write_manifest = write_then_pause  # type: ignore[assignment]
    recycle._rename_data = rename_then_crash  # type: ignore[assignment]
    try:
        recycle.move(library, source)
    except RuntimeError:
        pass


def _reconcile_child(library_text: str, started: multiprocessing.Event, result: Any) -> None:
    started.set()
    result.put(recycle.reconcile(Path(library_text)))


def test_lock_serializes_reconcile_and_move_across_processes(tmp_path: Path) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"audio-bytes")
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    proceed = ctx.Event()
    started = ctx.Event()
    result: Any = ctx.Queue()

    mover = ctx.Process(
        target=_slow_crashing_move,
        args=(str(library), str(source), ready, proceed),
    )
    reconciler = ctx.Process(
        target=_reconcile_child,
        args=(str(library), started, result),
    )
    mover.start()
    try:
        assert ready.wait(10)
        reconciler.start()
        assert started.wait(10)
        time.sleep(0.3)
        proceed.set()
        mover.join(15)
        reconciler.join(15)
        assert mover.exitcode == 0
        assert reconciler.exitcode == 0
        assert result.get(timeout=5) == 1
    finally:
        proceed.set()
        for proc in (mover, reconciler):
            if proc.is_alive():
                proc.kill()
            proc.join(5)

    entries = [
        entry
        for entry in (library / ".recycle").iterdir()
        if entry.name != recycle.LOCK_NAME
    ]
    manifests = [entry for entry in entries if entry.name.endswith(".json")]
    data = [entry for entry in entries if not entry.name.endswith(".json")]
    assert len(data) == 1
    assert len(manifests) == 1
    assert data[0].read_bytes() == b"audio-bytes"
    assert not source.exists()
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest["state"] == "done"


def test_move_with_op_id_is_idempotent_and_leaves_replacement(tmp_path: Path) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")

    destination = recycle.move(library, source, op_id="op-idem")
    _write(source, b"new-audio")

    again = recycle.move(library, source, op_id="op-idem")

    assert again == destination
    assert source.read_bytes() == b"new-audio"
    assert destination.read_bytes() == b"old-audio"
    data = [
        entry
        for entry in (library / ".recycle").iterdir()
        if entry.name != recycle.LOCK_NAME and not entry.name.endswith(".json")
    ]
    assert data == [destination]


def test_find_returns_none_for_intent_only_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")

    def crash_rename(parent_fd: int, name: str, recycle_fd: int, dest_name: str) -> None:
        raise RuntimeError("crash after intent")

    monkeypatch.setattr(recycle, "_rename_data", crash_rename)
    with pytest.raises(RuntimeError):
        recycle.move(library, source, op_id="op-intent")
    monkeypatch.undo()

    manifest_path = next((library / ".recycle").glob("*.json"))
    assert recycle.find(library, "op-intent") is None
    assert manifest_path.exists()
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["state"] == "moving"

    assert recycle.reconcile(library) == 1
    assert not manifest_path.exists()
    assert source.read_bytes() == b"old-audio"


def test_preserve_copy_hard_links_source_and_keeps_it_in_place(tmp_path: Path) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Album" / "01 - Song.flac", b"old-audio")
    now = datetime(2026, 4, 5, 6, 7, 8, tzinfo=UTC)

    destination = recycle.preserve_copy(
        source, "upgrade:1:track:42", library_root=library, now=now
    )

    assert source.is_file()
    assert source.read_bytes() == b"old-audio"
    assert destination.parent == library / ".recycle"
    assert destination.read_bytes() == b"old-audio"
    assert os.stat(source).st_ino == os.stat(destination).st_ino
    assert recycle.find(library, "upgrade:1:track:42") == destination
    manifest_path = destination.with_name(destination.name + recycle.MANIFEST_SUFFIX)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["state"] == "done"
    assert manifest["op_id"] == "upgrade:1:track:42"
    assert manifest["original_path"] == "Artist/Album/01 - Song.flac"
    assert manifest["recycled_at"] == now.isoformat()


def test_preserve_copy_is_idempotent_and_conflicts_on_different_content(
    tmp_path: Path,
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")

    destination = recycle.preserve_copy(
        source, "upgrade:1:track:7", library_root=library
    )
    again = recycle.preserve_copy(
        source, "upgrade:1:track:7", library_root=library
    )

    assert again == destination
    source.unlink()
    _write(source, b"different-audio")
    with pytest.raises(recycle.RecycleConflict):
        recycle.preserve_copy(source, "upgrade:1:track:7", library_root=library)
    assert destination.read_bytes() == b"old-audio"
    assert source.read_bytes() == b"different-audio"


def test_preserve_copy_idempotent_fsyncs_files_and_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")
    destination = recycle.preserve_copy(
        source, "upgrade:1:track:8", library_root=library
    )
    manifest_path = destination.with_name(destination.name + recycle.MANIFEST_SUFFIX)
    recycle_dir = destination.parent
    original_fsync = os.fsync
    snapshots: list[tuple[bool, int]] = []

    def spy_fsync(fd: int) -> None:
        info = os.fstat(fd)
        snapshots.append((stat.S_ISDIR(info.st_mode), info.st_ino))
        original_fsync(fd)

    monkeypatch.setattr(recycle.os, "fsync", spy_fsync)

    again = recycle.preserve_copy(
        source, "upgrade:1:track:8", library_root=library
    )

    assert again == destination
    assert (False, os.stat(destination).st_ino) in snapshots
    assert (False, os.stat(manifest_path).st_ino) in snapshots
    assert (True, os.stat(recycle_dir).st_ino) in snapshots


def test_preserve_copy_idempotent_directory_fsync_error_propagates_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")
    destination = recycle.preserve_copy(
        source, "upgrade:1:track:10", library_root=library
    )
    manifest_path = destination.with_name(destination.name + recycle.MANIFEST_SUFFIX)
    recycle_dir = destination.parent
    recycle_inode = os.stat(recycle_dir).st_ino
    original_fsync = os.fsync
    failed = {"once": False}

    def failing_directory_fsync(fd: int) -> None:
        info = os.fstat(fd)
        if (
            not failed["once"]
            and stat.S_ISDIR(info.st_mode)
            and info.st_ino == recycle_inode
        ):
            failed["once"] = True
            raise OSError(errno.EIO, "recycle directory fsync failed")
        original_fsync(fd)

    monkeypatch.setattr(recycle.os, "fsync", failing_directory_fsync)
    with pytest.raises(OSError):
        recycle.preserve_copy(source, "upgrade:1:track:10", library_root=library)
    assert failed["once"] is True

    snapshots: list[tuple[bool, int]] = []

    def spy_fsync(fd: int) -> None:
        info = os.fstat(fd)
        snapshots.append((stat.S_ISDIR(info.st_mode), info.st_ino))
        original_fsync(fd)

    monkeypatch.setattr(recycle.os, "fsync", spy_fsync)
    again = recycle.preserve_copy(
        source, "upgrade:1:track:10", library_root=library
    )

    assert again == destination
    assert (False, os.stat(destination).st_ino) in snapshots
    assert (False, os.stat(manifest_path).st_ino) in snapshots
    assert (True, recycle_inode) in snapshots


def test_preserve_copy_idempotent_ignores_einval_directory_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")
    destination = recycle.preserve_copy(
        source, "upgrade:1:track:11", library_root=library
    )
    recycle_inode = os.stat(destination.parent).st_ino
    original_fsync = os.fsync

    def einval_directory_fsync(fd: int) -> None:
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode) and info.st_ino == recycle_inode:
            raise OSError(errno.EINVAL, "directory fsync unsupported")
        original_fsync(fd)

    monkeypatch.setattr(recycle.os, "fsync", einval_directory_fsync)
    assert (
        recycle.preserve_copy(
            source, "upgrade:1:track:11", library_root=library
        )
        == destination
    )


@pytest.mark.parametrize(
    "link_errno", [errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EMLINK]
)
def test_preserve_copy_falls_back_to_copy_when_hard_link_fails(
    link_errno: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")

    def failing_link(*args: Any, **kwargs: Any) -> None:
        raise OSError(link_errno, "hard link unavailable")

    monkeypatch.setattr(recycle.os, "link", failing_link)

    destination = recycle.preserve_copy(
        source, "upgrade:1:file:abc", library_root=library
    )

    assert source.is_file()
    assert source.read_bytes() == b"old-audio"
    assert destination.is_file()
    assert destination.read_bytes() == b"old-audio"
    source.unlink()
    _write(source, b"new-audio")
    assert destination.read_bytes() == b"old-audio"
    manifest_path = destination.with_name(destination.name + recycle.MANIFEST_SUFFIX)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["state"] == "done"
    assert manifest["op_id"] == "upgrade:1:file:abc"


def test_preserve_copy_entry_supports_find_and_purge(tmp_path: Path) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")
    old_now = datetime(2026, 1, 1, tzinfo=UTC)

    destination = recycle.preserve_copy(
        source, "upgrade:1:track:9", library_root=library, now=old_now
    )

    assert recycle.find(library, "upgrade:1:track:9") == destination
    assert recycle.purge(library, 14, now=old_now + timedelta(days=30)) == 1
    assert not destination.exists()
    assert source.read_bytes() == b"old-audio"


def test_preserve_copy_tolerates_fchmod_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")

    def failing_link(*args: Any, **kwargs: Any) -> None:
        raise OSError(errno.EPERM, "hard link unavailable")

    def failing_fchmod(fd: int, mode: int) -> None:
        raise PermissionError(errno.EPERM, "chmod denied")

    monkeypatch.setattr(recycle.os, "link", failing_link)
    monkeypatch.setattr(recycle.os, "fchmod", failing_fchmod)
    with caplog.at_level(logging.WARNING, logger="musicbuddy.core.recycle"):
        destination = recycle.preserve_copy(
            source, "upgrade:1:file:chmod", library_root=library
        )

    assert destination.read_bytes() == b"old-audio"
    warnings = [
        record
        for record in caplog.records
        if "could not set permissions on" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "the filesystem manages them" in warnings[0].getMessage()


def test_preserve_copy_propagates_other_fchmod_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")

    def failing_link(*args: Any, **kwargs: Any) -> None:
        raise OSError(errno.EPERM, "hard link unavailable")

    def failing_fchmod(fd: int, mode: int) -> None:
        raise OSError(errno.EIO, "io error")

    monkeypatch.setattr(recycle.os, "link", failing_link)
    monkeypatch.setattr(recycle.os, "fchmod", failing_fchmod)
    with pytest.raises(OSError):
        recycle.preserve_copy(source, "upgrade:1:file:chmod-io", library_root=library)


def test_move_tolerates_unsupported_directory_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")
    original_fsync = os.fsync

    def tolerant_fsync(fd: int) -> None:
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            raise OSError(errno.ENOTSUP, "directory fsync unsupported")
        original_fsync(fd)

    monkeypatch.setattr(recycle.os, "fsync", tolerant_fsync)
    destination = recycle.move(library, source)

    assert destination.is_file()
    assert destination.read_bytes() == b"old-audio"
    assert not source.exists()


def test_preserve_copy_propagates_fchmod_eacces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")

    def failing_link(*args: Any, **kwargs: Any) -> None:
        raise OSError(errno.EPERM, "hard link unavailable")

    def failing_fchmod(fd: int, mode: int) -> None:
        raise PermissionError(errno.EACCES, "permission denied")

    monkeypatch.setattr(recycle.os, "link", failing_link)
    monkeypatch.setattr(recycle.os, "fchmod", failing_fchmod)
    with pytest.raises(PermissionError):
        recycle.preserve_copy(
            source, "upgrade:1:file:chmod-eacces", library_root=library
        )


def test_move_bounds_long_utf8_name_and_keeps_original_path(
    tmp_path: Path,
) -> None:
    library = tmp_path / "library"
    name = "\u00e9" * 120
    assert len(name.encode("utf-8")) == 240
    source = _write(library / "Artist" / name, b"audio-bytes")
    now = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)

    destination = recycle.move(
        library, source, now=now, op_id="long-move"
    )

    assert len(os.fsencode(destination.name)) <= 255
    manifest_path = destination.with_name(
        destination.name + recycle.MANIFEST_SUFFIX
    )
    assert len(os.fsencode(manifest_path.name)) <= 255
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["original_path"] == f"Artist/{name}"
    assert recycle.find(library, "long-move") == destination
    assert destination.read_bytes() == b"audio-bytes"
    assert recycle.purge(library, 14, now=now + timedelta(days=30)) == 1
    assert not destination.exists()
    assert not manifest_path.exists()


def test_preserve_copy_bounds_long_name_for_copy_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    name = "\u00e9" * 120
    assert len(name.encode("utf-8")) == 240
    source = _write(library / "Artist" / name, b"old-audio")
    now = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)

    def failing_link(*args: Any, **kwargs: Any) -> None:
        raise OSError(errno.EPERM, "hard link unavailable")

    monkeypatch.setattr(recycle.os, "link", failing_link)
    destination = recycle.preserve_copy(
        source, "long-preserve", library_root=library, now=now
    )

    assert len(os.fsencode(destination.name)) <= 255
    manifest_path = destination.with_name(
        destination.name + recycle.MANIFEST_SUFFIX
    )
    assert len(os.fsencode(manifest_path.name)) <= 255
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["original_path"] == f"Artist/{name}"
    assert recycle.find(library, "long-preserve") == destination
    assert destination.read_bytes() == b"old-audio"
    assert source.read_bytes() == b"old-audio"
    assert recycle.purge(library, 14, now=now + timedelta(days=30)) == 1
    assert not destination.exists()
    assert not manifest_path.exists()


def test_move_propagates_ebadf_directory_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")
    original_fsync = os.fsync

    def failing_fsync(fd: int) -> None:
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            raise OSError(errno.EBADF, "bad file descriptor")
        original_fsync(fd)

    monkeypatch.setattr(recycle.os, "fsync", failing_fsync)
    with pytest.raises(OSError) as excinfo:
        recycle.move(library, source)

    assert excinfo.value.errno == errno.EBADF


def test_file_version_is_read_only_and_move_accepts_matching_version(
    tmp_path: Path,
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"audio-bytes")

    version = recycle.file_version(library, source)

    assert re.fullmatch(r"[0-9a-f]{64}", version)
    assert not (library / ".recycle").exists()
    destination = recycle.move(library, source, expected_version=version)
    assert destination.read_bytes() == b"audio-bytes"
    assert not source.exists()


@pytest.mark.parametrize("replace", [True, False])
def test_move_rejects_stale_file_version_and_keeps_new_file(
    tmp_path: Path, replace: bool
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")
    version = recycle.file_version(library, source)

    if replace:
        source.unlink()
    source.write_bytes(b"new-audio-longer")

    with pytest.raises(ValueError):
        recycle.move(library, source, expected_version=version)

    assert source.read_bytes() == b"new-audio-longer"
    entries = [
        entry
        for entry in (library / ".recycle").iterdir()
        if entry.name != recycle.LOCK_NAME and not entry.name.endswith(".json")
    ]
    assert entries == []


def test_move_rechecks_file_version_before_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")
    version = recycle.file_version(library, source)
    original_write = recycle._write_manifest

    def write_then_replace(
        recycle_fd: int, manifest_name: str, payload: dict[str, object]
    ) -> None:
        original_write(recycle_fd, manifest_name, payload)
        if payload.get("state") == "moving":
            source.unlink()
            source.write_bytes(b"replacement-audio")

    monkeypatch.setattr(recycle, "_write_manifest", write_then_replace)
    with pytest.raises(ValueError):
        recycle.move(library, source, expected_version=version)

    assert source.read_bytes() == b"replacement-audio"
    data = [
        entry
        for entry in (library / ".recycle").iterdir()
        if entry.name != recycle.LOCK_NAME and not entry.name.endswith(".json")
    ]
    assert data == []


def test_move_conflict_after_rename_restores_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")
    version = recycle.file_version(library, source)
    original_rename = recycle._rename_data

    def swap_then_rename(
        parent_fd: int, name: str, recycle_fd: int, dest_name: str
    ) -> None:
        source.unlink()
        source.write_bytes(b"replacement-audio")
        original_rename(parent_fd, name, recycle_fd, dest_name)

    monkeypatch.setattr(recycle, "_rename_data", swap_then_rename)
    with pytest.raises(ValueError):
        recycle.move(library, source, expected_version=version)

    assert source.read_bytes() == b"replacement-audio"
    entries = [
        entry
        for entry in (library / ".recycle").iterdir()
        if entry.name != recycle.LOCK_NAME
    ]
    assert entries == []


def test_move_conflict_after_rename_records_conflict_when_source_recreated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")
    version = recycle.file_version(library, source)
    old_now = datetime(2026, 1, 1, tzinfo=UTC)
    original_rename = recycle._rename_data

    def swap_recreate_and_rename(
        parent_fd: int, name: str, recycle_fd: int, dest_name: str
    ) -> None:
        source.unlink()
        source.write_bytes(b"replacement-audio")
        original_rename(parent_fd, name, recycle_fd, dest_name)
        source.write_bytes(b"recreated-audio")

    monkeypatch.setattr(recycle, "_rename_data", swap_recreate_and_rename)
    with pytest.raises(ValueError):
        recycle.move(library, source, expected_version=version, now=old_now)

    assert source.read_bytes() == b"recreated-audio"
    entries = list((library / ".recycle").iterdir())
    data = [
        entry
        for entry in entries
        if entry.name != recycle.LOCK_NAME and not entry.name.endswith(".json")
    ]
    manifests = [
        entry
        for entry in entries
        if entry.name != recycle.LOCK_NAME and entry.name.endswith(".json")
    ]
    assert len(data) == 1
    assert len(manifests) == 1
    assert data[0].read_bytes() == b"replacement-audio"
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest["state"] == "conflict"

    assert recycle.reconcile(library) == 0
    assert data[0].is_file()
    assert manifests[0].is_file()
    assert recycle.purge(
        library, 14, now=old_now + timedelta(days=30)
    ) == 0
    assert data[0].is_file()
    assert manifests[0].is_file()


def test_move_with_version_rejects_directory(tmp_path: Path) -> None:
    library = tmp_path / "library"
    directory = library / "Artist" / "Album"
    directory.mkdir(parents=True)

    with pytest.raises(ValueError):
        recycle.file_version(library, directory)
    with pytest.raises(ValueError):
        recycle.move(library, directory, expected_version="0" * 64)

    assert directory.is_dir()


def test_file_version_rejects_symlinks_and_traversal(tmp_path: Path) -> None:
    library = tmp_path / "library"
    outside = tmp_path / "outside"
    target = _write(outside / "Song.flac", b"audio")
    _write(library / "Artist" / "Real.flac", b"audio")

    link = library / "Artist" / "Link.flac"
    link.symlink_to(target)
    with pytest.raises(ValueError):
        recycle.file_version(library, link)

    with pytest.raises(ValueError):
        recycle.file_version(library, target)
    with pytest.raises(ValueError):
        recycle.file_version(library, library / ".." / "outside" / "Song.flac")
    with pytest.raises(ValueError):
        recycle.file_version(library, library / ".recycle" / "old.flac")
    with pytest.raises(ValueError):
        recycle.file_version(library, library)

    outside_dir = tmp_path / "outside-dir"
    outside_file = _write(outside_dir / "Song.flac", b"audio")
    (library / "Linked").symlink_to(outside_dir, target_is_directory=True)
    with pytest.raises(OSError):
        recycle.file_version(library, library / "Linked" / "Song.flac")
    assert outside_file.exists()


def test_move_with_version_keeps_op_id_idempotency(tmp_path: Path) -> None:
    library = tmp_path / "library"
    source = _write(library / "Artist" / "Song.flac", b"old-audio")
    version = recycle.file_version(library, source)

    destination = recycle.move(
        library, source, op_id="op-versioned", expected_version=version
    )
    _write(source, b"replacement-audio")

    again = recycle.move(
        library, source, op_id="op-versioned", expected_version=version
    )

    assert again == destination
    assert destination.read_bytes() == b"old-audio"
    assert source.read_bytes() == b"replacement-audio"

def test_purge_keep_predicate_protects_selected_manifest(tmp_path: Path) -> None:
    library = tmp_path / "library"
    now = datetime(2026, 6, 1, tzinfo=UTC)
    kept_source = _write(library / "Artist" / "Kept.flac", b"kept")
    kept = recycle.move(
        library, kept_source, op_id="resync:7:1", now=now - timedelta(days=30)
    )
    other_source = _write(library / "Artist" / "Other.flac", b"other")
    other = recycle.move(
        library, other_source, op_id="resync:8:1", now=now - timedelta(days=30)
    )

    purged = recycle.purge(
        library,
        14,
        now=now,
        keep=lambda manifest: str(manifest.get("op_id") or "").startswith(
            "resync:7:"
        ),
    )

    assert purged == 1
    assert kept.exists()
    assert not other.exists()
