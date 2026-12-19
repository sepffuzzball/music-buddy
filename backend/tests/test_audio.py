from __future__ import annotations

import hashlib
import json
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
    real_copytree = audio.shutil.copytree

    def racing_copytree(src: Path | str, dst: Path | str, *args: Any, **kwargs: Any) -> Any:
        result = real_copytree(src, dst, *args, **kwargs)
        destination.mkdir(parents=True)
        (destination / "winner.txt").write_text("race")
        return result

    monkeypatch.setattr(audio.shutil, "copytree", racing_copytree)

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

    def broken_copytree(src: Path | str, dst: Path | str, *args: Any, **kwargs: Any) -> Any:
        Path(dst).mkdir(parents=True)
        (Path(dst) / "partial.flac").write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(audio.shutil, "copytree", broken_copytree)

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

    audio.replace_album(staged, destination, recycle_root)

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

    def broken_copytree(src: Path | str, dst: Path | str, *args: Any, **kwargs: Any) -> Any:
        Path(dst).mkdir(parents=True)
        (Path(dst) / "partial.flac").write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(audio.shutil, "copytree", broken_copytree)

    with pytest.raises(OSError):
        audio.replace_album(staged, destination, recycle_root)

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
        audio.replace_album(staged, destination, recycle_root)

    assert sentinel.read_text() == "existing"
    assert sorted(p.name for p in destination.parent.iterdir()) == ["Album"]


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
