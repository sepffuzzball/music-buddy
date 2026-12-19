"""Capture a real backend review payload for the frontend wire-contract fixture.

Runs as a normal test.  When ``WRITE_REVIEW_FIXTURE=1`` is set it also rewrites
``frontend/src/__fixtures__/review-backend.json`` from an actual backend run.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

import pytest
from conftest import bootstrap_login, mutation_headers
from fastapi.testclient import TestClient
from mutagen.flac import FLAC
from sqlalchemy import select

from musicbuddy.core import settings_store
from musicbuddy.db.music import Album, Artist, Job, ReviewItem, Track
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.jobs import metadata, quality
from musicbuddy.providers.musicbrainz import FakeMusicBrainzProvider
from musicbuddy.providers.tidal.fake import FakeSourceProvider

TINY_FLAC = base64.b64decode(
    "ZkxhQwAAACISABIAAAAQAAAQCsRC8AAACJ3qd1mm6BHm3yxYfVK3laE2hAAALg0AAABMYXZmNjIu"
    "MTIuMTAyAQAAABUAAABlbmNvZGVyPUxhdmY2Mi4xMi4xMDL/+HkYAAiccwAAAAAAAAUn"
)
COVER_URL = "https://resources.tidal.com/cover.jpg"
FIXTURE_PATH = (
    Path(__file__).resolve().parents[2]
    / "frontend"
    / "src"
    / "__fixtures__"
    / "review-backend.json"
)


def _write_tags(path: Path, tags: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(TINY_FLAC)
    audio = FLAC(str(path))
    audio.clear()
    for key, value in tags.items():
        audio[key] = [value]
    audio.save()


def _write_audio(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(TINY_FLAC)


def _seed_metadata_album(database_url: str, library: Path) -> None:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            artist = Artist(name="Example Artist", extra={})
            db.add(artist)
            db.flush()
            album = Album(
                artist_id=artist.id,
                title="Example Album",
                mbid="example-release-1",
                tidal_id="example-tidal-album-1",
                kind="album",
                status="owned",
                cover=None,
                extra={"available": True, "explicit": False},
            )
            db.add(album)
            db.flush()
            tracks = [
                Track(
                    album_id=album.id,
                    title="Opening track",
                    path="Example Artist/Example Album/01 - Opening track.flac",
                    isrc="ZZAAA2400001",
                    mbid="old-recording-1",
                    confidence=1.0,
                    extra={"disc_number": 1, "track_number": 1},
                ),
                Track(
                    album_id=album.id,
                    title="Second Track",
                    path="Example Artist/Example Album/02 - Second Track.flac",
                    isrc="ZZAAA2400002",
                    mbid="recording-2",
                    confidence=1.0,
                    extra={"disc_number": 1, "track_number": 3},
                ),
                Track(
                    album_id=album.id,
                    title="Orphan",
                    path="Example Artist/Example Album/03 - Orphan.flac",
                    isrc="ZZX000000003",
                    mbid="orphan-recording",
                    confidence=1.0,
                    extra={"disc_number": 2, "track_number": 1},
                ),
            ]
            db.add_all(tracks)
            _write_tags(
                library / tracks[0].path,
                {
                    "TITLE": "Opening track",
                    "TRACKNUMBER": "1",
                    "DISCNUMBER": "1",
                    "MUSICBRAINZ_ALBUMID": "example-release-1",
                    "MUSICBRAINZ_TRACKID": "old-tag-1",
                    "MUSICBRAINZ_RECORDINGID": "old-tag-1",
                },
            )
            _write_tags(
                library / tracks[1].path,
                {
                    "TITLE": "Second Track",
                    "TRACKNUMBER": "3",
                    "DISCNUMBER": "1",
                    "MUSICBRAINZ_ALBUMID": "example-release-1",
                    "MUSICBRAINZ_TRACKID": "recording-2",
                    "MUSICBRAINZ_RECORDINGID": "recording-2",
                },
            )
            _write_tags(
                library / tracks[2].path,
                {
                    "TITLE": "Orphan",
                    "TRACKNUMBER": "1",
                    "DISCNUMBER": "2",
                    "MUSICBRAINZ_ALBUMID": "example-release-1",
                    "MUSICBRAINZ_TRACKID": "orphan-recording",
                },
            )
            db.commit()
    finally:
        engine.dispose()


def _seed_duplicate_groups(database_url: str, library: Path) -> dict[str, list[int]]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            artist = db.scalar(select(Artist).where(Artist.name == "Example Artist"))
            if artist is None:
                artist = Artist(name="Example Artist", extra={})
                db.add(artist)
                db.flush()
            ids: dict[str, list[int]] = {"normal": [], "ambiguous": [], "missing": []}

            def add_track(
                group: str,
                album_title: str,
                relative: str,
                title: str,
                *,
                isrc: str,
                mbid: str | None,
                disc: int,
                number: int,
                quality: dict[str, Any],
            ) -> int:
                album = Album(
                    artist_id=artist.id,
                    title=album_title,
                    kind="album",
                    status="owned",
                    extra={},
                )
                db.add(album)
                db.flush()
                track = Track(
                    album_id=album.id,
                    title=title,
                    path=relative,
                    isrc=isrc,
                    mbid=mbid,
                    confidence=1.0,
                    extra={
                        "disc_number": disc,
                        "track_number": number,
                        "quality": quality,
                    },
                )
                db.add(track)
                db.flush()
                _write_audio(library / relative)
                ids[group].append(int(track.id))
                return int(track.id)

            normal_isrc = "ZZAAA2400101"
            normal_mbid = "dup-normal-recording"
            add_track(
                "normal",
                "Example Album (Deluxe)",
                "Example Artist/Example Album (Deluxe)/01 - Shared Song.flac",
                "Shared Song",
                isrc=normal_isrc,
                mbid=normal_mbid,
                disc=1,
                number=1,
                quality={
                    "format": "audio/flac",
                    "lossless": True,
                    "bit_depth": 16,
                    "sample_rate": 44100,
                    "bitrate": 0,
                },
            )
            add_track(
                "normal",
                "Example Album (Remaster)",
                "Example Artist/Example Album (Remaster)/01 - Shared Song.flac",
                "Shared Song",
                isrc=normal_isrc,
                mbid=normal_mbid,
                disc=1,
                number=1,
                quality={
                    "format": "audio/flac",
                    "lossless": True,
                    "bit_depth": 24,
                    "sample_rate": 96000,
                    "bitrate": None,
                },
            )
            add_track(
                "normal",
                "Shared Song (Single)",
                "Example Artist/Shared Song (Single)/01 - Shared Song.m4a",
                "Shared Song",
                isrc=normal_isrc,
                mbid=normal_mbid,
                disc=1,
                number=1,
                quality={
                    "format": "audio/mp4",
                    "lossless": False,
                    "bit_depth": 0,
                    "sample_rate": 44100,
                    "bitrate": 320000,
                },
            )

            ambiguous_isrc = "ZZAAA2400201"
            add_track(
                "ambiguous",
                "Other Album",
                "Example Artist/Other Album/02 - Maybe Same.flac",
                "Maybe Same",
                isrc=ambiguous_isrc,
                mbid=None,
                disc=1,
                number=2,
                quality={
                    "format": "audio/flac",
                    "lossless": True,
                    "bit_depth": 16,
                    "sample_rate": 44100,
                    "bitrate": None,
                },
            )
            add_track(
                "ambiguous",
                "Live Sessions",
                "Example Artist/Live Sessions/08 - Maybe Same (Live).flac",
                "Maybe Same (Live)",
                isrc=ambiguous_isrc,
                mbid=None,
                disc=1,
                number=8,
                quality={
                    "format": "audio/flac",
                    "lossless": True,
                    "bit_depth": 24,
                    "sample_rate": 48000,
                    "bitrate": None,
                },
            )

            missing_isrc = "ZZAAA2400301"
            missing_mbid = "dup-missing-recording"
            add_track(
                "missing",
                "Harbour Lights",
                "Example Artist/Harbour Lights/03 - Missing Copy.flac",
                "Missing Copy",
                isrc=missing_isrc,
                mbid=missing_mbid,
                disc=1,
                number=3,
                quality={
                    "format": "audio/flac",
                    "lossless": True,
                    "bit_depth": 16,
                    "sample_rate": 44100,
                    "bitrate": None,
                },
            )
            add_track(
                "missing",
                "Coastal Sessions",
                "Example Artist/Coastal Sessions/03 - Missing Copy.flac",
                "Missing Copy",
                isrc=missing_isrc,
                mbid=missing_mbid,
                disc=1,
                number=3,
                quality={
                    "format": "audio/flac",
                    "lossless": True,
                    "bit_depth": 24,
                    "sample_rate": 96000,
                    "bitrate": None,
                },
            )
            db.commit()
            return ids
    finally:
        engine.dispose()


def _run_metadata_verify(
    database_url: str,
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            settings_store.update(
                db,
                {"metadata": {"nights": 1, "autofix": []}},
                app_key=settings.app_key,
            )
            job = Job(
                kind="metadata_verify",
                status="running",
                claim_token="metadata-capture-token",
                payload={},
                extra={},
                progress=0,
            )
            db.add(job)
            db.commit()
            release = {
                "id": "example-release-1",
                "title": "Example Album",
                "media": [
                    {
                        "position": 1,
                        "tracks": [
                            {
                                "position": 1,
                                "number": "1",
                                "title": "Opening Track",
                                "mbid": "recording-1",
                                "isrc": "ZZAAA2400001",
                            },
                            {
                                "position": 2,
                                "number": "2",
                                "title": "Second Track",
                                "mbid": "recording-2",
                                "isrc": "ZZAAA2400002",
                            },
                            {
                                "position": 3,
                                "number": "3",
                                "title": "Third Track",
                                "mbid": "recording-3",
                            },
                            {
                                "position": 4,
                                "number": "4",
                                "title": "Fourth Track",
                                "mbid": "recording-4",
                            },
                        ],
                    }
                ],
            }
            tidal_detail = {
                "id": "example-tidal-album-1",
                "title": "Example Album",
                "artist": "Example Artist",
                "artist_id": "example-tidal-artist-1",
                "cover": COVER_URL,
                "date": "2020-01-01",
                "kind": "album",
                "year": 2020,
                "barcode": "0000000000001",
                "explicit": True,
                "quality": "LOSSLESS",
                "immersive": False,
                "deluxe": False,
                "tracks": [],
            }
            fake_mb = FakeMusicBrainzProvider(
                releases_by_mbid={"example-release-1": release}
            )
            fake_tidal = FakeSourceProvider(albums=[tidal_detail])
            monkeypatch.setattr(
                metadata,
                "musicbrainz_provider_for",
                lambda db_arg, settings_arg: fake_mb,
            )
            monkeypatch.setattr(
                metadata,
                "source_for",
                lambda db_arg, settings_arg: fake_tidal,
            )
            metadata.handle(db, job, settings)
    finally:
        engine.dispose()


def _run_duplicate_scan(database_url: str, settings: Any) -> None:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            job = Job(
                kind="duplicate_scan",
                status="running",
                claim_token="duplicate-capture-token",
                payload={},
                progress=0,
                attempts=1,
            )
            db.add(job)
            db.commit()
            quality.handle(db, job, settings)
    finally:
        engine.dispose()


def _set_proposed(database_url: str, item_id: int, proposed: Any) -> None:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            item = db.get(ReviewItem, item_id)
            assert item is not None
            item.proposed = proposed
            db.commit()
    finally:
        engine.dispose()


def _scrub(value: Any, replacements: list[tuple[str, str]]) -> Any:
    if isinstance(value, str):
        text = value
        for old, new in replacements:
            if old:
                text = text.replace(old, new)
        return text
    if isinstance(value, list):
        return [_scrub(entry, replacements) for entry in value]
    if isinstance(value, dict):
        return {key: _scrub(entry, replacements) for key, entry in value.items()}
    return value


def _capture_body(response: Any) -> dict[str, Any]:
    return {"status": response.status_code, "body": response.json()}


def test_capture_review_fixture(
    settings_factory: Any,
    database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from musicbuddy.main import create_app

    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    _seed_metadata_album(database_url, library)
    duplicate_ids = _seed_duplicate_groups(database_url, library)
    _run_metadata_verify(database_url, settings, monkeypatch)
    _run_duplicate_scan(database_url, settings)

    missing_id = duplicate_ids["missing"][0]
    missing_path = library / "Example Artist/Harbour Lights/03 - Missing Copy.flac"
    missing_path.unlink()

    app = create_app(settings)
    with TestClient(app) as client:
        login = bootstrap_login(client)
        assert login.status_code == 200, login.text
        csrf = str(login.json()["csrf"])
        headers = mutation_headers(csrf)

        counts_response = client.get("/api/review/counts")
        assert counts_response.status_code == 200, counts_response.text
        counts = counts_response.json()

        all_response = client.get("/api/review?kind=all&status=open&limit=50")
        assert all_response.status_code == 200, all_response.text
        all_listing = all_response.json()
        all_items = all_listing["items"]
        drift_items = [item for item in all_items if item["kind"] == "drift"]
        duplicate_items = [item for item in all_items if item["kind"] == "duplicate"]

        drift_by_field: dict[str, dict[str, Any]] = {}
        for item in drift_items:
            drift_by_field.setdefault(str(item["field"]), item)
        for field in (
            "title",
            "track_count",
            "explicit",
            "track_numbers",
            "artwork",
            "ids",
            "availability",
            "track_mapping",
        ):
            assert field in drift_by_field, field

        assert set(item["kind"] for item in all_items) == {"drift", "duplicate"}
        assert len(duplicate_items) == 3
        normal_item = next(
            item
            for item in duplicate_items
            if [c["track_id"] for c in item["candidates"]] == duplicate_ids["normal"]
        )
        missing_item = next(
            item
            for item in duplicate_items
            if missing_id in [c["track_id"] for c in item["candidates"]]
        )

        not_actionable = client.post(
            f"/api/review/{drift_by_field['availability']['id']}/apply",
            json={},
            headers=headers,
        )
        assert not_actionable.status_code == 409, not_actionable.text
        assert not_actionable.json()["code"] == "not_actionable"

        def failing_artwork(
            db_arg: Any,
            settings_arg: Any,
            url: str,
            *,
            max_bytes: int,
        ) -> bytes:
            del db_arg, settings_arg, url, max_bytes
            raise RuntimeError("artwork upstream down")

        monkeypatch.setattr(metadata, "fetch_tidal_artwork", failing_artwork)
        artwork_fetch_failed = client.post(
            f"/api/review/{drift_by_field['artwork']['id']}/apply",
            json={},
            headers=headers,
        )
        assert artwork_fetch_failed.status_code == 502, artwork_fetch_failed.text
        assert artwork_fetch_failed.json()["code"] == "artwork_fetch_failed"

        keeper_missing = client.post(
            f"/api/review/{missing_item['id']}/apply",
            json={"keep_track_id": missing_id},
            headers=headers,
        )
        assert keeper_missing.status_code == 409, keeper_missing.text
        assert keeper_missing.json()["code"] == "keeper_missing"

        normal_keep = duplicate_ids["normal"][1]
        normal_requested = duplicate_ids["normal"][0]
        _set_proposed(
            database_url,
            int(normal_item["id"]),
            {
                "keep_track_id": normal_keep,
                "ops": [
                    {
                        "track_id": normal_requested,
                        "op_id": f"duplicate:{normal_item['id']}:{normal_requested}",
                    }
                ],
            },
        )
        keeper_changed = client.post(
            f"/api/review/{normal_item['id']}/apply",
            json={"keep_track_id": normal_requested},
            headers=headers,
        )
        assert keeper_changed.status_code == 409, keeper_changed.text
        assert keeper_changed.json()["code"] == "keeper_changed"

    capture: dict[str, Any] = {
        "counts": counts,
        "drift": {"items": drift_items, "next_cursor": all_listing["next_cursor"]},
        "duplicate": {
            "items": duplicate_items,
            "next_cursor": all_listing["next_cursor"],
        },
        "errors": {
            "artwork_fetch_failed": _capture_body(artwork_fetch_failed),
            "not_actionable": _capture_body(not_actionable),
            "keeper_missing": _capture_body(keeper_missing),
            "keeper_changed": _capture_body(keeper_changed),
        },
    }
    capture = _scrub(
        capture,
        [
            (str(library.resolve()), "<LIBRARY>"),
            (str(library), "<LIBRARY>"),
            (str(tmp_path.resolve()), "<TMP>"),
            (str(tmp_path), "<TMP>"),
        ],
    )
    if os.environ.get("WRITE_REVIEW_FIXTURE") == "1":
        FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE_PATH.write_text(
            json.dumps(capture, indent=2, ensure_ascii=True) + "\n",
            encoding="utf-8",
        )
