from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import shlex
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
from mutagen.flac import FLAC

from musicbuddy.core.recycle import LOCK_NAME
from musicbuddy.pipeline import audio


def _ffmpeg(args: list[str]) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
        check=True,
    )


def _make_flac(path: Path, *, channels: int = 2, frequency: int = 440) -> Path:
    _ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={frequency}:duration=0.25:sample_rate=44100",
            "-ac",
            str(channels),
            "-c:a",
            "flac",
            str(path),
        ]
    )
    return path


def _make_alac(path: Path, *, channels: int = 2) -> Path:
    _ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=330:duration=0.25:sample_rate=48000",
            "-ac",
            str(channels),
            "-c:a",
            "alac",
            str(path),
        ]
    )
    return path


def _make_aac(path: Path) -> Path:
    _ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=550:duration=0.25:sample_rate=44100",
            "-ac",
            "2",
            "-c:a",
            "aac",
            str(path),
        ]
    )
    return path


def _make_jpeg(path: Path) -> bytes:
    _ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=4x4",
            "-frames:v",
            "1",
            str(path),
        ]
    )
    return path.read_bytes()


def _probe(path: Path) -> dict[str, Any]:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_name,channels,sample_rate",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(result.stdout)
    streams = data.get("streams", [])
    assert streams
    return dict(streams[0])


def _decoded_sha256(path: Path) -> str:
    result = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-f",
            "s32le",
            "-acodec",
            "pcm_s32le",
            "-",
        ],
        check=True,
        capture_output=True,
    )
    return hashlib.sha256(result.stdout).hexdigest()


def _metadata(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "albumartist": "Test Artist",
        "album": "Test Album",
        "year": 2021,
        "disc": 1,
        "discs": 2,
        "track": 3,
        "title": "Test Track",
        "artists": ["Test Artist", "Featured Guest"],
        "artist": "Test Artist",
        "isrc": "USABC1234567",
        "barcode": "0123456789012",
        "explicit": True,
        "compilation": False,
        "label": "Test Label",
        "tidal_track_id": 123456,
        "tidal_album_id": 654321,
        "musicbrainz_albumid": "11111111-1111-1111-1111-111111111111",
        "musicbrainz_albumartistid": "22222222-2222-2222-2222-222222222222",
        "musicbrainz_artistid": ["33333333-3333-3333-3333-333333333333"],
        "musicbrainz_trackid": "44444444-4444-4444-4444-444444444444",
        "musicbrainz_recordingid": "55555555-5555-5555-5555-555555555555",
        "musicbrainz_releasegroupid": "66666666-6666-6666-6666-666666666666",
    }
    data.update(overrides)
    return data


@pytest.fixture(scope="module")
def sources(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("audio-sources")
    return {
        "flac": _make_flac(root / "source.flac"),
        "mono_flac": _make_flac(root / "mono.flac", channels=1),
        "alac": _make_alac(root / "source.m4a"),
        "aac": _make_aac(root / "lossy.m4a"),
        "corrupt": (root / "corrupt.flac"),
        "cover": root / "cover-src.jpg",
    }


@pytest.fixture(scope="module")
def cover_bytes(sources: dict[str, Path]) -> bytes:
    return _make_jpeg(sources["cover"])


def _fix_corrupt(sources: dict[str, Path]) -> Path:
    path = sources["corrupt"]
    if not path.exists():
        path.write_bytes(b"not really an audio file")
    return path


def test_process_track_flac_tags_and_cover(
    sources: dict[str, Path], cover_bytes: bytes, tmp_path: Path
) -> None:
    source = sources["flac"]
    target = tmp_path / "library" / "disc" / "03 - Test Track.flac"
    metadata = _metadata()
    audio.process_track(source, target, metadata, cover=cover_bytes)

    assert target.is_file()
    probed = _probe(target)
    assert probed["codec_name"] == "flac"
    assert probed["channels"] == 2
    assert _decoded_sha256(target) == _decoded_sha256(source)
    flac = FLAC(target)
    assert flac["title"] == ["Test Track"]
    assert flac["album"] == ["Test Album"]
    assert flac["albumartist"] == ["Test Artist"]
    assert flac["artist"] == ["Test Artist"]
    assert sorted(flac["artists"]) == ["Featured Guest", "Test Artist"]
    assert flac["date"] == ["2021"]
    assert flac["tracknumber"] == ["3"]
    assert flac["discnumber"] == ["1"]
    assert flac["disctotal"] == ["2"]
    assert flac["isrc"] == ["USABC1234567"]
    assert flac["barcode"] == ["0123456789012"]
    assert flac["label"] == ["Test Label"]
    assert flac["explicit"] == ["1"]
    assert flac["compilation"] == ["0"]
    assert flac["tidal_track_id"] == ["123456"]
    assert flac["tidal_album_id"] == ["654321"]
    assert flac["musicbrainz_albumid"] == ["11111111-1111-1111-1111-111111111111"]
    assert flac["musicbrainz_albumartistid"] == ["22222222-2222-2222-2222-222222222222"]
    assert flac["musicbrainz_artistid"] == ["33333333-3333-3333-3333-333333333333"]
    assert flac["musicbrainz_trackid"] == ["44444444-4444-4444-4444-444444444444"]
    assert flac["musicbrainz_recordingid"] == ["55555555-5555-5555-5555-555555555555"]
    assert flac["musicbrainz_releasegroupid"] == ["66666666-6666-6666-6666-666666666666"]
    assert "encoder" not in [key.lower() for key in flac.tags.keys()]
    assert len(flac.pictures) == 1
    picture = flac.pictures[0]
    assert picture.mime == "image/jpeg"
    assert picture.data == cover_bytes
    assert (target.parent / "cover.jpg").read_bytes() == cover_bytes
    # No temp files left beside the finished track.
    assert sorted(p.name for p in target.parent.iterdir()) == ["03 - Test Track.flac", "cover.jpg"]


def test_process_track_compilation_forces_various_artists(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    target = tmp_path / "comp.flac"
    metadata = _metadata(
        compilation=True,
        albumartist="Original Artist",
        artists=["Artist One", "Artist Two"],
        artist="Artist One",
        explicit=False,
    )
    audio.process_track(sources["flac"], target, metadata)
    flac = FLAC(target)
    assert flac["albumartist"] == ["Various Artists"]
    assert flac["compilation"] == ["1"]
    assert sorted(flac["artists"]) == ["Artist One", "Artist Two"]
    assert flac["explicit"] == ["0"]
    assert flac.pictures == []
    assert not (tmp_path / "cover.jpg").exists()


def test_process_track_alac_to_flac_is_bit_perfect(
    sources: dict[str, Path], cover_bytes: bytes, tmp_path: Path
) -> None:
    source = sources["alac"]
    assert _probe(source)["codec_name"] == "alac"
    target = tmp_path / "converted" / "track.flac"
    metadata = _metadata(artists=["Solo Artist"], artist="Solo Artist")
    audio.process_track(source, target, metadata, cover=cover_bytes)

    probed = _probe(target)
    assert probed["codec_name"] == "flac"
    assert probed["channels"] == 2
    assert probed["sample_rate"] == _probe(source)["sample_rate"]
    assert _decoded_sha256(target) == _decoded_sha256(source)
    flac = FLAC(target)
    assert flac["title"] == ["Test Track"]
    assert flac["artists"] == ["Solo Artist"]
    assert len(flac.pictures) == 1


def test_process_track_rejects_lossy_and_leaves_no_target(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    target = tmp_path / "lossy" / "track.flac"
    with pytest.raises(audio.AudioProcessingError):
        audio.process_track(sources["aac"], target, _metadata())
    assert not target.exists()
    assert not target.parent.exists() or list(target.parent.iterdir()) == []


def test_process_track_rejects_mono_and_keeps_existing_target(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    target = tmp_path / "mono.flac"
    target.write_bytes(b"existing")
    with pytest.raises(audio.AudioProcessingError):
        audio.process_track(sources["mono_flac"], target, _metadata())
    assert target.read_bytes() == b"existing"


def test_process_track_rejects_corrupt_source(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    corrupt = _fix_corrupt(sources)
    target = tmp_path / "corrupt-out.flac"
    with pytest.raises(audio.AudioProcessingError):
        audio.process_track(corrupt, target, _metadata())
    assert not target.exists()


def test_process_track_missing_source_raises(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    with pytest.raises(audio.AudioProcessingError):
        audio.process_track(tmp_path / "missing.flac", tmp_path / "out.flac", _metadata())


def test_process_track_validates_required_metadata_before_touching_target(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    metadata = _metadata()
    metadata.pop("title")
    target = tmp_path / "out.flac"
    with pytest.raises(ValueError):
        audio.process_track(sources["flac"], target, metadata)
    assert not target.exists()


def test_process_track_preserves_target_and_cover_modes(
    sources: dict[str, Path],
    cover_bytes: bytes,
    tmp_path: Path,
) -> None:
    source = sources["flac"]
    target = tmp_path / "library" / "track.flac"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old-target")
    target.chmod(0o640)
    cover = target.parent / "cover.jpg"
    cover.write_bytes(b"old-cover")
    cover.chmod(0o604)

    audio.process_track(source, target, _metadata(), cover=cover_bytes)

    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert stat.S_IMODE(cover.stat().st_mode) == 0o604

    new_target = tmp_path / "new" / "fresh.flac"
    audio.process_track(source, new_target, _metadata(), cover=cover_bytes)
    assert stat.S_IMODE(new_target.stat().st_mode) == 0o644
    new_cover = new_target.parent / "cover.jpg"
    assert stat.S_IMODE(new_cover.stat().st_mode) == 0o644


def test_process_track_propagates_temp_fchmod_eacces(
    sources: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "track.flac"
    target.write_bytes(b"existing")

    def denied_fchmod(fd: int, mode: int) -> None:
        raise PermissionError(errno.EACCES, "permission denied")

    monkeypatch.setattr(audio.os, "fchmod", denied_fchmod)
    with pytest.raises(PermissionError):
        audio.process_track(sources["flac"], target, _metadata())

    assert target.read_bytes() == b"existing"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["track.flac"]


def test_process_track_tolerates_temp_fchmod_eperm(
    sources: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "track.flac"

    def unsupported_fchmod(fd: int, mode: int) -> None:
        raise PermissionError(errno.EPERM, "chmod not permitted")

    monkeypatch.setattr(audio.os, "fchmod", unsupported_fchmod)
    audio.process_track(sources["flac"], target, _metadata())

    assert target.is_file()


def _write_fake_rsgain(bin_dir: Path, body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "rsgain"
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(0o755)
    return script


def _write_script(bin_dir: Path, name: str, body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / name
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(0o755)
    return script


def _make_staged(root: Path) -> Path:
    staged = root / "staged"
    staged.mkdir()
    (staged / "01 - One.flac").write_bytes(b"flac-one")
    (staged / "cover.jpg").write_bytes(b"jpeg-cover")
    sub = staged / "extras"
    sub.mkdir()
    (sub / "notes.txt").write_bytes(b"notes")
    (staged / "01 - One.flac").chmod(0o600)
    (staged / "cover.jpg").chmod(0o666)
    sub.chmod(0o700)
    return staged


def _perms(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_publish_album_copies_atomically_with_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Artist" / "Album (2021)"

    audio.publish_album(staged, destination)

    assert destination.is_dir()
    assert _perms(destination) == 0o755
    assert _perms(destination / "extras") == 0o755
    assert _perms(destination / "01 - One.flac") == 0o644
    assert _perms(destination / "cover.jpg") == 0o644
    assert _perms(destination / "extras" / "notes.txt") == 0o644
    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert (destination / "extras" / "notes.txt").read_bytes() == b"notes"
    # Staged source remains intact for retries and hidden temp sibling is gone.
    assert (staged / "01 - One.flac").read_bytes() == b"flac-one"
    assert sorted(p.name for p in destination.parent.iterdir()) == ["Album (2021)"]


def test_publish_album_refuses_existing_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "lib" / "Album"
    destination.mkdir(parents=True)
    sentinel = destination / "keep.txt"
    sentinel.write_text("existing")

    with pytest.raises(FileExistsError):
        audio.publish_album(staged, destination)

    assert sentinel.read_text() == "existing"
    assert sorted(p.name for p in destination.parent.iterdir()) == ["Album"]


def test_publish_album_no_overwrite_race_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    staged = _make_staged(tmp_path)
    parent = tmp_path / "lib"
    destination = parent / "Album"
    real_copy_tree_data = audio.copy_tree_data

    def racing_copy_tree_data(
        src: Path, dst: Path, *args: Any, **kwargs: Any
    ) -> Any:
        result = real_copy_tree_data(src, dst, *args, **kwargs)
        destination.mkdir(parents=True)
        (destination / "winner.txt").write_text("race")
        return result

    monkeypatch.setattr(audio, "copy_tree_data", racing_copy_tree_data)

    with pytest.raises(FileExistsError):
        audio.publish_album(staged, destination)

    assert (destination / "winner.txt").read_text() == "race"
    assert sorted(p.name for p in parent.iterdir()) == ["Album"]


def test_publish_album_rolls_back_copy_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    staged = _make_staged(tmp_path)
    parent = tmp_path / "lib"
    destination = parent / "Album"

    def broken_copy_tree_data(
        src: Path, dst: Path, *args: Any, **kwargs: Any
    ) -> Any:
        Path(dst).mkdir(parents=True)
        (Path(dst) / "partial.flac").write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(audio, "copy_tree_data", broken_copy_tree_data)

    with pytest.raises(OSError):
        audio.publish_album(staged, destination)

    assert not destination.exists()
    assert list(parent.iterdir()) == []


def test_publish_album_invokes_rsgain_on_staged_album(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    log = tmp_path / "rsgain.log"
    _write_fake_rsgain(bin_dir, f'printf "%s\\n" "$@" > {shlex.quote(str(log))}\n')
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    staged = _make_staged(tmp_path)
    destination = tmp_path / "lib" / "Album"

    audio.publish_album(staged, destination)

    recorded = log.read_text().splitlines()
    assert recorded[0] == "easy"
    assert str(staged) in recorded
    assert destination.is_dir()


def test_publish_album_rsgain_failure_aborts_before_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    _write_fake_rsgain(bin_dir, "echo failing >&2\nexit 3\n")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    staged = _make_staged(tmp_path)
    destination = tmp_path / "lib" / "Album"

    with pytest.raises(audio.AudioProcessingError):
        audio.publish_album(staged, destination)

    assert not destination.exists()


def test_publish_album_validates_staged(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        audio.publish_album(tmp_path / "missing", tmp_path / "dest")
    not_dir = tmp_path / "file.flac"
    not_dir.write_bytes(b"x")
    with pytest.raises(NotADirectoryError):
        audio.publish_album(not_dir, tmp_path / "dest")


def test_publish_album_rsgain_missing_is_optional(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audio.shutil, "which", lambda _: None)
    staged = _make_staged(tmp_path)
    destination = tmp_path / "lib" / "Album"
    audio.publish_album(staged, destination)
    assert (destination / "01 - One.flac").is_file()


def test_copy_tree_data_copies_files_without_metadata(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "extras").mkdir(parents=True)
    (source / "01 - One.flac").write_bytes(b"flac-one")
    (source / "extras" / "notes.txt").write_bytes(b"notes")
    destination = tmp_path / "destination"

    audio.copy_tree_data(source, destination)

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert (destination / "extras" / "notes.txt").read_bytes() == b"notes"


def test_copy_tree_data_refuses_symlinks(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    target = source / "real.flac"
    target.write_bytes(b"flac")
    (source / "link.flac").symlink_to(target)

    with pytest.raises(ValueError, match="Symlink"):
        audio.copy_tree_data(source, tmp_path / "destination")


def test_copy_tree_data_requires_directory_source(tmp_path: Path) -> None:
    source = tmp_path / "not-a-dir.flac"
    source.write_bytes(b"flac")

    with pytest.raises(NotADirectoryError):
        audio.copy_tree_data(source, tmp_path / "destination")

    with pytest.raises(FileNotFoundError):
        audio.copy_tree_data(tmp_path / "missing", tmp_path / "destination")


def test_publish_album_tolerates_chmod_permission_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "lib" / "Album"

    def denied_chmod(path: Path, mode: int) -> None:
        raise PermissionError(errno.EPERM, "chmod denied", str(path))

    monkeypatch.setattr(audio.os, "chmod", denied_chmod)
    with caplog.at_level(logging.WARNING, logger="musicbuddy.pipeline.audio"):
        audio.publish_album(staged, destination)

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    warnings = [
        record
        for record in caplog.records
        if "could not set permissions on" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "the filesystem manages them" in warnings[0].getMessage()


def test_chmod_tree_propagates_other_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    (root / "song.flac").write_bytes(b"x")

    def failing_chmod(path: Path, mode: int) -> None:
        raise OSError(errno.EIO, "io error")

    monkeypatch.setattr(audio.os, "chmod", failing_chmod)
    with pytest.raises(OSError):
        audio._chmod_tree(root)


def test_chmod_tree_propagates_eacces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    (root / "song.flac").write_bytes(b"x")

    def denied_chmod(path: Path, mode: int) -> None:
        raise PermissionError(errno.EACCES, "permission denied", str(path))

    monkeypatch.setattr(audio.os, "chmod", denied_chmod)
    with pytest.raises(PermissionError):
        audio._chmod_tree(root)


def test_garbage_input_rejected_before_ffmpeg_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    log = tmp_path / "tools.log"
    body = f'printf "%s\\n" "$0" >> {shlex.quote(str(log))}\n'
    for name in ("ffmpeg", "ffprobe", "flac"):
        _write_script(bin_dir, name, body)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    garbage = tmp_path / "garbage.bin"
    garbage.write_bytes(b"not audio at all")
    target = tmp_path / "out.flac"

    with pytest.raises(audio.AudioProcessingError):
        audio.process_track(garbage, target, _metadata())

    assert not log.exists()
    assert not target.exists()

    with pytest.raises(audio.AudioProcessingError):
        audio._decoded_pcm_sha256(garbage)
    assert not log.exists()


def test_run_tool_uses_minimal_env_and_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    script = _write_script(
        bin_dir,
        "report",
        'printf "%s\\n%s\\n" "$PWD" "${LEAK:-missing}"\n',
    )
    monkeypatch.setenv("LEAK", "secret-value")

    result = audio._run_tool([str(script)], cwd=tmp_path, timeout=5.0)

    lines = result.stdout.splitlines()
    assert Path(lines[0]).resolve() == tmp_path.resolve()
    assert lines[1] == "missing"


def test_run_tool_timeout_kills_process(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    pid_file = tmp_path / "run.pid"
    script = _write_script(
        bin_dir,
        "slow",
        f'echo $$ > {shlex.quote(str(pid_file))}\nexec sleep 30\n',
    )

    with pytest.raises(audio.AudioProcessingError, match="timed out"):
        audio._run_tool([str(script)], cwd=tmp_path, timeout=0.2)

    pid = int(pid_file.read_text().strip())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_decoded_pcm_timeout_kills_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    pid_file = tmp_path / "decode.pid"
    _write_script(
        bin_dir,
        "ffmpeg",
        f'echo $$ > {shlex.quote(str(pid_file))}\nexec sleep 30\n',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    source = tmp_path / "stuck.flac"
    source.write_bytes(b"fLaC" + b"\x00" * 32)

    with pytest.raises(audio.AudioProcessingError, match="timed out"):
        audio._decoded_pcm_sha256(source, timeout=0.2)

    pid = int(pid_file.read_text().strip())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_decoded_pcm_drains_noisy_stderr_without_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    body = (
        "dd if=/dev/zero bs=4096 count=256 2>/dev/null | tr '\\0' 'e' >&2\n"
        "printf 'decoded-pcm'\n"
    )
    _write_script(bin_dir, "ffmpeg", body)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    source = tmp_path / "noisy.flac"
    source.write_bytes(b"fLaC" + b"\x00" * 32)

    digest = audio._decoded_pcm_sha256(source, timeout=10.0)

    assert digest == hashlib.sha256(b"decoded-pcm").hexdigest()


def test_replace_album_swaps_and_recycles_old_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Artist" / "Album (2021)"
    destination.mkdir(parents=True)
    (destination / "old.flac").write_bytes(b"old-audio")
    old_inode = destination.stat().st_ino
    recycle_root = tmp_path / "library" / ".recycle"

    audio.replace_album(staged, destination, recycle_root, op_id="job1")

    assert destination.is_dir()
    assert _perms(destination) == 0o755
    assert _perms(destination / "extras") == 0o755
    assert _perms(destination / "01 - One.flac") == 0o644
    assert _perms(destination / "cover.jpg") == 0o644
    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert not (destination / "old.flac").exists()
    assert destination.stat().st_ino != old_inode
    assert (staged / "01 - One.flac").read_bytes() == b"flac-one"
    assert sorted(p.name for p in destination.parent.iterdir()) == ["Album (2021)"]

    entries = [
        entry for entry in recycle_root.iterdir() if entry.name != LOCK_NAME
    ]
    manifests = [entry for entry in entries if entry.name.endswith(".json")]
    recycled_entries = [entry for entry in entries if not entry.name.endswith(".json")]
    assert len(recycled_entries) == 1
    assert len(manifests) == 1
    recycled = recycled_entries[0]
    assert recycled.name.endswith("-Album (2021)")
    assert recycled.stat().st_ino == old_inode
    assert (recycled / "old.flac").read_bytes() == b"old-audio"
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest["original_path"].endswith("Album (2021)")
    assert manifest["recycled_at"]


def test_replace_album_copy_failure_leaves_destination_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Album"
    destination.mkdir(parents=True)
    sentinel = destination / "keep.txt"
    sentinel.write_text("existing")
    recycle_root = tmp_path / "library" / ".recycle"

    def broken_copy_tree_data(
        src: Path, dst: Path, *args: Any, **kwargs: Any
    ) -> Any:
        Path(dst).mkdir(parents=True)
        (Path(dst) / "partial.flac").write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(audio, "copy_tree_data", broken_copy_tree_data)

    with pytest.raises(OSError):
        audio.replace_album(staged, destination, recycle_root, op_id="job1")

    assert sentinel.read_text() == "existing"
    assert sorted(p.name for p in destination.parent.iterdir()) == ["Album"]
    assert not recycle_root.exists()


def test_replace_album_unsupported_exchange_raises_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Album"
    destination.mkdir(parents=True)
    sentinel = destination / "keep.txt"
    sentinel.write_text("existing")
    recycle_root = tmp_path / "recycle"

    def unsupported(first: Path, second: Path) -> None:
        raise OSError("renameat2 unsupported")

    monkeypatch.setattr(audio, "_rename_exchange", unsupported)

    with pytest.raises(OSError):
        audio.replace_album(staged, destination, recycle_root, op_id="job1")

    assert sentinel.read_text() == "existing"
    assert sorted(p.name for p in destination.parent.iterdir()) == ["Album"]


def test_replace_album_falls_back_when_exchange_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Artist" / "Album (2021)"
    destination.mkdir(parents=True)
    (destination / "old.flac").write_bytes(b"old-audio")
    recycle_root = tmp_path / "library" / ".recycle"

    def unsupported(first: Path, second: Path) -> None:
        raise OSError(errno.EINVAL, "renameat2 RENAME_EXCHANGE unsupported")

    monkeypatch.setattr(audio, "_rename_exchange", unsupported)
    audio.replace_album(staged, destination, recycle_root, op_id="job7")

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert not (destination / "old.flac").exists()
    assert not list(destination.parent.glob(".mb-replace-*"))
    assert not (destination / audio._REPLACE_MARKER_NAME).exists()
    entries = [
        entry
        for entry in recycle_root.iterdir()
        if entry.name != LOCK_NAME and not entry.name.endswith(".json")
    ]
    assert len(entries) == 1
    assert (entries[0] / "old.flac").read_bytes() == b"old-audio"


def test_replace_album_recovers_crash_after_moving_old_album_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Album"
    destination.mkdir(parents=True)
    (destination / "old.flac").write_bytes(b"old-audio")
    recycle_root = tmp_path / "library" / ".recycle"
    aside = audio._replace_aside_path(destination, "job7")
    intent = audio._replace_intent_path(destination, "job7")

    def unsupported(first: Path, second: Path) -> None:
        raise OSError(errno.EINVAL, "renameat2 RENAME_EXCHANGE unsupported")

    monkeypatch.setattr(audio, "_rename_exchange", unsupported)
    real_noreplace = audio._rename_noreplace
    state = {"crash": True}

    def crashing_noreplace(first: Path, second: Path) -> None:
        if state["crash"]:
            real_noreplace(first, second)
            state["crash"] = False
            raise OSError(errno.EIO, "simulated crash after rename aside")
        real_noreplace(first, second)

    monkeypatch.setattr(audio, "_rename_noreplace", crashing_noreplace)

    with pytest.raises(OSError):
        audio.replace_album(staged, destination, recycle_root, op_id="job7")

    assert aside.is_dir()
    assert (aside / "old.flac").read_bytes() == b"old-audio"
    assert not destination.exists()
    assert json.loads(intent.read_text(encoding="utf-8")) == {
        "op_id": "job7",
        "destination": destination.name,
        "state": "aside",
    }

    audio.recover_replace(destination, "job7", recycle_root)

    assert (destination / "old.flac").read_bytes() == b"old-audio"
    assert not aside.exists()
    assert not intent.exists()

    audio.replace_album(staged, destination, recycle_root, op_id="job7")

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert not aside.exists()
    assert not intent.exists()
    entries = [
        entry
        for entry in recycle_root.iterdir()
        if entry.name != LOCK_NAME and not entry.name.endswith(".json")
    ]
    assert len(entries) == 1
    assert (entries[0] / "old.flac").read_bytes() == b"old-audio"


def test_replace_album_rolls_back_when_staged_move_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Album"
    destination.mkdir(parents=True)
    (destination / "old.flac").write_bytes(b"old-audio")
    recycle_root = tmp_path / "library" / ".recycle"
    aside = audio._replace_aside_path(destination, "job7")
    intent = audio._replace_intent_path(destination, "job7")

    def unsupported(first: Path, second: Path) -> None:
        raise OSError(errno.EINVAL, "renameat2 RENAME_EXCHANGE unsupported")

    monkeypatch.setattr(audio, "_rename_exchange", unsupported)
    real_noreplace = audio._rename_noreplace
    calls = {"count": 0}

    def failing_second_noreplace(first: Path, second: Path) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError(errno.EIO, "staged move failed")
        real_noreplace(first, second)

    monkeypatch.setattr(audio, "_rename_noreplace", failing_second_noreplace)

    with pytest.raises(OSError):
        audio.replace_album(staged, destination, recycle_root, op_id="job7")

    assert (destination / "old.flac").read_bytes() == b"old-audio"
    assert not (destination / "01 - One.flac").exists()
    assert not aside.exists()
    assert not intent.exists()
    assert not recycle_root.exists()
    assert sorted(p.name for p in destination.parent.iterdir()) == ["Album"]


def test_replace_album_crash_after_placed_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Album"
    destination.mkdir(parents=True)
    (destination / "old.flac").write_bytes(b"old-audio")
    recycle_root = tmp_path / "library" / ".recycle"
    aside = audio._replace_aside_path(destination, "job7")
    intent = audio._replace_intent_path(destination, "job7")

    def unsupported(first: Path, second: Path) -> None:
        raise OSError(errno.EINVAL, "renameat2 RENAME_EXCHANGE unsupported")

    monkeypatch.setattr(audio, "_rename_exchange", unsupported)
    real_move = audio.recycle.move
    failed = {"once": False}

    def failing_move(*args: Any, **kwargs: Any) -> Path:
        if not failed["once"]:
            failed["once"] = True
            raise OSError(errno.EIO, "recycle failed")
        return real_move(*args, **kwargs)

    monkeypatch.setattr(audio.recycle, "move", failing_move)

    with pytest.raises(OSError):
        audio.replace_album(staged, destination, recycle_root, op_id="job7")

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert (aside / "old.flac").read_bytes() == b"old-audio"
    assert json.loads(intent.read_text(encoding="utf-8"))["state"] == "placed"
    assert (destination / audio._REPLACE_MARKER_NAME).read_text(
        encoding="utf-8"
    ) == "job7"

    audio.recover_replace(destination, "job7", recycle_root)

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert not (destination / audio._REPLACE_MARKER_NAME).exists()
    assert not aside.exists()
    assert not intent.exists()
    entries = [
        entry
        for entry in recycle_root.iterdir()
        if entry.name != LOCK_NAME and not entry.name.endswith(".json")
    ]
    assert len(entries) == 1
    assert (entries[0] / "old.flac").read_bytes() == b"old-audio"


def test_replace_album_crash_after_b_before_placed_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Album"
    destination.mkdir(parents=True)
    (destination / "old.flac").write_bytes(b"old-audio")
    recycle_root = tmp_path / "library" / ".recycle"
    aside = audio._replace_aside_path(destination, "job7")
    intent = audio._replace_intent_path(destination, "job7")

    def unsupported(first: Path, second: Path) -> None:
        raise OSError(errno.EINVAL, "renameat2 RENAME_EXCHANGE unsupported")

    monkeypatch.setattr(audio, "_rename_exchange", unsupported)
    real_write_intent = audio._write_replace_intent

    def failing_placed(
        album: Path, op_id: str, state: str
    ) -> None:
        if state == "placed":
            raise OSError(errno.EIO, "crash before placed")
        real_write_intent(album, op_id, state)

    monkeypatch.setattr(audio, "_write_replace_intent", failing_placed)

    with pytest.raises(OSError):
        audio.replace_album(staged, destination, recycle_root, op_id="job7")

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert (aside / "old.flac").read_bytes() == b"old-audio"
    assert json.loads(intent.read_text(encoding="utf-8"))["state"] == "aside"

    with pytest.raises(audio.ReplaceRecoveryConflict, match="still 'aside'"):
        audio.recover_replace(destination, "job7", recycle_root)

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert (aside / "old.flac").read_bytes() == b"old-audio"
    assert json.loads(intent.read_text(encoding="utf-8"))["state"] == "aside"


def test_replace_album_crash_after_marker_write_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Album"
    destination.mkdir(parents=True)
    (destination / "old.flac").write_bytes(b"old-audio")
    recycle_root = tmp_path / "library" / ".recycle"
    aside = audio._replace_aside_path(destination, "job7")
    intent = audio._replace_intent_path(destination, "job7")

    def unsupported(first: Path, second: Path) -> None:
        raise OSError(errno.EINVAL, "renameat2 RENAME_EXCHANGE unsupported")

    monkeypatch.setattr(audio, "_rename_exchange", unsupported)
    real_marker = audio._write_replace_marker

    def crashing_marker(album: Path, op_id: str) -> None:
        real_marker(album, op_id)
        raise OSError(errno.EIO, "simulated crash after marker write")

    monkeypatch.setattr(audio, "_write_replace_marker", crashing_marker)

    with pytest.raises(OSError):
        audio.replace_album(staged, destination, recycle_root, op_id="job7")

    assert aside.is_dir()
    assert (aside / "old.flac").read_bytes() == b"old-audio"
    assert not destination.exists()
    assert json.loads(intent.read_text(encoding="utf-8"))["state"] == "aside"

    audio.recover_replace(destination, "job7", recycle_root)

    assert (destination / "old.flac").read_bytes() == b"old-audio"
    assert not (destination / audio._REPLACE_MARKER_NAME).exists()
    assert not aside.exists()
    assert not intent.exists()


def test_replace_album_crash_after_b_before_parent_fsync_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Album"
    destination.mkdir(parents=True)
    (destination / "old.flac").write_bytes(b"old-audio")
    recycle_root = tmp_path / "library" / ".recycle"
    aside = audio._replace_aside_path(destination, "job7")
    intent = audio._replace_intent_path(destination, "job7")

    def unsupported(first: Path, second: Path) -> None:
        raise OSError(errno.EINVAL, "renameat2 RENAME_EXCHANGE unsupported")

    monkeypatch.setattr(audio, "_rename_exchange", unsupported)
    real_noreplace = audio._rename_noreplace
    calls = {"count": 0}

    def crashing_second_noreplace(first: Path, second: Path) -> None:
        calls["count"] += 1
        real_noreplace(first, second)
        if calls["count"] == 2:
            raise OSError(errno.EIO, "crash after staged rename")

    monkeypatch.setattr(audio, "_rename_noreplace", crashing_second_noreplace)

    with pytest.raises(OSError):
        audio.replace_album(staged, destination, recycle_root, op_id="job7")

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert (destination / audio._REPLACE_MARKER_NAME).read_text(
        encoding="utf-8"
    ) == "job7"
    assert (aside / "old.flac").read_bytes() == b"old-audio"
    assert json.loads(intent.read_text(encoding="utf-8"))["state"] == "aside"

    with pytest.raises(audio.ReplaceRecoveryConflict, match="still 'aside'"):
        audio.recover_replace(destination, "job7", recycle_root)

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert (aside / "old.flac").read_bytes() == b"old-audio"
    assert json.loads(intent.read_text(encoding="utf-8"))["state"] == "aside"


def test_replace_album_crash_after_recycle_before_marker_removal_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Album"
    destination.mkdir(parents=True)
    (destination / "old.flac").write_bytes(b"old-audio")
    recycle_root = tmp_path / "library" / ".recycle"
    aside = audio._replace_aside_path(destination, "job7")
    intent = audio._replace_intent_path(destination, "job7")

    def unsupported(first: Path, second: Path) -> None:
        raise OSError(errno.EINVAL, "renameat2 RENAME_EXCHANGE unsupported")

    monkeypatch.setattr(audio, "_rename_exchange", unsupported)
    real_remove = audio._remove_replace_marker
    failed = {"once": False}

    def failing_remove(album: Path) -> None:
        if not failed["once"]:
            failed["once"] = True
            raise OSError(errno.EIO, "crash before marker removal")
        real_remove(album)

    monkeypatch.setattr(audio, "_remove_replace_marker", failing_remove)

    with pytest.raises(OSError):
        audio.replace_album(staged, destination, recycle_root, op_id="job7")

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert (destination / audio._REPLACE_MARKER_NAME).read_text(
        encoding="utf-8"
    ) == "job7"
    assert not aside.exists()
    assert not intent.exists()

    audio.recover_replace(destination, "job7", recycle_root)

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert not (destination / audio._REPLACE_MARKER_NAME).exists()
    assert not aside.exists()
    assert not intent.exists()
    entries = [
        entry
        for entry in recycle_root.iterdir()
        if entry.name != LOCK_NAME and not entry.name.endswith(".json")
    ]
    assert len(entries) == 1
    assert (entries[0] / "old.flac").read_bytes() == b"old-audio"


def test_replace_album_crash_after_recycle_before_intent_delete_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Album"
    destination.mkdir(parents=True)
    (destination / "old.flac").write_bytes(b"old-audio")
    recycle_root = tmp_path / "library" / ".recycle"
    aside = audio._replace_aside_path(destination, "job7")
    intent = audio._replace_intent_path(destination, "job7")

    def unsupported(first: Path, second: Path) -> None:
        raise OSError(errno.EINVAL, "renameat2 RENAME_EXCHANGE unsupported")

    monkeypatch.setattr(audio, "_rename_exchange", unsupported)
    real_delete = audio._delete_intent_file
    failed = {"once": False}

    def failing_delete(path: Path) -> None:
        if not failed["once"]:
            failed["once"] = True
            raise OSError(errno.EIO, "crash before intent delete")
        real_delete(path)

    monkeypatch.setattr(audio, "_delete_intent_file", failing_delete)

    with pytest.raises(OSError):
        audio.replace_album(staged, destination, recycle_root, op_id="job7")

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert (destination / audio._REPLACE_MARKER_NAME).exists()
    assert not aside.exists()
    assert intent.is_file()

    audio.recover_replace(destination, "job7", recycle_root)

    assert not (destination / audio._REPLACE_MARKER_NAME).exists()
    assert not intent.exists()
    entries = [
        entry
        for entry in recycle_root.iterdir()
        if entry.name != LOCK_NAME and not entry.name.endswith(".json")
    ]
    assert len(entries) == 1
    assert (entries[0] / "old.flac").read_bytes() == b"old-audio"


def test_recover_replace_conflicts_on_orphan_aside(tmp_path: Path) -> None:
    library = tmp_path / "library"
    destination = library / "Album"
    destination.parent.mkdir(parents=True)
    aside = audio._replace_aside_path(destination, "job7")
    aside.mkdir()
    (aside / "old.flac").write_bytes(b"old-audio")
    recycle_root = library / ".recycle"

    with pytest.raises(
        audio.ReplaceRecoveryConflict, match="no intent file"
    ):
        audio.recover_replace(destination, "job7", recycle_root)

    assert (aside / "old.flac").read_bytes() == b"old-audio"
    assert not destination.exists()
    assert not recycle_root.exists()


@pytest.mark.parametrize("marker_content", [None, "wrong-op"])
def test_recover_replace_requires_matching_placement_marker(
    tmp_path: Path, marker_content: str | None
) -> None:
    library = tmp_path / "library"
    destination = library / "Album"
    destination.mkdir(parents=True)
    (destination / "01 - One.flac").write_bytes(b"flac-one")
    if marker_content is not None:
        (destination / audio._REPLACE_MARKER_NAME).write_text(
            marker_content, encoding="utf-8"
        )
    aside = audio._replace_aside_path(destination, "job7")
    aside.mkdir()
    (aside / "old.flac").write_bytes(b"old-audio")
    intent = audio._replace_intent_path(destination, "job7")
    audio._write_replace_intent(destination, "job7", "placed")
    recycle_root = library / ".recycle"

    with pytest.raises(audio.ReplaceRecoveryConflict, match="placement marker"):
        audio.recover_replace(destination, "job7", recycle_root)

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert (aside / "old.flac").read_bytes() == b"old-audio"
    assert intent.exists()
    assert not recycle_root.exists()


def test_recover_replace_ignores_foreign_asides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    destination = library / "Album"
    destination.mkdir(parents=True)
    (destination / "old.flac").write_bytes(b"old-audio")
    other_album = library / "Other Album"
    recycle_root = library / ".recycle"

    other_op_aside = audio._replace_aside_path(destination, "other")
    other_op_aside.mkdir()
    (other_op_aside / "old.flac").write_bytes(b"other-op")
    audio._write_replace_intent(destination, "other", "aside")

    other_album_aside = audio._replace_aside_path(other_album, "job7")
    other_album_aside.mkdir()
    (other_album_aside / "old.flac").write_bytes(b"other-album")
    audio._write_replace_intent(other_album, "job7", "aside")

    audio.recover_replace(destination, "job7", recycle_root)

    assert (destination / "old.flac").read_bytes() == b"old-audio"
    assert (other_op_aside / "old.flac").read_bytes() == b"other-op"
    assert (other_album_aside / "old.flac").read_bytes() == b"other-album"
    assert audio._replace_intent_path(destination, "other").exists()
    assert audio._replace_intent_path(other_album, "job7").exists()
    assert not audio._replace_intent_path(destination, "job7").exists()
    assert not audio._replace_aside_path(destination, "job7").exists()
    assert not recycle_root.exists()


def test_publish_album_does_not_recover_asides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Album"
    destination.mkdir(parents=True)
    aside = audio._replace_aside_path(destination, "job7")
    destination.rename(aside)
    intent = audio._replace_intent_path(destination, "job7")
    audio._write_replace_intent(destination, "job7", "aside")

    audio.publish_album(staged, destination)

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert aside.is_dir()
    assert intent.is_file()


def test_recover_replace_conflicts_on_dangling_symlink(
    tmp_path: Path,
) -> None:
    library = tmp_path / "library"
    destination = library / "Album"
    destination.parent.mkdir(parents=True)
    destination.symlink_to(tmp_path / "missing-target")
    aside = audio._replace_aside_path(destination, "job7")
    aside.mkdir()
    (aside / "old.flac").write_bytes(b"old-audio")
    intent = audio._replace_intent_path(destination, "job7")
    audio._write_replace_intent(destination, "job7", "placed")
    recycle_root = library / ".recycle"

    with pytest.raises(
        audio.ReplaceRecoveryConflict, match="not a real directory"
    ):
        audio.recover_replace(destination, "job7", recycle_root)

    assert os.path.islink(destination)
    assert not destination.exists()
    assert (aside / "old.flac").read_bytes() == b"old-audio"
    assert intent.exists()
    assert not recycle_root.exists()


def test_recover_replace_conflicts_on_empty_destination(
    tmp_path: Path,
) -> None:
    library = tmp_path / "library"
    destination = library / "Album"
    destination.mkdir(parents=True)
    (destination / audio._REPLACE_MARKER_NAME).write_text(
        "job7", encoding="utf-8"
    )
    aside = audio._replace_aside_path(destination, "job7")
    aside.mkdir()
    (aside / "old.flac").write_bytes(b"old-audio")
    intent = audio._replace_intent_path(destination, "job7")
    audio._write_replace_intent(destination, "job7", "placed")
    recycle_root = library / ".recycle"

    with pytest.raises(
        audio.ReplaceRecoveryConflict, match="regular file"
    ):
        audio.recover_replace(destination, "job7", recycle_root)

    assert [p.name for p in destination.iterdir()] == [
        audio._REPLACE_MARKER_NAME
    ]
    assert (aside / "old.flac").read_bytes() == b"old-audio"
    assert intent.exists()
    assert not recycle_root.exists()


def test_replace_album_long_album_name_fallback_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    album_name = "A" * 200
    assert len(album_name.encode("utf-8")) == 200
    destination = tmp_path / "library" / album_name
    destination.mkdir(parents=True)
    (destination / "old.flac").write_bytes(b"old-audio")
    recycle_root = tmp_path / "library" / ".recycle"
    aside = audio._replace_aside_path(destination, "job9")
    intent = audio._replace_intent_path(destination, "job9")
    assert len(os.fsencode(aside.name)) <= 255
    assert len(os.fsencode(intent.name)) <= 255

    def unsupported(first: Path, second: Path) -> None:
        raise OSError(errno.EINVAL, "renameat2 RENAME_EXCHANGE unsupported")

    monkeypatch.setattr(audio, "_rename_exchange", unsupported)
    real_noreplace = audio._rename_noreplace
    state = {"crash": True}

    def crashing_noreplace(first: Path, second: Path) -> None:
        if state["crash"]:
            real_noreplace(first, second)
            state["crash"] = False
            raise OSError(errno.EIO, "simulated crash after rename aside")
        real_noreplace(first, second)

    monkeypatch.setattr(audio, "_rename_noreplace", crashing_noreplace)

    with pytest.raises(OSError):
        audio.replace_album(staged, destination, recycle_root, op_id="job9")

    assert aside.is_dir()
    assert intent.is_file()
    assert not destination.exists()
    audio.recover_replace(destination, "job9", recycle_root)
    assert (destination / "old.flac").read_bytes() == b"old-audio"

    audio.replace_album(staged, destination, recycle_root, op_id="job9")

    assert (destination / "01 - One.flac").read_bytes() == b"flac-one"
    assert not aside.exists()
    assert not intent.exists()


def test_replace_album_asserts_safe_op_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Album"
    destination.mkdir(parents=True)
    recycle_root = tmp_path / "library" / ".recycle"

    with pytest.raises(AssertionError):
        audio.replace_album(staged, destination, recycle_root, op_id="bad/id")


def test_replace_album_propagates_nested_scandir_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    staged = _make_staged(tmp_path)
    destination = tmp_path / "library" / "Album"
    destination.mkdir(parents=True)
    (destination / "old.flac").write_bytes(b"old-audio")
    recycle_root = tmp_path / "library" / ".recycle"
    nested = staged / "extras"
    original_scandir = audio.os.scandir

    def failing_scandir(path: Any = ".") -> Any:
        if not isinstance(path, int) and Path(path) == nested:
            raise PermissionError(errno.EACCES, "permission denied", str(path))
        return original_scandir(path)

    monkeypatch.setattr(audio.os, "scandir", failing_scandir)

    with pytest.raises(PermissionError):
        audio.replace_album(staged, destination, recycle_root, op_id="job7")

    assert (destination / "old.flac").read_bytes() == b"old-audio"
    assert not (destination / "01 - One.flac").exists()
    assert sorted(p.name for p in destination.parent.iterdir()) == ["Album"]
    assert not recycle_root.exists()


def test_verify_flac_checks_integrity_and_channels(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    assert audio.verify_flac(sources["flac"]) is True
    surround = _make_flac(tmp_path / "surround.flac", channels=6)
    assert audio.verify_flac(surround) is True
    assert audio.verify_flac(sources["mono_flac"]) is False
    assert audio.verify_flac(sources["aac"]) is False
    assert audio.verify_flac(_fix_corrupt(sources)) is False
    broken_flac = tmp_path / "broken.flac"
    broken_flac.write_bytes(b"fLaC" + b"\x00" * 64)
    assert audio.verify_flac(broken_flac) is False
    assert audio.verify_flac(tmp_path / "missing.flac") is False


def test_rename_noreplace_strict_rejects_existing_destination(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.write_text("new")
    destination.write_text("old")

    with pytest.raises(FileExistsError):
        audio.rename_noreplace_strict(source, destination)
    assert source.read_text() == "new"
    assert destination.read_text() == "old"

    destination.unlink()
    audio.rename_noreplace_strict(source, destination)
    assert not source.exists()
    assert destination.read_text() == "new"
