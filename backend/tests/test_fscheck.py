from __future__ import annotations

import errno
import os
import stat
import types
from pathlib import Path
from typing import Any

import pytest

from musicbuddy import cli


def _fake_settings(library: Path, staging: Path) -> Any:
    return types.SimpleNamespace(
        library_path=str(library),
        staging_path=str(staging),
    )


def test_fscheck_default_paths_test_library_and_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    library = tmp_path / "library"
    staging = tmp_path / "staging"
    library.mkdir()
    staging.mkdir()
    monkeypatch.setattr(
        cli, "load_settings", lambda: _fake_settings(library, staging)
    )

    assert cli.main(["fscheck"]) == 0

    output = capsys.readouterr().out
    assert f"Filesystem check: {library}" in output
    assert f"Filesystem check: {staging}" in output
    for label in (
        "create+write+file fsync",
        "chmod",
        "owner uid:gid",
        "hard link",
        "rename",
        "renameat2 NOREPLACE",
        "renameat2 EXCHANGE",
        "directory fsync",
        "cross-device (staging -> library)",
    ):
        assert (
            sum(1 for line in output.splitlines() if line.startswith(f"{label} "))
            == 2
        )
    assert "OK" in output
    assert list(library.iterdir()) == []
    assert list(staging.iterdir()) == []


def test_fscheck_explicit_path_checks_only_that_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    library = tmp_path / "library"
    library.mkdir()
    staging = tmp_path / "staging"
    monkeypatch.setattr(
        cli, "load_settings", lambda: _fake_settings(library, staging)
    )

    assert cli.main(["fscheck", str(library)]) == 0

    output = capsys.readouterr().out
    assert output.count(f"Filesystem check: {library}") == 1
    assert f"Filesystem check: {staging}" not in output
    assert list(library.iterdir()) == []


def test_fscheck_tolerates_unsupported_chmod(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    library = tmp_path / "library"
    library.mkdir()

    def denied_chmod(path: Path, mode: int) -> None:
        raise PermissionError(errno.EPERM, "chmod denied", str(path))

    monkeypatch.setattr(cli.os, "chmod", denied_chmod)
    monkeypatch.setattr(
        cli, "load_settings", lambda: _fake_settings(library, library)
    )

    assert cli.main(["fscheck", str(library)]) == 0
    output = capsys.readouterr().out
    assert "UNSUPPORTED" in output
    assert "EPERM" in output
    assert list(library.iterdir()) == []


def test_fscheck_reports_failed_file_fsync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    library = tmp_path / "library"
    library.mkdir()

    def failing_fsync(fd: int) -> None:
        raise OSError(errno.EIO, "fsync failed")

    monkeypatch.setattr(cli.os, "fsync", failing_fsync)
    monkeypatch.setattr(
        cli, "load_settings", lambda: _fake_settings(library, library)
    )

    assert cli.main(["fscheck", str(library)]) == 1
    output = capsys.readouterr().out
    assert "FAIL" in output
    assert "EIO" in output
    assert list(library.iterdir()) == []


def test_fscheck_tolerates_unsupported_directory_fsync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    library = tmp_path / "library"
    library.mkdir()
    original_fsync = os.fsync

    def tolerant_fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "directory fsync unsupported")
        original_fsync(fd)

    monkeypatch.setattr(cli.os, "fsync", tolerant_fsync)
    monkeypatch.setattr(
        cli, "load_settings", lambda: _fake_settings(library, library)
    )

    assert cli.main(["fscheck", str(library)]) == 0
    output = capsys.readouterr().out
    assert "directory fsync" in output
    assert "UNSUPPORTED" in output
    assert "EINVAL" in output
    assert list(library.iterdir()) == []


def test_fscheck_tolerates_hard_link_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    library = tmp_path / "library"
    library.mkdir()

    def failing_link(*args: Any, **kwargs: Any) -> None:
        raise OSError(errno.EPERM, "hard link unavailable")

    monkeypatch.setattr(cli.os, "link", failing_link)
    monkeypatch.setattr(
        cli, "load_settings", lambda: _fake_settings(library, library)
    )

    assert cli.main(["fscheck", str(library)]) == 0
    output = capsys.readouterr().out
    assert "hard link" in output
    assert "UNSUPPORTED" in output
    assert "EPERM" in output
    assert list(library.iterdir()) == []


def test_fscheck_reports_chmod_eacces_as_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    library = tmp_path / "library"
    library.mkdir()

    def denied_chmod(path: Path, mode: int) -> None:
        raise PermissionError(errno.EACCES, "permission denied", str(path))

    monkeypatch.setattr(cli.os, "chmod", denied_chmod)
    monkeypatch.setattr(
        cli, "load_settings", lambda: _fake_settings(library, library)
    )

    assert cli.main(["fscheck", str(library)]) == 1
    output = capsys.readouterr().out
    assert "FAIL" in output
    assert "EACCES" in output
    assert list(library.iterdir()) == []


def test_fscheck_owner_mismatch_is_info_and_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    library = tmp_path / "library"
    library.mkdir()
    current_uid = os.getuid()
    monkeypatch.setattr(cli.os, "getuid", lambda: current_uid + 1)
    monkeypatch.setattr(
        cli, "load_settings", lambda: _fake_settings(library, library)
    )

    assert cli.main(["fscheck", str(library)]) == 0
    output = capsys.readouterr().out
    owner_lines = [
        line
        for line in output.splitlines()
        if line.startswith("owner uid:gid ")
    ]
    assert len(owner_lines) == 1
    assert " INFO " in owner_lines[0]
    assert "FAIL" not in owner_lines[0]
    assert list(library.iterdir()) == []
