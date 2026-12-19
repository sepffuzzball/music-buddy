"""Review queue API tests (META-03)."""

from __future__ import annotations

import base64
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import (
    bootstrap_login,
    complete_plex_callback,
    mutation_headers,
    start_plex,
)
from fastapi.testclient import TestClient
from mutagen.flac import FLAC
from sqlalchemy import select
from sqlalchemy.orm import Session

from musicbuddy.core import settings_store
from musicbuddy.db.music import Album, Artist, Job, ReviewItem, Track
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.jobs import metadata, quality
from musicbuddy.providers.musicbrainz import FakeMusicBrainzProvider
from musicbuddy.providers.plex import PlexAccount
from musicbuddy.providers.tidal.fake import FakeSourceProvider

TINY_FLAC = base64.b64decode(
    "ZkxhQwAAACISABIAAAAQAAAQCsRC8AAACJ3qd1mm6BHm3yxYfVK3laE2hAAALg0AAABMYXZmNjIu"
    "MTIuMTAyAQAAABUAAABlbmNvZGVyPUxhdmY2Mi4xMi4xMDL/+HkYAAiccwAAAAAAAAUn"
)
COVER_BYTES = b"\xff\xd8\xffcover"


def _admin_login(client: TestClient) -> tuple[str, int]:
    response = bootstrap_login(client)
    assert response.status_code == 200, response.text
    payload = response.json()
    return str(payload["csrf"]), int(payload["user"]["id"])


def _member_login(app: Any, fake_provider: Any) -> tuple[TestClient, str]:
    member_client = TestClient(app)
    _, auth = start_plex(member_client)
    callback = complete_plex_callback(
        member_client,
        fake_provider,
        auth,
        PlexAccount(id=222, username="Member"),
    )
    assert callback.status_code == 302
    session = member_client.get("/api/session").json()
    assert session["user"]["role"] == "member"
    return member_client, str(session["csrf"])


def _seed(
    database_url: str,
    library: Path,
    *,
    album_title: str = "Album",
) -> TaskSeed:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            artist = Artist(name="Artist", extra={})
            db.add(artist)
            db.flush()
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
                title="Old Title",
                path="Artist/Album/01 - Old.flac",
                confidence=1.0,
                extra={"disc_number": 1, "track_number": 1},
            )
            db.add(track)
            db.commit()
            file_path = library / track.path
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_bytes(TINY_FLAC)
            return TaskSeed(
                artist_id=int(artist.id),
                album_id=int(album.id),
                track_id=int(track.id),
                track_path="Artist/Album/01 - Old.flac",
            )
    finally:
        engine.dispose()


class TaskSeed:
    def __init__(
        self,
        *,
        artist_id: int,
        album_id: int,
        track_id: int,
        track_path: str,
    ) -> None:
        self.artist_id = artist_id
        self.album_id = album_id
        self.track_id = track_id
        self.track_path = track_path


def _item(
    database_url: str,
    *,
    dedupe_key: str,
    kind: str = "drift",
    status: str = "open",
    album_id: int | None = None,
    track_id: int | None = None,
    field: str | None = "title",
    current: Any = "Old",
    proposed: Any = "New",
    source: str | None = "musicbrainz",
    candidates: list[Any] | None = None,
    recommended_track_id: int | None = None,
    created_at: datetime | None = None,
) -> int:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            item = ReviewItem(
                kind=kind,
                status=status,
                album_id=album_id,
                track_id=track_id,
                field=field,
                current=current,
                proposed=proposed,
                source=source,
                candidates=list(candidates or []),
                recommended_track_id=recommended_track_id,
                dedupe_key=dedupe_key,
                created_at=created_at or datetime.now(UTC),
            )
            db.add(item)
            db.commit()
            return int(item.id)
    finally:
        engine.dispose()


def _get_item(database_url: str, item_id: int) -> ReviewItem | None:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            return db.get(ReviewItem, item_id)
    finally:
        engine.dispose()


def _seed_duplicate_tracks(
    database_url: str,
    library: Path,
    *,
    mbid: str | None = "mbid-dup",
    album_kind: str = "album",
    specs: list[tuple[str, str, dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    if specs is None:
        specs = [
            (
                "Album",
                "Artist/Album/01 - Song.flac",
                {
                    "format": "audio/flac",
                    "lossless": True,
                    "bit_depth": 16,
                    "sample_rate": 44100,
                    "bitrate": 0,
                },
            ),
            (
                "Single",
                "Artist/Single/01 - Song.flac",
                {
                    "format": "audio/flac",
                    "lossless": True,
                    "bit_depth": 24,
                    "sample_rate": 96000,
                    "bitrate": 0,
                },
            ),
        ]
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            artist = Artist(name="Artist", extra={})
            db.add(artist)
            db.flush()
            rows: list[dict[str, Any]] = []
            for album_title, relative, track_quality in specs:
                album = Album(
                    artist_id=artist.id,
                    title=album_title,
                    kind=album_kind,
                    status="owned",
                    extra={},
                )
                db.add(album)
                db.flush()
                track = Track(
                    album_id=album.id,
                    title="Song",
                    path=relative,
                    isrc="USAAA2400001",
                    mbid=mbid,
                    confidence=1.0,
                    extra={
                        "disc_number": 1,
                        "track_number": 1,
                        "quality": track_quality,
                    },
                )
                db.add(track)
                db.flush()
                file_path = library / relative
                file_path.parent.mkdir(parents=True, exist_ok=True)
                file_path.write_bytes(TINY_FLAC)
                rows.append(
                    {
                        "album_id": int(album.id),
                        "album_title": album_title,
                        "track_id": int(track.id),
                        "path": relative,
                        "quality": track_quality,
                    }
                )
            db.commit()
            return rows
    finally:
        engine.dispose()


def _run_duplicate_scan(database_url: str, settings: Any) -> int:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            job = Job(
                kind="duplicate_scan",
                status="running",
                claim_token="duplicate-scan-token",
                payload={},
                progress=0,
                attempts=1,
            )
            db.add(job)
            db.commit()
            quality.handle(db, job, settings)
            item = db.scalar(
                select(ReviewItem)
                .where(ReviewItem.kind == "duplicate")
                .order_by(ReviewItem.id.desc())
                .limit(1)
            )
            assert item is not None
            return int(item.id)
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


def test_review_list_filters_paginates_and_counts(
    client: TestClient, database_url: str, tmp_path: Path
) -> None:
    csrf, _ = _admin_login(client)
    seed = _seed(database_url, tmp_path / "library")
    now = datetime.now(UTC)
    oldest = _item(
        database_url,
        dedupe_key="drift:a",
        album_id=seed.album_id,
        track_id=seed.track_id,
        current="Old Title",
        proposed="New Title",
        created_at=now - timedelta(minutes=3),
    )
    middle = _item(
        database_url,
        dedupe_key="dup:b",
        kind="duplicate",
        field=None,
        current=None,
        proposed=None,
        source=None,
        candidates=[seed.track_id, seed.track_id + 1],
        recommended_track_id=seed.track_id,
        created_at=now - timedelta(minutes=2),
    )
    newest = _item(
        database_url,
        dedupe_key="drift:c",
        album_id=seed.album_id,
        field="explicit",
        current=False,
        proposed=True,
        source="tidal",
        created_at=now - timedelta(minutes=1),
    )
    _item(
        database_url,
        dedupe_key="drift:applied",
        album_id=seed.album_id,
        status="applied",
        created_at=now,
    )

    first = client.get("/api/review?kind=all&status=open&limit=1")
    assert first.status_code == 200, first.text
    payload = first.json()
    assert [item["id"] for item in payload["items"]] == [newest]
    assert payload["next_cursor"] is not None
    item = payload["items"][0]
    assert item["kind"] == "drift"
    assert item["status"] == "open"
    assert item["album"] == {"id": seed.album_id, "title": "Album", "artist": "Artist"}
    assert item["track"] is None
    assert item["field"] == "explicit"
    assert item["source"] == "tidal"

    second = client.get(
        f"/api/review?kind=all&status=open&limit=1&cursor={payload['next_cursor']}"
    )
    assert second.status_code == 200, second.text
    assert [item["id"] for item in second.json()["items"]] == [middle]
    dup_item = second.json()["items"][0]
    assert dup_item["recommended_track_id"] == seed.track_id
    assert dup_item["ambiguous"] is False
    assert [c["track_id"] for c in dup_item["candidates"]] == [seed.track_id]
    candidate = dup_item["candidates"][0]
    assert set(candidate) == {
        "track_id",
        "album_id",
        "album_title",
        "artist",
        "disc",
        "number",
        "title",
        "path",
        "quality",
        "exists",
    }
    assert candidate["album_id"] == seed.album_id
    assert candidate["album_title"] == "Album"
    assert candidate["artist"] == "Artist"
    assert candidate["disc"] == 1
    assert candidate["number"] == 1
    assert candidate["title"] == "Old Title"
    assert candidate["path"] == seed.track_path
    assert isinstance(candidate["exists"], bool)
    assert candidate["quality"] == {
        "codec": None,
        "bit_depth": None,
        "sample_rate": None,
        "bitrate": None,
    }
    cursor2 = second.json()["next_cursor"]
    assert cursor2 is not None

    third = client.get(f"/api/review?kind=all&status=open&limit=1&cursor={cursor2}")
    assert third.status_code == 200, third.text
    assert [item["id"] for item in third.json()["items"]] == [oldest]
    third_item = third.json()["items"][0]
    assert third_item["track"] == {
        "id": seed.track_id,
        "title": "Old Title",
        "disc": 1,
        "number": 1,
    }
    assert third_item["current"] == "Old Title"
    assert third_item["proposed"] == "New Title"
    assert third.json()["next_cursor"] is None

    drift_only = client.get("/api/review?kind=drift&status=open&limit=10")
    assert drift_only.status_code == 200, drift_only.text
    assert [item["id"] for item in drift_only.json()["items"]] == [newest, oldest]

    duplicate_only = client.get("/api/review?kind=duplicate&status=open")
    assert [item["id"] for item in duplicate_only.json()["items"]] == [middle]

    applied = client.get("/api/review?kind=all&status=applied")
    assert len(applied.json()["items"]) == 1

    counts = client.get("/api/review/counts")
    assert counts.status_code == 200
    assert counts.json() == {"drift": 2, "duplicate": 1}

    invalid = client.get("/api/review?cursor=not-a-cursor")
    assert invalid.status_code == 400


def test_review_apply_drift_dismiss_and_conflicts(
    settings_factory: Any,
    database_url: str,
    tmp_path: Path,
) -> None:
    from musicbuddy.main import create_app

    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    app = create_app(settings)
    with TestClient(app) as client:
        csrf, admin_id = _admin_login(client)
        seed = _seed(database_url, library)
        title_item = _item(
            database_url,
            dedupe_key="drift:title",
            album_id=seed.album_id,
            track_id=seed.track_id,
            field="title",
            current="Old Title",
            proposed="New Title",
        )
        dismiss_item = _item(
            database_url,
            dedupe_key="drift:dismiss",
            album_id=seed.album_id,
            field="explicit",
            current=False,
            proposed=True,
            source="tidal",
        )

        headers = mutation_headers(csrf)
        no_csrf = client.post(f"/api/review/{title_item}/apply", json={})
        assert no_csrf.status_code == 403

        applied = client.post(f"/api/review/{title_item}/apply", json={}, headers=headers)
        assert applied.status_code == 200, applied.text
        assert applied.json()["status"] == "applied"
        stored = _get_item(database_url, title_item)
        assert stored is not None
        assert stored.status == "applied"
        assert stored.resolved_at is not None
        assert stored.resolved_by == admin_id

        engine = create_engine_from_url(database_url)
        try:
            factory = make_session_factory(engine)
            with factory() as db:
                track = db.get(Track, seed.track_id)
                assert track is not None
                assert track.title == "New Title"
        finally:
            engine.dispose()

        again = client.post(f"/api/review/{title_item}/apply", json={}, headers=headers)
        assert again.status_code == 409

        dismissed = client.post(
            f"/api/review/{dismiss_item}/dismiss", json={}, headers=headers
        )
        assert dismissed.status_code == 200, dismissed.text
        assert dismissed.json()["status"] == "dismissed"
        stored_dismiss = _get_item(database_url, dismiss_item)
        assert stored_dismiss is not None
        assert stored_dismiss.resolved_by == admin_id
        twice = client.post(
            f"/api/review/{dismiss_item}/dismiss", json={}, headers=headers
        )
        assert twice.status_code == 409

        missing = client.post("/api/review/999999/apply", json={}, headers=headers)
        assert missing.status_code == 404


def test_review_apply_duplicate_uses_quality_resolver(
    settings_factory: Any,
    database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from musicbuddy.main import create_app

    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    app = create_app(settings)
    calls: list[tuple[int, int]] = []

    def fake_resolve(
        db: Session, settings_arg: Any, item: ReviewItem, keep_track_id: int
    ) -> None:
        calls.append((int(item.id), int(keep_track_id)))
        item.status = "applied"
        item.resolved_at = datetime.now(UTC)

    monkeypatch.setattr(quality, "resolve_duplicate", fake_resolve)
    with TestClient(app) as client:
        csrf, admin_id = _admin_login(client)
        seed = _seed(database_url, library)
        item_id = _item(
            database_url,
            dedupe_key="dup:1",
            kind="duplicate",
            field=None,
            current=None,
            proposed=None,
            source=None,
            candidates=[seed.track_id, seed.track_id + 1],
            recommended_track_id=seed.track_id,
        )
        headers = mutation_headers(csrf)
        missing_keep = client.post(
            f"/api/review/{item_id}/apply", json={}, headers=headers
        )
        assert missing_keep.status_code == 422

        response = client.post(
            f"/api/review/{item_id}/apply",
            json={"keep_track_id": seed.track_id},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "applied"
        assert calls == [(item_id, seed.track_id)]
        stored = _get_item(database_url, item_id)
        assert stored is not None
        assert stored.resolved_by == admin_id


def test_review_api_is_admin_only(
    app: Any, fake_provider: Any, database_url: str, tmp_path: Path
) -> None:
    seed = _seed(database_url, tmp_path / "library")
    item_id = _item(
        database_url,
        dedupe_key="drift:title",
        album_id=seed.album_id,
        field="title",
    )
    member_client, member_csrf = _member_login(app, fake_provider)
    assert member_client.get("/api/review").status_code == 403
    assert member_client.get("/api/review/counts").status_code == 403
    assert (
        member_client.post(
            f"/api/review/{item_id}/dismiss",
            headers=mutation_headers(member_csrf),
        ).status_code
        == 403
    )

    admin_client = TestClient(app)
    csrf, _ = _admin_login(admin_client)
    assert admin_client.get("/api/review").status_code == 200
    assert admin_client.post(
        f"/api/review/{item_id}/dismiss",
        headers=mutation_headers(csrf),
    ).status_code == 200


def test_review_duplicate_wire_shape_from_duplicate_scan(
    settings_factory: Any,
    database_url: str,
    tmp_path: Path,
) -> None:
    from musicbuddy.main import create_app

    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    app = create_app(settings)
    specs = [
        (
            "Album",
            "Artist/Album/01 - Song.flac",
            {
                "format": "audio/flac",
                "lossless": True,
                "bit_depth": 16,
                "sample_rate": 44100,
                "bitrate": 0,
            },
        ),
        (
            "Single",
            "Artist/Single/01 - Song.flac",
            {
                "format": "audio/mp4",
                "lossless": False,
                "bit_depth": 0,
                "sample_rate": 44100,
                "bitrate": 320000,
            },
        ),
        (
            "Deluxe",
            "Artist/Deluxe/01 - Song.flac",
            {
                "format": "audio/flac",
                "lossless": True,
                "bit_depth": 24,
                "sample_rate": 96000,
                "bitrate": None,
            },
        ),
    ]
    rows = _seed_duplicate_tracks(database_url, library, specs=specs)
    item_id = _run_duplicate_scan(database_url, settings)
    (library / rows[1]["path"]).unlink()

    with TestClient(app) as client:
        _admin_login(client)
        response = client.get("/api/review?kind=duplicate&status=open")
        assert response.status_code == 200, response.text
        items = response.json()["items"]
        assert len(items) == 1
        item = items[0]
        assert item["id"] == item_id
        assert item["kind"] == "duplicate"
        assert item["ambiguous"] is False
        assert item["recommended_track_id"] == rows[2]["track_id"]
        candidates = item["candidates"]
        assert [c["track_id"] for c in candidates] == [
            rows[0]["track_id"],
            rows[1]["track_id"],
            rows[2]["track_id"],
        ]
        expected_keys = {
            "track_id",
            "album_id",
            "album_title",
            "artist",
            "disc",
            "number",
            "title",
            "path",
            "quality",
            "exists",
        }
        for candidate in candidates:
            assert set(candidate) == expected_keys
            assert set(candidate["quality"]) == {
                "codec",
                "bit_depth",
                "sample_rate",
                "bitrate",
            }
            assert candidate["disc"] == 1
            assert candidate["number"] == 1
            assert candidate["title"] == "Song"
            assert candidate["artist"] == "Artist"
        by_id = {c["track_id"]: c for c in candidates}
        first = by_id[rows[0]["track_id"]]
        assert first["album_id"] == rows[0]["album_id"]
        assert first["album_title"] == "Album"
        assert first["path"] == rows[0]["path"]
        assert first["exists"] is True
        assert first["quality"] == {
            "codec": "FLAC",
            "bit_depth": 16,
            "sample_rate": 44100,
            "bitrate": None,
        }
        second = by_id[rows[1]["track_id"]]
        assert second["album_title"] == "Single"
        assert second["path"] == rows[1]["path"]
        assert second["exists"] is False
        assert second["quality"] == {
            "codec": "AAC",
            "bit_depth": None,
            "sample_rate": 44100,
            "bitrate": 320,
        }
        third = by_id[rows[2]["track_id"]]
        assert third["album_title"] == "Deluxe"
        assert third["exists"] is True
        assert third["quality"] == {
            "codec": "FLAC",
            "bit_depth": 24,
            "sample_rate": 96000,
            "bitrate": None,
        }


def test_review_duplicate_scan_marks_missing_mbid_group_ambiguous(
    settings_factory: Any,
    database_url: str,
    tmp_path: Path,
) -> None:
    from musicbuddy.main import create_app

    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    app = create_app(settings)
    rows = _seed_duplicate_tracks(database_url, library, mbid=None)
    _run_duplicate_scan(database_url, settings)

    with TestClient(app) as client:
        _admin_login(client)
        response = client.get("/api/review?kind=duplicate&status=open")
        assert response.status_code == 200, response.text
        item = response.json()["items"][0]
        assert item["ambiguous"] is True
        assert item["recommended_track_id"] == rows[1]["track_id"]
        assert [c["track_id"] for c in item["candidates"]] == [
            rows[0]["track_id"],
            rows[1]["track_id"],
        ]


def test_review_apply_duplicate_maps_keeper_errors(
    settings_factory: Any,
    database_url: str,
    tmp_path: Path,
) -> None:
    from musicbuddy.main import create_app

    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    app = create_app(settings)
    rows = _seed_duplicate_tracks(database_url, library)
    item_id = _run_duplicate_scan(database_url, settings)
    low, high = rows

    with TestClient(app) as client:
        csrf, _ = _admin_login(client)
        headers = mutation_headers(csrf)

        invalid = client.post(
            f"/api/review/{item_id}/apply",
            json={"keep_track_id": 999999},
            headers=headers,
        )
        assert invalid.status_code == 422

        (library / high["path"]).unlink()
        missing = client.post(
            f"/api/review/{item_id}/apply",
            json={"keep_track_id": high["track_id"]},
            headers=headers,
        )
        assert missing.status_code == 409
        assert missing.json() == {
            "detail": (
                "The copy you chose is no longer there. "
                "Rescan duplicates and try again."
            ),
            "code": "keeper_missing",
        }
        stored = _get_item(database_url, item_id)
        assert stored is not None
        assert stored.status == "open"

        _set_proposed(
            database_url,
            item_id,
            {
                "keep_track_id": high["track_id"],
                "ops": [
                    {
                        "track_id": low["track_id"],
                        "op_id": f"duplicate:{item_id}:{low['track_id']}",
                    }
                ],
            },
        )
        changed = client.post(
            f"/api/review/{item_id}/apply",
            json={"keep_track_id": low["track_id"]},
            headers=headers,
        )
        assert changed.status_code == 409
        assert changed.json() == {
            "detail": "The duplicate group changed since it was loaded",
            "code": "keeper_changed",
        }
        stored = _get_item(database_url, item_id)
        assert stored is not None
        assert stored.status == "open"


def test_review_dismiss_duplicate_with_persisted_plan_conflicts_and_apply_retries(
    settings_factory: Any,
    database_url: str,
    tmp_path: Path,
) -> None:
    from musicbuddy.main import create_app

    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    app = create_app(settings)
    rows = _seed_duplicate_tracks(database_url, library)
    item_id = _run_duplicate_scan(database_url, settings)
    low, high = rows
    op_id = f"duplicate:{item_id}:{low['track_id']}"
    _set_proposed(
        database_url,
        item_id,
        {
            "keep_track_id": high["track_id"],
            "ops": [{"track_id": low["track_id"], "op_id": op_id}],
        },
    )

    with TestClient(app) as client:
        csrf, admin_id = _admin_login(client)
        headers = mutation_headers(csrf)

        dismissed = client.post(
            f"/api/review/{item_id}/dismiss",
            json={},
            headers=headers,
        )
        assert dismissed.status_code == 409, dismissed.text
        assert dismissed.json() == {
            "detail": (
                "This duplicate is being resolved. "
                "Finish keeping the chosen copy first."
            ),
            "code": "resolution_in_progress",
        }
        stored = _get_item(database_url, item_id)
        assert stored is not None
        assert stored.status == "open"
        assert stored.proposed == {
            "keep_track_id": high["track_id"],
            "ops": [{"track_id": low["track_id"], "op_id": op_id}],
        }

        applied = client.post(
            f"/api/review/{item_id}/apply",
            json={"keep_track_id": high["track_id"]},
            headers=headers,
        )
        assert applied.status_code == 200, applied.text
        assert applied.json()["status"] == "applied"

    stored = _get_item(database_url, item_id)
    assert stored is not None
    assert stored.status == "applied"
    assert stored.resolved_by == admin_id
    assert not (library / low["path"]).exists()
    assert (library / high["path"]).is_file()


def test_review_dismiss_waits_for_item_lock_then_sees_persisted_plan(
    settings_factory: Any,
    database_url: str,
    tmp_path: Path,
) -> None:
    from musicbuddy.main import create_app

    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    app = create_app(settings)
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as seed_db:
            artist = Artist(name="Artist", extra={})
            seed_db.add(artist)
            seed_db.flush()
            album = Album(
                artist_id=artist.id,
                title="Album",
                kind="album",
                status="owned",
                extra={},
            )
            seed_db.add(album)
            seed_db.flush()
            track = Track(
                album_id=album.id,
                title="Song",
                path="Artist/Album/01 - Song.flac",
                confidence=1.0,
                extra={},
            )
            seed_db.add(track)
            seed_db.commit()
            keep_track_id = int(track.id)
            removed_track_id = keep_track_id + 10
        item_id = _item(
            database_url,
            dedupe_key="dup:locked-dismiss",
            kind="duplicate",
            field=None,
            current=None,
            proposed=None,
            source=None,
            candidates=[keep_track_id, removed_track_id],
            recommended_track_id=keep_track_id,
        )
        plan = {
            "keep_track_id": keep_track_id,
            "ops": [
                {
                    "track_id": removed_track_id,
                    "op_id": f"duplicate:{item_id}:{removed_track_id}",
                }
            ],
        }
        with TestClient(app) as client:
            csrf, _ = _admin_login(client)
            headers = mutation_headers(csrf)
            result: dict[str, Any] = {}

            def dismiss() -> None:
                try:
                    result["response"] = client.post(
                        f"/api/review/{item_id}/dismiss",
                        json={},
                        headers=headers,
                    )
                except BaseException as exc:  # pragma: no cover - surfaced below
                    result["error"] = exc

            with factory() as holder:
                locked = holder.execute(
                    select(ReviewItem)
                    .where(ReviewItem.id == item_id)
                    .with_for_update()
                ).scalar_one()
                locked.proposed = plan
                holder.flush()
                thread = threading.Thread(target=dismiss)
                thread.start()
                time.sleep(0.5)
                assert thread.is_alive(), "dismiss should wait for the review row lock"
                holder.commit()
                thread.join(timeout=5)
                assert not thread.is_alive()
            assert "error" not in result
            response = result["response"]
            assert response.status_code == 409, response.text
            assert response.json() == {
                "detail": (
                    "This duplicate is being resolved. "
                    "Finish keeping the chosen copy first."
                ),
                "code": "resolution_in_progress",
            }
            stored = _get_item(database_url, item_id)
            assert stored is not None
            assert stored.status == "open"
            assert stored.proposed == plan
    finally:
        engine.dispose()


def _write_tags(path: Path, tags: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(TINY_FLAC)
    audio = FLAC(str(path))
    audio.clear()
    for key, value in tags.items():
        audio[key] = [value]
    audio.save()


def test_review_drift_wire_contract_from_metadata_job(
    settings_factory: Any,
    database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from musicbuddy.main import create_app

    library = tmp_path / "library"
    settings = settings_factory(library_path=str(library))
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as db:
            settings_store.update(
                db,
                {"metadata": {"nights": 1, "autofix": []}},
                app_key=settings.app_key,
            )
            artist = Artist(name="Artist", extra={})
            db.add(artist)
            db.flush()
            album = Album(
                artist_id=artist.id,
                title="Album",
                mbid="rel-1",
                tidal_id="2001",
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
                    title="Old One",
                    path="Artist/Album/01 - Old One.flac",
                    isrc="USAAA2400001",
                    mbid="old-1",
                    confidence=1.0,
                    extra={"disc_number": 1, "track_number": 1},
                ),
                Track(
                    album_id=album.id,
                    title="Old Two",
                    path="Artist/Album/02 - Old Two.flac",
                    isrc="USAAA2400002",
                    mbid="rec-2",
                    confidence=1.0,
                    extra={"disc_number": 1, "track_number": 3},
                ),
                Track(
                    album_id=album.id,
                    title="Orphan",
                    path="Artist/Album/03 - Orphan.flac",
                    isrc="USX000000003",
                    mbid="orphan",
                    confidence=1.0,
                    extra={"disc_number": 2, "track_number": 1},
                ),
            ]
            db.add_all(tracks)
            db.flush()
            album_id = int(album.id)
            _write_tags(
                library / tracks[0].path,
                {
                    "TITLE": "Old One",
                    "TRACKNUMBER": "1",
                    "DISCNUMBER": "1",
                    "MUSICBRAINZ_ALBUMID": "rel-1",
                    "MUSICBRAINZ_TRACKID": "old-tag",
                    "MUSICBRAINZ_RECORDINGID": "old-tag",
                },
            )
            _write_tags(
                library / tracks[1].path,
                {
                    "TITLE": "Old Two",
                    "TRACKNUMBER": "3",
                    "DISCNUMBER": "1",
                    "MUSICBRAINZ_ALBUMID": "rel-1",
                    "MUSICBRAINZ_TRACKID": "rec-2",
                    "MUSICBRAINZ_RECORDINGID": "rec-2",
                },
            )
            _write_tags(
                library / tracks[2].path,
                {
                    "TITLE": "Orphan",
                    "TRACKNUMBER": "1",
                    "DISCNUMBER": "2",
                    "MUSICBRAINZ_ALBUMID": "rel-1",
                    "MUSICBRAINZ_TRACKID": "orphan",
                },
            )
            job = Job(
                kind="metadata_verify",
                status="running",
                claim_token="metadata-token",
                payload={},
                extra={},
                progress=0,
            )
            db.add(job)
            db.commit()

            release = {
                "id": "rel-1",
                "title": "Album",
                "media": [
                    {
                        "position": 1,
                        "tracks": [
                            {
                                "position": 1,
                                "number": "1",
                                "title": "New One",
                                "mbid": "rec-1",
                                "isrc": "USAAA2400001",
                            },
                            {
                                "position": 2,
                                "number": "2",
                                "title": "Old Two",
                                "mbid": "rec-2",
                                "isrc": "USAAA2400002",
                            },
                            {
                                "position": 3,
                                "number": "3",
                                "title": "Third",
                                "mbid": "rec-3",
                            },
                            {
                                "position": 4,
                                "number": "4",
                                "title": "Fourth",
                                "mbid": "rec-4",
                            },
                        ],
                    }
                ],
            }
            tidal_detail = {
                "id": "2001",
                "title": "Album",
                "artist": "Artist",
                "artist_id": "1001",
                "cover": "https://resources.tidal.com/cover.jpg",
                "date": "2024-01-01",
                "kind": "album",
                "year": 2024,
                "barcode": "0123456789012",
                "explicit": True,
                "quality": "LOSSLESS",
                "immersive": False,
                "deluxe": False,
                "tracks": [],
            }
            fake_mb = FakeMusicBrainzProvider(releases_by_mbid={"rel-1": release})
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

        app = create_app(settings)
        with TestClient(app) as client:
            csrf, _ = _admin_login(client)
            listing = client.get("/api/review?kind=drift&status=open&limit=50")
            assert listing.status_code == 200, listing.text
            items = listing.json()["items"]
            by_field = {item["field"]: item for item in items}
            assert set(by_field) == {
                "title",
                "ids",
                "track_numbers",
                "track_count",
                "track_mapping",
                "availability",
                "explicit",
                "artwork",
            }

            title_item = by_field["title"]
            assert title_item["value_type"] == "text"
            assert title_item["actionable"] is True
            assert title_item["current"] == "Old One"
            assert title_item["proposed"] == "New One"

            ids_item = by_field["ids"]
            assert ids_item["value_type"] == "ids"
            assert ids_item["actionable"] is True
            assert ids_item["current"] == {"db": "old-1", "tag": "old-tag"}
            assert ids_item["proposed"] == {"mbid": "rec-1"}

            position_item = by_field["track_numbers"]
            assert position_item["value_type"] == "track_position"
            assert position_item["actionable"] is True
            assert position_item["current"] == {"disc": 1, "number": 3}
            assert position_item["proposed"] == {"disc": 1, "number": 2}

            count_item = by_field["track_count"]
            assert count_item["value_type"] == "number"
            assert count_item["actionable"] is False
            assert count_item["current"] == 3
            assert count_item["proposed"] == 4

            mapping_item = by_field["track_mapping"]
            assert mapping_item["value_type"] == "info"
            assert mapping_item["actionable"] is False
            assert mapping_item["current"] == "Orphan"
            assert mapping_item["proposed"] == "No matching MusicBrainz recording"

            availability_item = by_field["availability"]
            assert availability_item["value_type"] == "availability"
            assert availability_item["actionable"] is False
            assert availability_item["current"] == {"available": True}
            assert availability_item["proposed"] == {"available": False}

            explicit_item = by_field["explicit"]
            assert explicit_item["value_type"] == "bool"
            assert explicit_item["actionable"] is True
            assert explicit_item["current"] is False
            assert explicit_item["proposed"] is True

            artwork_item = by_field["artwork"]
            assert artwork_item["value_type"] == "image"
            assert artwork_item["actionable"] is True
            assert artwork_item["current"] is None
            assert artwork_item["proposed"] == {
                "url": "https://resources.tidal.com/cover.jpg"
            }

            headers = mutation_headers(csrf)
            not_actionable = client.post(
                f"/api/review/{availability_item['id']}/apply",
                json={},
                headers=headers,
            )
            assert not_actionable.status_code == 409, not_actionable.text
            assert not_actionable.json() == {
                "detail": "This item is informational.",
                "code": "not_actionable",
            }
            still_open = _get_item(database_url, int(availability_item["id"]))
            assert still_open is not None
            assert still_open.status == "open"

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
            failed = client.post(
                f"/api/review/{artwork_item['id']}/apply",
                json={},
                headers=headers,
            )
            assert failed.status_code == 502, failed.text
            assert failed.json() == {
                "detail": "Couldn't fetch the artwork. Try again later.",
                "code": "artwork_fetch_failed",
            }
            still_open_art = _get_item(database_url, int(artwork_item["id"]))
            assert still_open_art is not None
            assert still_open_art.status == "open"
            with factory() as db:
                unchanged = db.get(Album, album_id)
                assert unchanged is not None
                assert unchanged.cover is None

            monkeypatch.setattr(
                metadata,
                "fetch_tidal_artwork",
                lambda db_arg, settings_arg, url, *, max_bytes: COVER_BYTES,
            )
            applied = client.post(
                f"/api/review/{artwork_item['id']}/apply",
                json={},
                headers=headers,
            )
            assert applied.status_code == 200, applied.text
            assert applied.json()["status"] == "applied"
            assert applied.json()["value_type"] == "image"
            with factory() as db:
                updated = db.get(Album, album_id)
                assert updated is not None
                assert updated.cover == "https://resources.tidal.com/cover.jpg"
            audio = FLAC(str(library / "Artist" / "Album" / "01 - Old One.flac"))
            assert any(picture.data == COVER_BYTES for picture in audio.pictures)
    finally:
        engine.dispose()
