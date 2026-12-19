from __future__ import annotations

import base64
import os
import struct
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3
from mutagen.mp4 import MP4, MP4Cover
from sqlalchemy.orm import Session

from musicbuddy.core import artwork
from musicbuddy.core.album_lock import album_dir_for
from musicbuddy.core.artwork import (
    MAX_ARTWORK_BYTES,
    album_cover_url,
    detect_local_art,
    load_local_art,
    local_art_hash,
)
from musicbuddy.db.music import Album, Artist, Track
from musicbuddy.db.session import create_engine_from_url, make_session_factory

TINY_FLAC = base64.b64decode(
    "ZkxhQwAAACISABIAAAAQAAAQCsRC8AAACJ3qd1mm6BHm3yxYfVK3laE2hAAALg0AAABMYXZmNjIu"
    "MTIuMTAyAQAAABUAAABlbmNvZGVyPUxhdmY2Mi4xMi4xMDL/+HkYAAiccwAAAAAAAAUn"
)
JPEG = b"\xff\xd8\xff\xe0tiny-jpeg"
PNG = b"\x89PNG\r\n\x1a\n" + b"tiny-png"
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"tiny-webp"
GIF = b"GIF89a" + b"tiny-gif"


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def _write_flac_with_pictures(
    path: Path, pictures: list[tuple[int, bytes]]
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(TINY_FLAC)
    audio = FLAC(str(path))
    audio.clear()
    for picture_type, data in pictures:
        picture = Picture()
        picture.type = picture_type
        picture.mime = "image/jpeg"
        picture.data = data
        audio.add_picture(picture)
    audio.save()


def _write_mp3_with_picture(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tags = ID3()
    tags.add(
        APIC(
            encoding=3,
            mime="image/jpeg",
            type=3,
            desc="cover",
            data=data,
        )
    )
    tags.save(path)


def _box(box_type: bytes, data: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(data), box_type) + data


def _write_m4a_with_picture(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ftyp = _box(
        b"ftyp",
        b"M4A " + struct.pack(">I", 0) + b"M4A mp42isom",
    )
    mvhd = (
        b"\x00\x00\x00\x00"
        + struct.pack(">IIII", 0, 0, 1000, 0)
        + struct.pack(">I", 0x00010000)
        + struct.pack(">H", 0x0100) * 2
        + b"\x00" * 10
        + b"\x00" * 36
        + b"\x00" * 24
        + struct.pack(">I", 2)
    )
    moov = _box(b"moov", _box(b"mvhd", mvhd) + _box(b"udta", b""))
    path.write_bytes(ftyp + moov)
    audio = MP4(str(path))
    if audio.tags is None:
        audio.add_tags()
    audio.tags["covr"] = [MP4Cover(data, imageformat=MP4Cover.FORMAT_JPEG)]
    audio.save()


def _album_with_track(
    db: Session, track_path: str
) -> Album:
    artist = Artist(name="Artist", extra={})
    db.add(artist)
    db.flush()
    album = Album(
        artist_id=artist.id,
        title="Album",
        kind="album",
        status="owned",
        cover="https://remote.example/cover.jpg",
        extra={},
    )
    db.add(album)
    db.flush()
    db.add(
        Track(
            album_id=album.id,
            title="Track",
            path=track_path,
            confidence=1.0,
            extra={},
        )
    )
    db.flush()
    return album


def test_detect_cover_file_preference_and_case_insensitive(tmp_path: Path) -> None:
    cover_dir = tmp_path / "cover"
    cover_dir.mkdir()
    (cover_dir / "Folder.JPG").write_bytes(JPEG)
    (cover_dir / "CoVeR.PNG").write_bytes(PNG)
    detected = detect_local_art(cover_dir, [])
    assert detected is not None
    assert detected["source"] == "file"
    assert detected["name"] == "CoVeR.PNG"
    assert isinstance(detected["mtime"], int)
    assert detected["size"] == len(PNG)

    folder_dir = tmp_path / "folder"
    folder_dir.mkdir()
    (folder_dir / "fRoNt.PNG").write_bytes(PNG)
    (folder_dir / "folder.jpeg").write_bytes(JPEG)
    detected = detect_local_art(folder_dir, [])
    assert detected is not None
    assert detected["name"] == "folder.jpeg"

    front_dir = tmp_path / "front"
    front_dir.mkdir()
    (front_dir / "ALBUM.WEBP").write_bytes(WEBP)
    (front_dir / "Front.JPG").write_bytes(JPEG)
    detected = detect_local_art(front_dir, [])
    assert detected is not None
    assert detected["name"] == "Front.JPG"

    album_dir = tmp_path / "album"
    album_dir.mkdir()
    (album_dir / "Album.Jpeg").write_bytes(JPEG)
    detected = detect_local_art(album_dir, [])
    assert detected is not None
    assert detected["name"] == "Album.Jpeg"

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert detect_local_art(empty_dir, []) is None


def test_detect_multi_disc_uses_album_root(tmp_path: Path, db: Session) -> None:
    library = tmp_path / "library"
    album_dir = library / "Artist" / "Album"
    disc_one = album_dir / "Disc 1" / "01.flac"
    disc_two = album_dir / "Disc 2" / "01.flac"
    disc_one.parent.mkdir(parents=True)
    disc_two.parent.mkdir(parents=True)
    disc_one.write_bytes(TINY_FLAC)
    disc_two.write_bytes(TINY_FLAC)
    (album_dir / "COVER.JPG").write_bytes(JPEG)

    album = _album_with_track(db, "Artist/Album/Disc 1/01.flac")
    db.add(
        Track(
            album_id=album.id,
            title="Disc Two",
            path="Artist/Album/Disc 2/01.flac",
            confidence=1.0,
            extra={},
        )
    )
    db.flush()
    album_relative = album_dir_for(db, album.id)
    assert album_relative == "Artist/Album"

    detected = detect_local_art(
        library / album_relative,
        [disc_one, disc_two],
        library_root=library,
    )
    assert detected is not None
    assert detected["source"] == "file"
    assert detected["name"] == "COVER.JPG"


def test_detect_embedded_flac_mp3_and_m4a(tmp_path: Path) -> None:
    library = tmp_path / "library"

    flac_path = library / "Flac Artist" / "Flac Album" / "01.flac"
    _write_flac_with_pictures(flac_path, [(4, JPEG), (3, PNG)])
    detected = detect_local_art(
        flac_path.parent,
        [flac_path],
        library_root=library,
    )
    assert detected is not None
    assert detected["source"] == "embedded"
    assert detected["file"] == "Flac Artist/Flac Album/01.flac"
    assert isinstance(detected["mtime"], int)

    mp3_path = library / "Mp3 Artist" / "Mp3 Album" / "01.mp3"
    _write_mp3_with_picture(mp3_path, JPEG)
    detected = detect_local_art(
        mp3_path.parent,
        [mp3_path],
        library_root=library,
    )
    assert detected is not None
    assert detected["source"] == "embedded"
    assert detected["file"] == "Mp3 Artist/Mp3 Album/01.mp3"

    m4a_path = library / "M4a Artist" / "M4a Album" / "01.m4a"
    _write_m4a_with_picture(m4a_path, PNG)
    detected = detect_local_art(
        m4a_path.parent,
        [m4a_path],
        library_root=library,
    )
    assert detected is not None
    assert detected["source"] == "embedded"
    assert detected["file"] == "M4a Artist/M4a Album/01.m4a"


def test_load_local_art_file_sniffs_content_type_and_caps_size(
    tmp_path: Path, db: Session
) -> None:
    library = tmp_path / "library"
    album_dir = library / "Artist" / "Album"
    album_dir.mkdir(parents=True)
    album = _album_with_track(db, "Artist/Album/01.flac")
    cover = album_dir / "cover.jpg"
    local_art: dict[str, Any] = {
        "source": "file",
        "name": "cover.jpg",
        "mtime": 1,
        "size": len(JPEG),
    }

    for data, expected_type in (
        (JPEG, "image/jpeg"),
        (PNG, "image/png"),
        (WEBP, "image/webp"),
        (GIF, "image/gif"),
    ):
        cover.write_bytes(data)
        loaded = load_local_art(library, album, local_art)
        assert loaded is not None
        assert loaded[0] == data
        assert loaded[1] == expected_type

    cover.write_bytes(b"not-an-image")
    assert load_local_art(library, album, local_art) is None

    cover.write_bytes(b"\xff\xd8\xff" + b"x" * MAX_ARTWORK_BYTES)
    assert cover.stat().st_size > MAX_ARTWORK_BYTES
    assert load_local_art(library, album, local_art) is None

    cover.unlink()
    assert load_local_art(library, album, local_art) is None


def test_load_local_art_rejects_traversal_and_symlink_escapes(
    tmp_path: Path, db: Session
) -> None:
    library = tmp_path / "library"
    album_dir = library / "Artist" / "Album"
    album_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.jpg").write_bytes(JPEG)
    album = _album_with_track(db, "Artist/Album/01.flac")

    traversal = {
        "source": "file",
        "name": "../outside/secret.jpg",
        "mtime": 1,
        "size": len(JPEG),
    }
    assert load_local_art(library, album, traversal) is None

    (album_dir / "cover.jpg").symlink_to(outside / "secret.jpg")
    escape_link = {
        "source": "file",
        "name": "cover.jpg",
        "mtime": 1,
        "size": len(JPEG),
    }
    assert load_local_art(library, album, escape_link) is None

    inside = album_dir / "inside.jpg"
    inside.write_bytes(JPEG)
    (album_dir / "cover.jpg").unlink()
    (album_dir / "cover.jpg").symlink_to(inside)
    inside_link = {
        "source": "file",
        "name": "cover.jpg",
        "mtime": 1,
        "size": len(JPEG),
    }
    assert load_local_art(library, album, inside_link) is None
    (album_dir / "cover.jpg").unlink()

    outside_flac = outside / "secret.flac"
    _write_flac_with_pictures(outside_flac, [(3, JPEG)])
    (album_dir / "link.flac").symlink_to(outside_flac)
    embedded_escape = {
        "source": "embedded",
        "file": "Artist/Album/link.flac",
        "mtime": 1,
    }
    assert load_local_art(library, album, embedded_escape) is None
    embedded_traversal = {
        "source": "embedded",
        "file": "../outside/secret.flac",
        "mtime": 1,
    }
    assert load_local_art(library, album, embedded_traversal) is None


def test_load_local_art_embedded_prefers_front_and_uses_lru_cache(
    tmp_path: Path, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    audio_path = library / "Artist" / "Album" / "01.flac"
    front = b"\xff\xd8\xffFRONT"
    back = b"\xff\xd8\xffBACK"
    _write_flac_with_pictures(audio_path, [(4, back), (3, front)])
    album = _album_with_track(db, "Artist/Album/01.flac")
    local_art = detect_local_art(
        audio_path.parent,
        [audio_path],
        library_root=library,
    )
    assert local_art is not None
    assert local_art["source"] == "embedded"

    artwork._EMBEDDED_CACHE.clear()
    calls = 0
    original = artwork._embedded_picture

    def counting(handle: Any, suffix: str, file_size: int) -> bytes | None:
        nonlocal calls
        calls += 1
        return original(handle, suffix, file_size)

    monkeypatch.setattr(artwork, "_embedded_picture", counting)
    first = load_local_art(library, album, local_art)
    second = load_local_art(library, album, local_art)
    assert first == (front, "image/jpeg")
    assert second == first
    assert calls == 1
    assert len(artwork._EMBEDDED_CACHE) == 1


def test_load_local_art_allows_relative_disc_cover_path(
    tmp_path: Path, db: Session
) -> None:
    library = tmp_path / "library"
    disc_dir = library / "Artist" / "Album" / "Disc 1"
    disc_dir.mkdir(parents=True)
    (disc_dir / "cover.jpg").write_bytes(JPEG)
    album = _album_with_track(db, "Artist/Album/Disc 1/01.flac")
    local_art = {
        "source": "file",
        "name": "Disc 1/cover.jpg",
        "mtime": 1,
        "size": len(JPEG),
    }
    loaded = load_local_art(library, album, local_art)
    assert loaded == (JPEG, "image/jpeg")


def test_album_cover_url_reads_db_state_without_filesystem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_art = {"source": "file", "name": "cover.jpg", "mtime": 1, "size": 10}
    expected_version = local_art_hash(local_art)
    album: Any = SimpleNamespace(
        id=42,
        cover="https://remote.example/cover.jpg",
        extra={"local_art": local_art},
    )
    remote_only: Any = SimpleNamespace(
        id=43,
        cover="https://remote.example/cover.jpg",
        extra={},
    )

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("album_cover_url touched the filesystem")

    monkeypatch.setattr("os.stat", boom)
    monkeypatch.setattr(Path, "exists", boom)
    assert album_cover_url(album) == (
        f"/api/library/albums/42/cover?v={expected_version}"
    )
    assert album_cover_url(remote_only) == "https://remote.example/cover.jpg"


def test_detect_local_art_falls_back_on_invalid_candidates(tmp_path: Path) -> None:
    directory = tmp_path / "fallback"
    directory.mkdir()
    (directory / "cover.jpg").write_bytes(b"not-an-image")
    (directory / "cover.png").write_bytes(b"\xff\xd8\xff" + b"x" * MAX_ARTWORK_BYTES)
    (directory / "folder.PNG").write_bytes(PNG)
    detected = detect_local_art(directory, [])
    assert detected is not None
    assert detected["source"] == "file"
    assert detected["name"] == "folder.PNG"

    embedded_dir = tmp_path / "embedded"
    flac_path = embedded_dir / "01.flac"
    _write_flac_with_pictures(flac_path, [(3, JPEG)])
    (embedded_dir / "cover.jpg").write_bytes(b"not-an-image")
    detected = detect_local_art(
        embedded_dir,
        [flac_path],
        library_root=tmp_path,
    )
    assert detected is not None
    assert detected["source"] == "embedded"
    assert detected["file"] == "embedded/01.flac"

    invalid_picture = tmp_path / "invalid-picture"
    bad_flac = invalid_picture / "01.flac"
    _write_flac_with_pictures(bad_flac, [(3, b"not-an-image")])
    assert (
        detect_local_art(invalid_picture, [bad_flac], library_root=tmp_path) is None
    )
    (embedded_dir / "cover.jpg").write_bytes(b"not-an-image")
    assert (
        detect_local_art(
            embedded_dir,
            [flac_path],
            library_root=tmp_path,
            sidecar_names=["cover.jpg"],
        )
        is not None
    )


def test_load_local_art_rejects_directory_symlink_escape(
    tmp_path: Path, db: Session
) -> None:
    library = tmp_path / "library"
    album_dir = library / "Artist" / "Album"
    album_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "cover.jpg").write_bytes(JPEG)
    (album_dir / "Disc 1").symlink_to(outside)
    album = _album_with_track(db, "Artist/Album/Disc 1/01.flac")
    local_art = {
        "source": "file",
        "name": "Disc 1/cover.jpg",
        "mtime": 1,
        "size": len(JPEG),
    }
    assert load_local_art(library, album, local_art) is None


def _synchsafe(value: int) -> bytes:
    return bytes(
        (
            (value >> 21) & 0x7F,
            (value >> 14) & 0x7F,
            (value >> 7) & 0x7F,
            value & 0x7F,
        )
    )


def test_embedded_metadata_header_bounds_reject_before_parse(
    tmp_path: Path,
) -> None:
    library = tmp_path / "library"
    album_dir = library / "Artist" / "Album"
    album_dir.mkdir(parents=True)

    huge_picture = (
        b"fLaC"
        + bytes([0x80 | 6])
        + (MAX_ARTWORK_BYTES + 1).to_bytes(3, "big")
        + b"x"
    )
    huge_metadata = (
        b"fLaC"
        + bytes([0x80 | 1])
        + (16 * 1024 * 1024 - 1).to_bytes(3, "big")
        + b"x"
    )
    huge_mp3 = (
        b"ID3\x03\x00\x00" + _synchsafe(16 * 1024 * 1024 + 1) + b"x" * 20
    )
    huge_mp4 = struct.pack(">I4s", 33 * 1024 * 1024, b"moov") + b"x" * 20

    files = {
        "01.flac": huge_picture,
        "02.flac": huge_metadata,
        "03.mp3": huge_mp3,
        "04.m4a": huge_mp4,
    }
    for name, data in files.items():
        assert len(data) < 1024
        (album_dir / name).write_bytes(data)

    for index, name in enumerate(files, start=1):
        art = {
            "source": "embedded",
            "file": f"Artist/Album/{name}",
            "mtime": index,
        }
        album: Any = SimpleNamespace(id=index, cover=None, extra={})
        assert load_local_art(library, album, art) is None
        assert detect_local_art(album_dir, [album_dir / name], library_root=library) is None


def test_mp4_large_sparse_mdat_before_moov_still_finds_cover(
    tmp_path: Path, db: Session
) -> None:
    library = tmp_path / "library"
    album_dir = library / "Artist" / "Album"
    album_dir.mkdir(parents=True)
    source = tmp_path / "source.m4a"
    _write_m4a_with_picture(source, JPEG)
    data = source.read_bytes()
    offset = 0
    moov = b""
    while offset + 8 <= len(data):
        size = int.from_bytes(data[offset : offset + 4], "big")
        box_type = data[offset + 4 : offset + 8]
        if size < 8:
            break
        if box_type == b"moov":
            moov = data[offset : offset + size]
            break
        offset += size
    assert moov

    ftyp = _box(b"ftyp", b"M4A " + struct.pack(">I", 0) + b"M4A mp42isom")
    mdat_payload = 64 * 1024 * 1024
    path = album_dir / "01.m4a"
    with path.open("wb") as handle:
        handle.write(ftyp)
        handle.write(struct.pack(">I4s", 8 + mdat_payload, b"mdat"))
        moov_offset = handle.tell() + mdat_payload
        handle.seek(moov_offset)
        handle.write(moov)
        handle.truncate(moov_offset + len(moov))
    assert path.stat().st_size > mdat_payload

    album = _album_with_track(db, "Artist/Album/01.m4a")
    detected = detect_local_art(album_dir, [path], library_root=library)
    assert detected is not None
    assert detected["source"] == "embedded"
    assert load_local_art(library, album, detected) == (JPEG, "image/jpeg")


def test_embedded_lru_cache_respects_total_byte_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    album_dir = library / "Artist" / "Album"
    first = b"\xff\xd8\xff" + b"a" * 17
    second = b"\xff\xd8\xff" + b"b" * 17
    first_path = album_dir / "01.flac"
    second_path = album_dir / "02.flac"
    _write_flac_with_pictures(first_path, [(3, first)])
    _write_flac_with_pictures(second_path, [(3, second)])
    artwork._EMBEDDED_CACHE.clear()
    monkeypatch.setattr(artwork, "MAX_EMBEDDED_CACHE_BYTES", len(first))
    album_one: Any = SimpleNamespace(id=101, cover=None, extra={})
    album_two: Any = SimpleNamespace(id=102, cover=None, extra={})
    one = {
        "source": "embedded",
        "file": "Artist/Album/01.flac",
        "mtime": 1,
    }
    two = {
        "source": "embedded",
        "file": "Artist/Album/02.flac",
        "mtime": 2,
    }
    assert load_local_art(library, album_one, one) == (first, "image/jpeg")
    assert load_local_art(library, album_two, two) == (second, "image/jpeg")
    assert len(artwork._EMBEDDED_CACHE) == 1
    assert artwork._embedded_cache_bytes() <= len(first)



def _apic_frame(
    data: bytes,
    *,
    picture_type: int = 3,
    flags: bytes = b"\x00\x00",
    encoding: int = 3,
    mime: bytes = b"image/jpeg",
    description: bytes = b"",
) -> bytes:
    body = (
        bytes([encoding])
        + mime
        + b"\x00"
        + bytes([picture_type])
        + description
        + b"\x00"
        + data
    )
    return b"APIC" + len(body).to_bytes(4, "big") + flags + body


def test_mp3_apic_skips_compressed_frames_and_prefers_front(
    tmp_path: Path, db: Session
) -> None:
    library = tmp_path / "library"
    album_dir = library / "Artist" / "Album"
    album_dir.mkdir(parents=True)
    front = b"\xff\xd8\xfffront"
    back = b"\xff\xd8\xffback"
    frames = (
        _apic_frame(front, flags=b"\x00\x80")
        + _apic_frame(back, picture_type=4)
        + _apic_frame(front, picture_type=3)
    )
    path = album_dir / "01.mp3"
    path.write_bytes(b"ID3\x03\x00\x00" + _synchsafe(len(frames)) + frames)
    album = _album_with_track(db, "Artist/Album/01.mp3")
    detected = detect_local_art(album_dir, [path], library_root=library)
    assert detected is not None
    assert detected["source"] == "embedded"
    assert load_local_art(library, album, detected) == (front, "image/jpeg")

    compressed_only = album_dir / "02.mp3"
    compressed_frames = _apic_frame(front, flags=b"\x00\x80")
    compressed_only.write_bytes(
        b"ID3\x03\x00\x00"
        + _synchsafe(len(compressed_frames))
        + compressed_frames
    )
    assert (
        detect_local_art(album_dir, [compressed_only], library_root=library) is None
    )


def test_embedded_fuzzish_malformed_headers_return_none(tmp_path: Path) -> None:
    library = tmp_path / "library"
    album_dir = library / "Artist" / "Album"
    album_dir.mkdir(parents=True)
    flac_wrapping = (
        b"fLaC"
        + bytes([0x80 | 6])
        + (24).to_bytes(3, "big")
        + struct.pack(">II", 3, 0xFFFFFFFF)
        + b"x" * 16
    )
    mp3_wrapping_frame = (
        b"ID3\x03\x00\x00"
        + _synchsafe(20)
        + b"APIC"
        + b"\xff\xff\xff\xff"
        + b"\x00\x00"
        + b"x" * 10
    )
    malformed = {
        "01.flac": b"fLaC",
        "02.flac": b"fLaC\x81\x00\x00\x10",
        "03.flac": flac_wrapping,
        "04.mp3": b"ID3\x03\x00",
        "05.mp3": mp3_wrapping_frame,
        "06.m4a": struct.pack(">I4s", 0xFFFFFFFF, b"moov") + b"x",
        "07.m4a": struct.pack(">I4s", 1, b"moov")
        + struct.pack(">Q", 0xFFFFFFFFFFFFFFFF)
        + b"x",
        "08.m4a": b"",
    }
    for name, content in malformed.items():
        path = album_dir / name
        path.write_bytes(content)
        assert detect_local_art(album_dir, [path], library_root=library) is None


def test_embedded_extraction_uses_bounded_pread_ranges(
    tmp_path: Path, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    album_dir = library / "Artist" / "Album"
    path = album_dir / "01.flac"
    _write_flac_with_pictures(path, [(3, JPEG)])
    path.write_bytes(path.read_bytes() + b"\x00" * (1024 * 1024))
    album = _album_with_track(db, "Artist/Album/01.flac")
    local_art = detect_local_art(album_dir, [path], library_root=library)
    assert local_art is not None

    artwork._EMBEDDED_CACHE.clear()
    calls: list[tuple[int, int]] = []
    original_pread = os.pread

    def recording_pread(fd: int, length: int, offset: int) -> bytes:
        calls.append((length, offset))
        return original_pread(fd, length, offset)

    monkeypatch.setattr(artwork.os, "pread", recording_pread)
    assert load_local_art(library, album, local_art) == (JPEG, "image/jpeg")
    file_size = path.stat().st_size
    assert calls
    assert all(0 < length < file_size for length, _offset in calls)
    assert max(length for length, _offset in calls) <= MAX_ARTWORK_BYTES


def test_open_inside_fifo_nonblocking_and_proc_missing_fails_closed(
    tmp_path: Path, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "library"
    album_dir = library / "Artist" / "Album"
    album_dir.mkdir(parents=True)
    album = _album_with_track(db, "Artist/Album/01.flac")
    cover = album_dir / "cover.jpg"
    os.mkfifo(cover)
    local_art = {
        "source": "file",
        "name": "cover.jpg",
        "mtime": 1,
        "size": len(JPEG),
    }
    assert load_local_art(library, album, local_art) is None

    cover.unlink()
    cover.write_bytes(JPEG)
    assert load_local_art(library, album, local_art) == (JPEG, "image/jpeg")

    original_isdir = os.path.isdir
    with monkeypatch.context() as patch:
        patch.setattr(
            os.path,
            "isdir",
            lambda value: False
            if value == "/proc/self/fd"
            else original_isdir(value),
        )
        assert load_local_art(library, album, local_art) is None
    original_exists = os.path.exists
    with monkeypatch.context() as patch:
        patch.setattr(
            os.path,
            "exists",
            lambda value: False
            if str(value).startswith("/proc/self/fd/")
            else original_exists(value),
        )
        assert load_local_art(library, album, local_art) is None
