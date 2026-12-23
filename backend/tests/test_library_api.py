from __future__ import annotations

import hashlib
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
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
from sqlalchemy import delete, select

from musicbuddy.core.artwork import local_art_hash
from musicbuddy.core.security import utcnow
from musicbuddy.db.discovery import Recommendation
from musicbuddy.db.models import User
from musicbuddy.db.music import (
    Album,
    Artist,
    Job,
    JobRun,
    Notification,
    Track,
    UsageLedger,
)
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.discovery.fake import FakeCatalog
from musicbuddy.discovery.sources import DiscoveryProviders
from musicbuddy.providers.plex import PlexAccount
from musicbuddy.providers.tidal import FakeSourceProvider

ADMIN_MBID = "123e4567-e89b-12d3-a456-426614174000"


@pytest.fixture(autouse=True)
def _clean_music_tables(database_url: str) -> Iterator[None]:
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    with factory() as db:
        db.execute(delete(Track))
        db.execute(delete(Album))
        db.execute(delete(Job))
        db.execute(delete(Artist))
        db.commit()
    engine.dispose()
    yield


def _admin_login(client: TestClient) -> tuple[str, int]:
    response = bootstrap_login(client)
    assert response.status_code == 200, response.text
    payload = response.json()
    return str(payload["csrf"]), int(payload["user"]["id"])


def _member_login(app: Any, fake_provider: Any) -> tuple[TestClient, str, int]:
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
    return member_client, str(session["csrf"]), int(session["user"]["id"])


def _install_tidal_artists(app: Any, artists: dict[str, str]) -> None:
    rows = [{"id": tidal_id, "name": name} for tidal_id, name in artists.items()]
    app.state.tidal_source_factory = lambda db, settings: FakeSourceProvider(
        artists=rows
    )


def _seed_library(app: Any) -> dict[str, int]:
    with app.state.session_factory() as db:
        zebra = Artist(
            name="Zebra Head",
            tidal_id="10101",
            monitored=True,
            policy="albums",
            extra={},
        )
        alpha = Artist(name="Alpha", tidal_id="10102", extra={})
        db.add_all([zebra, alpha])
        db.flush()

        zebra_album = Album(
            artist_id=zebra.id,
            title="Zebra Album",
            tidal_id="20201",
            release_date=date(2020, 5, 1),
            kind="album",
            status="owned",
            cover="https://covers.example/zebra.jpg",
            extra={"quality": "hi_res_lossless"},
        )
        other_album = Album(
            artist_id=alpha.id,
            title="Other Album",
            tidal_id="20202",
            kind="album",
            status="owned",
            cover=None,
            extra={"quality": "lossless"},
        )
        third_album = Album(
            artist_id=alpha.id,
            title="Third Album",
            tidal_id="20203",
            kind="ep",
            status="wanted",
            cover=None,
            extra={},
        )
        db.add_all([zebra_album, other_album, third_album])
        db.flush()

        low_track = Track(
            album_id=zebra_album.id,
            title="Low Match",
            path="/library/zebra/01.flac",
            confidence=0.4,
            extra={},
        )
        good_track = Track(
            album_id=zebra_album.id,
            title="Good Match",
            path="/library/zebra/02.flac",
            mbid="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            confidence=1.0,
            extra={},
        )
        db.add_all([low_track, good_track])
        db.commit()
        return {
            "zebra": zebra.id,
            "zebra_album": zebra_album.id,
            "low_track": low_track.id,
            "good_track": good_track.id,
        }


def test_library_requires_auth_filters_paginates_and_omits_secrets(
    client: TestClient, app: Any
) -> None:
    assert client.get("/api/library").status_code == 401

    _admin_login(client)
    ids = _seed_library(app)

    response = client.get("/api/library")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total"] == 3

    assert len(payload["artists"]) == 2
    first_artist = payload["artists"][0]
    assert first_artist == {
        "id": payload["artists"][0]["id"],
        "name": "Alpha",
        "tidal_id": "10102",
        "monitored": False,
        "policy": "all",
    }

    assert len(payload["albums"]) == 3
    albums_by_id = {album["id"]: album for album in payload["albums"]}
    zebra_album = albums_by_id[ids["zebra_album"]]
    assert zebra_album == {
        "id": ids["zebra_album"],
        "title": "Zebra Album",
        "artist": "Zebra Head",
        "artist_id": ids["zebra"],
        "tidal_id": "20201",
        "cover": "https://covers.example/zebra.jpg",
        "date": "2020-05-01",
        "kind": "album",
        "status": "owned",
        "tracks": 2,
        "quality": "hi_res_lossless",
    }
    assert "path" not in zebra_album
    assert all("path" not in album for album in payload["albums"])

    unknown_quality = [
        album for album in payload["albums"] if album["title"] == "Third Album"
    ][0]
    assert unknown_quality["quality"] == "unknown"
    assert unknown_quality["tracks"] == 0

    assert len(payload["review"]) == 1
    assert payload["review"][0] == {
        "id": ids["low_track"],
        "title": "Low Match",
        "artist": "Zebra Head",
        "album": "Zebra Album",
        "confidence": 0.4,
    }
    assert all("path" not in item for item in payload["review"])

    filtered = client.get("/api/library", params={"q": "zebra"}).json()
    assert filtered["total"] == 1
    assert [album["title"] for album in filtered["albums"]] == ["Zebra Album"]
    assert [artist["name"] for artist in filtered["artists"]] == ["Zebra Head"]
    assert [item["id"] for item in filtered["review"]] == [ids["low_track"]]

    literal_percent = client.get("/api/library", params={"q": "%"}).json()
    assert literal_percent["total"] == 0
    assert literal_percent["albums"] == []
    assert literal_percent["artists"] == []
    assert literal_percent["review"] == []

    paginated = client.get("/api/library", params={"limit": 2, "offset": 1}).json()
    assert paginated["total"] == 3
    assert [album["title"] for album in paginated["albums"]] == [
        "Third Album",
        "Zebra Album",
    ]
    assert [artist["name"] for artist in paginated["artists"]] == ["Zebra Head"]
    assert paginated["review"] == []

    capped = client.get("/api/library", params={"limit": 999}).json()
    assert len(capped["albums"]) == 3
    assert client.get("/api/library", params={"offset": -1}).status_code == 422
    assert client.get("/api/library", params={"limit": 0}).status_code == 422



def test_album_cover_uses_local_art_url_and_serves_bytes_with_cache(
    client: TestClient, app: Any, tmp_path: Path
) -> None:
    assert client.get("/api/library/albums/1/cover").status_code == 401
    _admin_login(client)
    library = tmp_path / "library"
    album_dir = library / "Artist" / "Album"
    album_dir.mkdir(parents=True)
    cover_bytes = b"\xff\xd8\xff\xe0local-cover"
    (album_dir / "cover.jpg").write_bytes(cover_bytes)
    app.state.settings.library_path = str(library)

    local_art = {
        "source": "file",
        "name": "cover.jpg",
        "mtime": int((album_dir / "cover.jpg").stat().st_mtime),
        "size": len(cover_bytes),
    }
    remote_cover = "https://covers.example/remote.jpg"
    with app.state.session_factory() as db:
        artist = Artist(name="Cover Artist", tidal_id="99001", extra={})
        db.add(artist)
        db.flush()
        album = Album(
            artist_id=artist.id,
            title="Cover Album",
            tidal_id="99002",
            kind="album",
            status="owned",
            cover=remote_cover,
            extra={"local_art": local_art},
        )
        remote_album = Album(
            artist_id=artist.id,
            title="Remote Album",
            tidal_id="99003",
            kind="album",
            status="owned",
            cover=remote_cover,
            extra={},
        )
        db.add_all([album, remote_album])
        db.flush()
        db.add(
            Track(
                album_id=album.id,
                title="Track",
                path="Artist/Album/01.flac",
                confidence=1.0,
                extra={},
            )
        )
        db.commit()
        album_id = album.id
        remote_album_id = remote_album.id

    library_payload = client.get("/api/library").json()
    albums_by_id = {item["id"]: item for item in library_payload["albums"]}
    version = local_art_hash(local_art)
    cover_url = f"/api/library/albums/{album_id}/cover?v={version}"
    assert albums_by_id[album_id]["cover"] == cover_url
    assert albums_by_id[remote_album_id]["cover"] == remote_cover

    response = client.get(cover_url)
    assert response.status_code == 200, response.text
    assert response.content == cover_bytes
    assert response.headers["content-type"].startswith("image/jpeg")
    assert response.headers["cache-control"] == "private, max-age=86400"
    assert response.headers["x-content-type-options"] == "nosniff"
    etag = response.headers["etag"]
    assert etag == f'"{hashlib.sha1(cover_bytes).hexdigest()}"'

    not_modified = client.get(cover_url, headers={"If-None-Match": etag})
    assert not_modified.status_code == 304
    assert not_modified.content == b""
    assert not_modified.headers["x-content-type-options"] == "nosniff"

    no_local = client.get(f"/api/library/albums/{remote_album_id}/cover")
    assert no_local.status_code == 404
    unknown = client.get("/api/library/albums/999999/cover")
    assert unknown.status_code == 404

    (album_dir / "cover.jpg").unlink()
    missing = client.get(cover_url)
    assert missing.status_code == 404

def test_admin_mutations_persist_and_member_is_forbidden(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    csrf, admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    _install_tidal_artists(
        app,
        {
            "777001": "New Artist",
            "777004": "Member Artist",
        },
    )

    created = client.post(
        "/api/library/artists",
        json={"tidal_id": "777001", "name": "  New Artist  "},
        headers=headers,
    )
    assert created.status_code == 200, created.text
    artist_id = created.json()["id"]
    assert isinstance(artist_id, int)

    reused = client.post(
        "/api/library/artists",
        json={"tidal_id": "777001", "name": "Other Name"},
        headers=headers,
    )
    assert reused.status_code == 200
    assert reused.json()["id"] == artist_id

    with app.state.session_factory() as db:
        artists = db.scalars(select(Artist).where(Artist.tidal_id == "777001")).all()
        assert len(artists) == 1
        assert artists[0].name == "New Artist"
        assert artists[0].monitored is True
        assert artists[0].policy == "all"
        assert artists[0].owner_id == admin_id

    bad_tidal_id = client.post(
        "/api/library/artists",
        json={"tidal_id": "12ab", "name": "Bad"},
        headers=headers,
    )
    assert bad_tidal_id.status_code == 422
    blank_name = client.post(
        "/api/library/artists",
        json={"tidal_id": "777002", "name": "   "},
        headers=headers,
    )
    assert blank_name.status_code == 422

    import_missing_csrf = client.post("/api/library/import")
    assert import_missing_csrf.status_code == 403
    imported = client.post("/api/library/import", headers=headers)
    assert imported.status_code == 200, imported.text
    import_job_id = imported.json()["id"]
    with app.state.session_factory() as db:
        job = db.get(Job, import_job_id)
        assert job is not None
        assert job.kind == "import"
        assert job.user_id == admin_id
        assert job.payload == {}

    with app.state.session_factory() as db:
        artist = Artist(name="Review Artist", tidal_id="777003", extra={})
        db.add(artist)
        db.flush()
        album = Album(artist_id=artist.id, title="Review Album", tidal_id="888003", extra={})
        db.add(album)
        db.flush()
        track = Track(
            album_id=album.id,
            title="Review Track",
            path="/library/review/01.flac",
            confidence=0.25,
            extra={},
        )
        db.add(track)
        db.commit()
        track_id = track.id

    invalid_mbid = client.patch(
        f"/api/library/review/{track_id}",
        json={"mbid": "not-a-uuid"},
        headers=headers,
    )
    assert invalid_mbid.status_code == 422

    resolved = client.patch(
        f"/api/library/review/{track_id}",
        json={"mbid": ADMIN_MBID},
        headers=headers,
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json() == {"id": track_id}

    with app.state.session_factory() as db:
        updated = db.get(Track, track_id)
        assert updated is not None
        assert updated.mbid == ADMIN_MBID
        assert updated.confidence == 1.0

    library_after = client.get("/api/library").json()
    assert all(item["id"] != track_id for item in library_after["review"])

    missing_track = client.patch(
        "/api/library/review/999999",
        json={"mbid": ADMIN_MBID},
        headers=headers,
    )
    assert missing_track.status_code == 404

    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)

    assert member_client.get("/api/library").status_code == 200
    member_artist = member_client.post(
        "/api/library/artists",
        json={"tidal_id": "777004", "name": "Member Artist"},
        headers=member_headers,
    )
    assert member_artist.status_code == 200
    assert member_id > 0

    member_import = member_client.post("/api/library/import", headers=member_headers)
    assert member_import.status_code == 403
    member_review = member_client.patch(
        f"/api/library/review/{track_id}",
        json={"mbid": ADMIN_MBID},
        headers=member_headers,
    )
    assert member_review.status_code == 403


def test_downloads_enabled_jobs_title_from_cached_albums_and_visibility(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    csrf, admin_id = _admin_login(client)
    headers = mutation_headers(csrf)

    disabled = client.post(
        "/api/downloads",
        json={"tidal_id": "555001"},
        headers=headers,
    )
    assert disabled.status_code == 409
    assert client.get("/api/jobs").json()["downloads_enabled"] is False

    app.state.settings.downloads_enabled = True

    with app.state.session_factory() as db:
        artist = Artist(name="Cached Artist", tidal_id="555000", extra={})
        db.add(artist)
        db.flush()
        db.add(
            Album(
                artist_id=artist.id,
                title="Cached Album",
                tidal_id="555001",
                extra={},
            )
        )
        db.commit()

    bad_id = client.post(
        "/api/downloads",
        json={"tidal_id": "not-digits"},
        headers=headers,
    )
    assert bad_id.status_code == 422

    requested = client.post(
        "/api/downloads",
        json={"tidal_id": "555001", "title": "Evil Metadata"},
        headers=headers,
    )
    assert requested.status_code == 200, requested.text
    admin_job_id = requested.json()["id"]

    with app.state.session_factory() as db:
        job = db.get(Job, admin_job_id)
        assert job is not None
        assert job.kind == "download"
        assert job.user_id == admin_id
        assert job.payload == {"tidal_id": "555001"}

        db.add(
            Job(
                kind="download",
                user_id=admin_id,
                status="done",
                priority=0,
                payload={"tidal_id": "555001", "title": "Untrusted Title"},
                progress=100,
                error=None,
                attempts=1,
                finished_at=utcnow(),
            )
        )
        db.add(
            Job(
                kind="download",
                user_id=admin_id,
                status="done",
                priority=0,
                payload={"tidal_id": "666666", "title": "Another Untrusted Title"},
                progress=100,
                error=None,
                attempts=1,
                finished_at=utcnow(),
            )
        )
        db.commit()

    admin_jobs_payload = client.get("/api/jobs").json()
    assert admin_jobs_payload["downloads_enabled"] is True
    admin_jobs = admin_jobs_payload["jobs"]
    assert len(admin_jobs) == 3
    for item in admin_jobs:
        assert set(item) == {
            "id",
            "kind",
            "title",
            "status",
            "progress",
            "error",
            "created_at",
            "started_at",
            "finished_at",
            "attempts",
            "priority",
            "warnings",
        }
        assert item["warnings"] == []
        if item["status"] == "queued":
            assert item["attempts"] == 0
        assert "payload" not in item
        assert "path" not in item
        assert "token" not in item

    titles_by_tidal_id = [
        item["title"]
        for item in admin_jobs
        if item["title"] in {"Cached Album", "Download"}
    ]
    assert len(titles_by_tidal_id) == 3
    assert "Untrusted Title" not in {item["title"] for item in admin_jobs}
    assert "Evil Metadata" not in {item["title"] for item in admin_jobs}
    assert "Another Untrusted Title" not in {item["title"] for item in admin_jobs}
    assert sum(1 for item in admin_jobs if item["title"] == "Cached Album") == 2
    assert sum(1 for item in admin_jobs if item["title"] == "Download") == 1

    member_client, member_csrf, _member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)
    assert member_client.get("/api/jobs").json()["jobs"] == []
    assert member_client.get("/api/jobs").json()["downloads_enabled"] is True

    member_download = member_client.post(
        "/api/downloads",
        json={"tidal_id": "777777"},
        headers=member_headers,
    )
    assert member_download.status_code == 200, member_download.text
    member_job_id = member_download.json()["id"]

    member_jobs = member_client.get("/api/jobs").json()["jobs"]
    assert [item["id"] for item in member_jobs] == [member_job_id]
    assert member_jobs[0]["title"] == "Download"
    assert member_jobs[0]["kind"] == "download"

    admin_job_ids = {item["id"] for item in client.get("/api/jobs").json()["jobs"]}
    assert {admin_job_id, member_job_id}.issubset(admin_job_ids)


def test_job_actions_validate_state_ownership_and_never_interrupt_running(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    csrf, admin_id = _admin_login(client)
    headers = mutation_headers(csrf)

    with app.state.session_factory() as db:
        queued = Job(
            kind="import",
            user_id=admin_id,
            status="queued",
            priority=0,
            payload={},
            progress=0,
            attempts=0,
        )
        db.add(queued)
        db.flush()
        queue_id = queued.id
        db.commit()

    assert queue_id is not None

    paused = client.post(f"/api/jobs/{queue_id}/pause", headers=headers)
    assert paused.status_code == 200
    assert paused.json() == {"id": queue_id}
    with app.state.session_factory() as db:
        row = db.get(Job, queue_id)
        assert row is not None and row.status == "paused"

    assert client.post(f"/api/jobs/{queue_id}/pause", headers=headers).status_code == 409

    resumed = client.post(f"/api/jobs/{queue_id}/resume", headers=headers)
    assert resumed.status_code == 200
    with app.state.session_factory() as db:
        row = db.get(Job, queue_id)
        assert row is not None and row.status == "queued"
    assert client.post(f"/api/jobs/{queue_id}/resume", headers=headers).status_code == 409

    assert client.post(f"/api/jobs/{queue_id}/pause", headers=headers).status_code == 200
    cancelled = client.post(f"/api/jobs/{queue_id}/cancel", headers=headers)
    assert cancelled.status_code == 200
    with app.state.session_factory() as db:
        row = db.get(Job, queue_id)
        assert row is not None
        assert row.status == "cancelled"
        assert row.finished_at is not None
    assert client.post(f"/api/jobs/{queue_id}/cancel", headers=headers).status_code == 409

    retried_cancelled = client.post(f"/api/jobs/{queue_id}/retry", headers=headers)
    assert retried_cancelled.status_code == 200
    with app.state.session_factory() as db:
        row = db.get(Job, queue_id)
        assert row is not None
        assert row.status == "queued"
        assert row.progress == 0
        assert row.error is None
    assert client.post(f"/api/jobs/{queue_id}/retry", headers=headers).status_code == 409

    started_at = datetime.now(UTC)
    with app.state.session_factory() as db:
        failed = Job(
            kind="import",
            user_id=admin_id,
            status="failed",
            priority=0,
            payload={},
            progress=42,
            error="boom",
            attempts=2,
            started_at=started_at,
            finished_at=datetime.now(UTC),
        )
        failed_download = Job(
            kind="download",
            user_id=admin_id,
            status="failed",
            priority=0,
            payload={"tidal_id": "444440"},
            progress=10,
            error="boom",
            attempts=2,
            started_at=started_at,
            finished_at=datetime.now(UTC),
        )
        running = Job(
            kind="download",
            user_id=admin_id,
            status="running",
            priority=0,
            payload={"tidal_id": "444441", "title": "Do not trust"},
            progress=30,
            attempts=1,
            started_at=started_at,
            next_run=utcnow(),
        )
        db.add_all([failed, failed_download, running])
        db.commit()
        failed_id = failed.id
        failed_download_id = failed_download.id
        running_id = running.id

    retried_failed = client.post(f"/api/jobs/{failed_id}/retry", headers=headers)
    assert retried_failed.status_code == 200
    with app.state.session_factory() as db:
        row = db.get(Job, failed_id)
        assert row is not None
        assert row.status == "queued"
        assert row.error is None
        assert row.progress == 0
        assert row.started_at is None
        assert row.finished_at is None

    retry_download_disabled = client.post(
        f"/api/jobs/{failed_download_id}/retry", headers=headers
    )
    assert retry_download_disabled.status_code == 409
    app.state.settings.downloads_enabled = True
    retry_download_enabled = client.post(
        f"/api/jobs/{failed_download_id}/retry", headers=headers
    )
    assert retry_download_enabled.status_code == 200

    # Pausing or cancelling a running download changes state without clearing its
    # progress, payload or start time, so an in-flight write is not interrupted.
    running_paused = client.post(f"/api/jobs/{running_id}/pause", headers=headers)
    assert running_paused.status_code == 200
    with app.state.session_factory() as db:
        row = db.get(Job, running_id)
        assert row is not None
        assert row.status == "paused"
        assert row.progress == 30
        assert row.payload == {"tidal_id": "444441", "title": "Do not trust"}
        assert row.started_at == started_at

    assert client.post(f"/api/jobs/{running_id}/pause", headers=headers).status_code == 409
    assert client.post(f"/api/jobs/{running_id}/cancel", headers=headers).status_code == 200
    with app.state.session_factory() as db:
        row = db.get(Job, running_id)
        assert row is not None
        assert row.status == "cancelled"
        assert row.progress == 30
        assert row.started_at == started_at
        row.status = "running"
        db.commit()

    for action in ("resume", "retry"):
        conflict = client.post(f"/api/jobs/{running_id}/{action}", headers=headers)
        assert conflict.status_code == 409
    assert client.post(f"/api/jobs/{running_id}/cancel", headers=headers).status_code == 200
    with app.state.session_factory() as db:
        row = db.get(Job, running_id)
        assert row is not None
        assert row.status == "cancelled"
        assert row.progress == 30
        assert row.started_at == started_at

    assert client.post(f"/api/jobs/{queue_id}/bogus", headers=headers).status_code == 422
    assert client.post("/api/jobs/999999/pause", headers=headers).status_code == 404

    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)
    with app.state.session_factory() as db:
        admin_queued = Job(
            kind="import",
            user_id=admin_id,
            status="queued",
            priority=0,
            payload={"owner": "admin"},
            progress=0,
            attempts=0,
        )
        member_queued = Job(
            kind="import",
            user_id=member_id,
            status="queued",
            priority=0,
            payload={"owner": "member"},
            progress=0,
            attempts=0,
        )
        db.add_all([admin_queued, member_queued])
        db.commit()
        admin_queued_id = admin_queued.id
        member_queued_id = member_queued.id

    forbidden = member_client.post(f"/api/jobs/{admin_queued_id}/pause", headers=member_headers)
    assert forbidden.status_code == 403
    own_pause = member_client.post(f"/api/jobs/{member_queued_id}/pause", headers=member_headers)
    assert own_pause.status_code == 200
    admin_cancels_member = client.post(
        f"/api/jobs/{member_queued_id}/cancel",
        headers=headers,
    )
    assert admin_cancels_member.status_code == 200
    with app.state.session_factory() as db:
        row = db.get(Job, member_queued_id)
        assert row is not None and row.status == "cancelled"


def test_library_review_total_and_threshold(client: TestClient, app: Any) -> None:
    _admin_login(client)
    with app.state.session_factory() as db:
        artist = Artist(name="Threshold Artist", tidal_id="30301", extra={})
        db.add(artist)
        db.flush()
        album = Album(artist_id=artist.id, title="Threshold Album", tidal_id="30302", extra={})
        db.add(album)
        db.flush()
        tracks = [
            Track(
                album_id=album.id,
                title="Below",
                path="/library/threshold/01.flac",
                confidence=0.89,
                extra={},
            ),
            Track(
                album_id=album.id,
                title="At",
                path="/library/threshold/02.flac",
                confidence=0.9,
                extra={},
            ),
            Track(
                album_id=album.id,
                title="Above",
                path="/library/threshold/03.flac",
                confidence=0.95,
                extra={},
            ),
        ]
        db.add_all(tracks)
        db.commit()
        below_id = tracks[0].id

    response = client.get("/api/library")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["review_total"] == 1
    assert [item["id"] for item in payload["review"]] == [below_id]

    paged = client.get("/api/library", params={"limit": 1, "offset": 5}).json()
    assert paged["review"] == []
    assert paged["review_total"] == 1

    filtered = client.get("/api/library", params={"q": "threshold"}).json()
    assert filtered["review_total"] == 1
    assert filtered["review"] and filtered["review"][0]["id"] == below_id

    empty = client.get("/api/library", params={"q": "no-such-term"}).json()
    assert empty["review_total"] == 0
    assert empty["review"] == []

    filtered_out = client.get("/api/library", params={"q": "Above"}).json()
    assert filtered_out["review_total"] == 0
    assert filtered_out["review"] == []


def test_job_transitions_reset_attempts_and_claim_token(
    client: TestClient, app: Any
) -> None:
    csrf, admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    with app.state.session_factory() as db:
        running = Job(
            kind="import",
            user_id=admin_id,
            status="running",
            attempts=2,
            progress=40,
            claim_token="a" * 32,
            started_at=utcnow(),
            next_run=utcnow(),
        )
        failed = Job(
            kind="import",
            user_id=admin_id,
            status="failed",
            attempts=3,
            progress=10,
            error="boom",
            claim_token="b" * 32,
            started_at=utcnow(),
            finished_at=utcnow(),
            next_run=utcnow(),
        )
        db.add_all([running, failed])
        db.commit()
        running_id, failed_id = running.id, failed.id

    paused = client.post(f"/api/jobs/{running_id}/pause", headers=headers)
    assert paused.status_code == 200
    with app.state.session_factory() as db:
        row = db.get(Job, running_id)
        assert row is not None and row.status == "paused"

    resumed = client.post(f"/api/jobs/{running_id}/resume", headers=headers)
    assert resumed.status_code == 200
    with app.state.session_factory() as db:
        row = db.get(Job, running_id)
        assert row is not None
        assert row.status == "queued"
        assert row.claim_token is None
        assert row.next_run <= utcnow()

    cancelled = client.post(f"/api/jobs/{running_id}/cancel", headers=headers)
    assert cancelled.status_code == 200
    with app.state.session_factory() as db:
        row = db.get(Job, running_id)
        assert row is not None
        assert row.status == "cancelled"
        assert row.finished_at is not None

    retried = client.post(f"/api/jobs/{failed_id}/retry", headers=headers)
    assert retried.status_code == 200
    with app.state.session_factory() as db:
        row = db.get(Job, failed_id)
        assert row is not None
        assert row.status == "queued"
        assert row.attempts == 0
        assert row.claim_token is None
        assert row.error is None
        assert row.progress == 0

    running_again = Job(
        kind="import",
        user_id=admin_id,
        status="running",
        attempts=1,
        progress=50,
        claim_token="c" * 32,
        started_at=utcnow(),
        next_run=utcnow(),
    )
    with app.state.session_factory() as db:
        db.add(running_again)
        db.commit()
        running_again_id = running_again.id
    running_cancel = client.post(f"/api/jobs/{running_again_id}/cancel", headers=headers)
    assert running_cancel.status_code == 200
    with app.state.session_factory() as db:
        row = db.get(Job, running_again_id)
        assert row is not None
        assert row.status == "cancelled"
        assert row.progress == 50
        assert row.finished_at is not None


def _share_discovery_catalog(monkeypatch: Any, album_tidal_id: str) -> None:
    catalog = FakeCatalog(
        albums={
            "t-shared": [
                {
                    "tidal_id": album_tidal_id,
                    "title": "Shared Album",
                    "popularity": 50,
                }
            ]
        }
    )
    providers = DiscoveryProviders(catalog=catalog)
    monkeypatch.setattr(
        "musicbuddy.api.discover.providers_for",
        lambda db, settings: providers,
    )


def _insert_shared_download_rec(app: Any, user_id: int) -> int:
    with app.state.session_factory() as db:
        rec = Recommendation(
            user_id=user_id,
            artist_key="tidal:t-shared",
            name="Shared Artist",
            tidal_id="t-shared",
            score=80,
            raw_score=80.0,
        )
        db.add(rec)
        db.commit()
        return int(rec.id)


def test_discovery_grab_then_library_request_share_pending_job(
    client: TestClient,
    app: Any,
    fake_provider: Any,
    monkeypatch: Any,
) -> None:
    _admin_login(client)
    app.state.settings.downloads_enabled = True
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.needs_approval = True
        db.commit()
    _share_discovery_catalog(monkeypatch, "980001")
    rec_id = _insert_shared_download_rec(app, member_id)

    grabbed = member_client.post(
        f"/api/discover/{rec_id}/grab", headers=member_headers
    )
    assert grabbed.status_code == 200, grabbed.text
    grab_body = grabbed.json()
    assert grab_body["status"] == "pending_approval"
    job_id = int(grab_body["job_id"])

    requested = member_client.post(
        "/api/downloads", json={"tidal_id": "980001"}, headers=member_headers
    )
    assert requested.status_code == 202, requested.text
    assert requested.json() == {"id": job_id, "status": "pending_approval"}

    with app.state.session_factory() as db:
        jobs = db.scalars(
            select(Job).where(Job.kind == "download", Job.user_id == member_id)
        ).all()
        assert len(jobs) == 1
        assert int(jobs[0].id) == job_id
        assert jobs[0].status == "pending_approval"
        notes = db.scalars(
            select(Notification).where(Notification.kind == "approval")
        ).all()
        assert len(notes) <= 1
        if notes:
            assert notes[0].dedupe_key == f"job:{job_id}:approval"


def test_library_request_then_discovery_grab_share_pending_job(
    client: TestClient,
    app: Any,
    fake_provider: Any,
    monkeypatch: Any,
) -> None:
    _admin_login(client)
    app.state.settings.downloads_enabled = True
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.needs_approval = True
        db.commit()
    _share_discovery_catalog(monkeypatch, "980002")
    rec_id = _insert_shared_download_rec(app, member_id)

    requested = member_client.post(
        "/api/downloads", json={"tidal_id": "980002"}, headers=member_headers
    )
    assert requested.status_code == 202, requested.text
    request_body = requested.json()
    assert request_body["status"] == "pending_approval"
    job_id = int(request_body["id"])

    grabbed = member_client.post(
        f"/api/discover/{rec_id}/grab", headers=member_headers
    )
    assert grabbed.status_code == 200, grabbed.text
    grab_body = grabbed.json()
    assert grab_body["status"] == "pending_approval"
    assert int(grab_body["job_id"]) == job_id

    with app.state.session_factory() as db:
        jobs = db.scalars(
            select(Job).where(Job.kind == "download", Job.user_id == member_id)
        ).all()
        assert len(jobs) == 1
        assert int(jobs[0].id) == job_id
        assert jobs[0].status == "pending_approval"
        notes = db.scalars(
            select(Notification).where(Notification.kind == "approval")
        ).all()
        assert len(notes) <= 1
        if notes:
            assert notes[0].dedupe_key == f"job:{job_id}:approval"


def test_library_download_reuses_existing_queued_job_without_approval(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    _admin_login(client)
    app.state.settings.downloads_enabled = True
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.needs_approval = True
        existing = Job(
            kind="download",
            user_id=member_id,
            status="queued",
            priority=0,
            payload={"tidal_id": "980003"},
            progress=0,
            attempts=0,
            next_run=utcnow(),
        )
        db.add(existing)
        db.commit()
        existing_id = int(existing.id)

    response = member_client.post(
        "/api/downloads", json={"tidal_id": "980003"}, headers=member_headers
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"id": existing_id, "status": "queued"}
    with app.state.session_factory() as db:
        stored = db.get(Job, existing_id)
        assert stored is not None
        assert stored.status == "queued"
        assert stored.priority == 0
        assert (
            len(
                db.scalars(
                    select(Job).where(
                        Job.kind == "download",
                        Job.user_id == member_id,
                        Job.payload == {"tidal_id": "980003"},
                    )
                ).all()
            )
            == 1
        )


def test_downloads_return_status_and_queue_member_approval(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    from musicbuddy.jobs.registry import PRIORITY

    csrf, _ = _admin_login(client)
    app.state.settings.downloads_enabled = True

    admin_headers = mutation_headers(csrf)
    admin_response = client.post(
        "/api/downloads", json={"tidal_id": "900001"}, headers=admin_headers
    )
    assert admin_response.status_code == 200, admin_response.text
    assert admin_response.json()["status"] == "queued"
    with app.state.session_factory() as db:
        admin_job = db.get(Job, admin_response.json()["id"])
        assert admin_job is not None
        assert admin_job.status == "queued"
        assert admin_job.priority == PRIORITY["manual"]

    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.needs_approval = True
        db.commit()

    pending = member_client.post(
        "/api/downloads", json={"tidal_id": "900002"}, headers=member_headers
    )
    assert pending.status_code == 202, pending.text
    payload = pending.json()
    assert payload["status"] == "pending_approval"
    with app.state.session_factory() as db:
        job = db.get(Job, payload["id"])
        assert job is not None
        assert job.kind == "download"
        assert job.status == "pending_approval"
        assert job.user_id == member_id
        assert job.payload == {"tidal_id": "900002"}
    assert member_client.get("/api/jobs").json()["jobs"][0]["status"] == "pending_approval"

    # Admins are exempt from approval even if the flag is set.
    with app.state.session_factory() as db:
        admin = db.get(User, 1)
        assert admin is not None
        admin.needs_approval = True
        db.commit()
    admin_again = client.post(
        "/api/downloads", json={"tidal_id": "900003"}, headers=admin_headers
    )
    assert admin_again.status_code == 200
    assert admin_again.json()["status"] == "queued"


def test_member_download_quota_is_enforced_and_admins_are_exempt(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    csrf, _ = _admin_login(client)
    app.state.settings.downloads_enabled = True
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)

    gib = 1024**3
    now = utcnow()
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.quota_gb_week = 2
        db.add_all(
            [
                UsageLedger(
                    user_id=member_id,
                    kind="download_bytes",
                    amount=2 * gib,
                    created_at=now - timedelta(days=1),
                ),
                UsageLedger(
                    user_id=member_id,
                    kind="download_bytes",
                    amount=10 * gib,
                    created_at=now - timedelta(days=8),
                ),
            ]
        )
        db.commit()

    blocked = member_client.post(
        "/api/downloads", json={"tidal_id": "910004"}, headers=member_headers
    )
    assert blocked.status_code == 429
    assert blocked.json() == {"detail": "Weekly download quota reached"}

    admin_headers = mutation_headers(csrf)
    admin_response = client.post(
        "/api/downloads", json={"tidal_id": "910005"}, headers=admin_headers
    )
    assert admin_response.status_code == 200


def test_member_artist_quota_is_enforced_and_admins_are_exempt(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    csrf, _ = _admin_login(client)
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)
    _install_tidal_artists(
        app,
        {
            "920003": "Blocked Artist",
            "920004": "Admin Artist",
        },
    )

    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.quota_artists_week = 1
        db.add_all(
            [
                UsageLedger(
                    user_id=member_id,
                    kind="artist_activation",
                    amount=1,
                    artist_id=1,
                    created_at=utcnow() - timedelta(days=1),
                ),
                # Older activations do not count toward the weekly quota.
                UsageLedger(
                    user_id=member_id,
                    kind="artist_activation",
                    amount=1,
                    artist_id=2,
                    created_at=utcnow() - timedelta(days=8),
                ),
            ]
        )
        db.commit()

    blocked = member_client.post(
        "/api/library/artists",
        json={"tidal_id": "920003", "name": "Blocked Artist"},
        headers=member_headers,
    )
    assert blocked.status_code == 429
    assert blocked.json() == {"detail": "Weekly artist quota reached"}

    admin_headers = mutation_headers(csrf)
    allowed = client.post(
        "/api/library/artists",
        json={"tidal_id": "920004", "name": "Admin Artist"},
        headers=admin_headers,
    )
    assert allowed.status_code == 200
    assert allowed.json()["status"] == "monitored"


def test_add_artist_status_approval_and_discography_sync(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    from musicbuddy.jobs.registry import PRIORITY

    csrf, admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    _install_tidal_artists(
        app,
        {
            "930001": "Queued Artist",
            "930002": "Existing Unmonitored",
            "930003": "Direct Member Artist",
        },
    )

    first = client.post(
        "/api/library/artists",
        json={"tidal_id": "930001", "name": "Queued Artist"},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "monitored"
    artist_id = first.json()["id"]
    with app.state.session_factory() as db:
        artist = db.get(Artist, artist_id)
        assert artist is not None
        assert artist.monitored is True
        assert isinstance(artist.extra, dict)
        assert "monitored_at" in artist.extra
        job = db.scalar(
            select(Job).where(
                Job.kind == "discography_sync",
                Job.payload == {"artist_id": artist_id},
            )
        )
        assert job is not None
        assert job.status == "queued"
        assert job.priority == PRIORITY["backfill"]
        assert job.user_id == admin_id

    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.needs_approval = True
        db.add(
            Artist(
                name="Existing Unmonitored",
                tidal_id="930002",
                monitored=False,
                owner_id=None,
                extra={},
            )
        )
        db.commit()

    pending = member_client.post(
        "/api/library/artists",
        json={"tidal_id": "930002", "name": "Existing Unmonitored"},
        headers=member_headers,
    )
    assert pending.status_code == 202, pending.text
    pending_body = pending.json()
    assert pending_body["status"] == "pending_approval"

    with app.state.session_factory() as db:
        artist = db.scalar(select(Artist).where(Artist.tidal_id == "930002"))
        assert artist is not None
        assert artist.monitored is False
        job = db.get(Job, pending_body["id"])
        assert job is not None
        assert job.kind == "monitor_artist"
        assert job.status == "pending_approval"
        assert job.user_id == member_id
        assert job.payload == {"artist_id": artist.id}
        assert (
            db.scalar(
                select(Job).where(
                    Job.kind == "discography_sync",
                    Job.payload == {"artist_id": artist.id},
                )
            )
            is None
        )

    # A member without the approval flag monitors directly and queues a sync.
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.needs_approval = False
        db.commit()
    direct = member_client.post(
        "/api/library/artists",
        json={"tidal_id": "930003", "name": "Direct Member Artist"},
        headers=member_headers,
    )
    assert direct.status_code == 200, direct.text
    assert direct.json()["status"] == "monitored"
    with app.state.session_factory() as db:
        direct_id = direct.json()["id"]
        artist = db.get(Artist, direct_id)
        assert artist is not None
        assert artist.monitored is True
        job = db.scalar(
            select(Job).where(
                Job.kind == "discography_sync",
                Job.payload == {"artist_id": direct_id},
            )
        )
        assert job is not None
        assert job.status == "queued"
        assert job.priority == PRIORITY["backfill"]


def test_rejected_and_pending_jobs_are_terminal_and_retry_checks_quota(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    _admin_login(client)
    app.state.settings.downloads_enabled = True
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)

    now = utcnow()
    gib = 1024**3
    with app.state.session_factory() as db:
        rejected = Job(
            kind="import",
            user_id=member_id,
            status="rejected",
            priority=0,
            payload={},
            progress=0,
            finished_at=now,
        )
        pending = Job(
            kind="download",
            user_id=member_id,
            status="pending_approval",
            priority=0,
            payload={"tidal_id": "960001"},
            progress=0,
        )
        failed_download = Job(
            kind="download",
            user_id=member_id,
            status="failed",
            priority=0,
            payload={"tidal_id": "960002"},
            progress=10,
            error="boom",
            attempts=1,
            finished_at=now,
        )
        user = db.get(User, member_id)
        assert user is not None
        user.quota_gb_week = 1
        db.add_all([rejected, pending, failed_download])
        db.flush()
        db.add(
            UsageLedger(
                user_id=member_id,
                kind="download_bytes",
                amount=gib,
                created_at=now - timedelta(days=1),
            )
        )
        db.commit()
        rejected_id = rejected.id
        pending_id = pending.id
        failed_download_id = failed_download.id

    for action in ("retry", "resume", "cancel"):
        rejected_action = member_client.post(
            f"/api/jobs/{rejected_id}/{action}", headers=member_headers
        )
        assert rejected_action.status_code == 409, (action, rejected_action.text)
        assert rejected_action.json() == {
            "detail": "An admin rejected this request."
        }
        pending_action = member_client.post(
            f"/api/jobs/{pending_id}/{action}", headers=member_headers
        )
        assert pending_action.status_code == 409, (action, pending_action.text)
        assert pending_action.json() == {
            "detail": "This request is waiting for admin approval."
        }

    other_invalid = member_client.post(
        f"/api/jobs/{failed_download_id}/pause", headers=member_headers
    )
    assert other_invalid.status_code == 409, other_invalid.text
    assert other_invalid.json() == {"detail": "Invalid job state"}

    with app.state.session_factory() as db:
        rejected_row = db.get(Job, rejected_id)
        assert rejected_row is not None
        assert rejected_row.status == "rejected"
        pending_row = db.get(Job, pending_id)
        assert pending_row is not None
        assert pending_row.status == "pending_approval"

    blocked_retry = member_client.post(
        f"/api/jobs/{failed_download_id}/retry", headers=member_headers
    )
    assert blocked_retry.status_code == 429, blocked_retry.text
    assert blocked_retry.json() == {"detail": "Weekly download quota reached"}
    with app.state.session_factory() as db:
        row = db.get(Job, failed_download_id)
        assert row is not None
        assert row.status == "failed"

    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.quota_gb_week = None
        db.commit()
    retried = member_client.post(
        f"/api/jobs/{failed_download_id}/retry", headers=member_headers
    )
    assert retried.status_code == 200, retried.text
    with app.state.session_factory() as db:
        row = db.get(Job, failed_download_id)
        assert row is not None
        assert row.status == "queued"


def test_job_runs_endpoint_returns_history_and_enforces_auth(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    _admin_login(client)
    member_client, _member_csrf, member_id = _member_login(app, fake_provider)
    admin_id = 1

    now = utcnow()
    with app.state.session_factory() as db:
        member_job = Job(
            kind="download",
            user_id=member_id,
            status="done",
            priority=0,
            payload={"tidal_id": "970001"},
            progress=100,
        )
        admin_job = Job(
            kind="import",
            user_id=admin_id,
            status="done",
            priority=0,
            payload={},
            progress=100,
        )
        db.add_all([member_job, admin_job])
        db.flush()
        db.add_all(
            [
                JobRun(
                    job_id=member_job.id,
                    attempt=1,
                    claim_token="tok-one",
                    status="failed",
                    error="first boom",
                    started_at=now - timedelta(minutes=5),
                    finished_at=now - timedelta(minutes=4),
                ),
                JobRun(
                    job_id=member_job.id,
                    attempt=2,
                    claim_token="tok-two",
                    status="done",
                    error=None,
                    started_at=now - timedelta(minutes=3),
                    finished_at=now - timedelta(minutes=2),
                ),
            ]
        )
        db.commit()
        member_job_id = member_job.id
        admin_job_id = admin_job.id

    anonymous = TestClient(app)
    assert anonymous.get(f"/api/jobs/{member_job_id}/runs").status_code == 401

    own = member_client.get(f"/api/jobs/{member_job_id}/runs")
    assert own.status_code == 200, own.text
    items = own.json()["items"]
    assert [item["attempt"] for item in items] == [1, 2]
    assert set(items[0]) == {
        "attempt",
        "status",
        "error",
        "started_at",
        "finished_at",
    }
    assert items[0]["status"] == "failed"
    assert items[0]["error"] == "first boom"
    assert items[0]["started_at"] is not None
    assert items[0]["finished_at"] is not None
    assert items[1]["status"] == "done"
    assert items[1]["error"] is None

    admin_read = client.get(f"/api/jobs/{member_job_id}/runs")
    assert admin_read.status_code == 200, admin_read.text
    assert len(admin_read.json()["items"]) == 2

    assert member_client.get(f"/api/jobs/{admin_job_id}/runs").status_code == 403
    admin_own = client.get(f"/api/jobs/{admin_job_id}/runs")
    assert admin_own.status_code == 200
    assert admin_own.json() == {"items": []}
    assert member_client.get("/api/jobs/999999/runs").status_code == 404


def test_list_jobs_paginates_filters_reports_kinds_and_hides_other_users(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    _, admin_id = _admin_login(client)
    member_client, _member_csrf, member_id = _member_login(app, fake_provider)
    app.state.settings.downloads_enabled = True

    base = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    with app.state.session_factory() as db:
        jobs = {
            "a1": Job(
                kind="download",
                user_id=admin_id,
                status="queued",
                priority=0,
                payload={"tidal_id": "110001"},
                created_at=base,
            ),
            "m1": Job(
                kind="download",
                user_id=member_id,
                status="queued",
                priority=0,
                payload={"tidal_id": "110002"},
                created_at=base,
            ),
            "a2": Job(
                kind="import",
                user_id=admin_id,
                status="queued",
                priority=0,
                payload={},
                created_at=base,
            ),
            "a3": Job(
                kind="monitor_artist",
                user_id=admin_id,
                status="queued",
                priority=0,
                payload={},
                created_at=base,
            ),
            "m2": Job(
                kind="listen_import",
                user_id=member_id,
                status="queued",
                priority=0,
                payload={},
                created_at=base,
            ),
            "a4": Job(
                kind="download",
                user_id=admin_id,
                status="queued",
                priority=0,
                payload={"tidal_id": "110003"},
                created_at=base - timedelta(minutes=1),
            ),
            "a5": Job(
                kind="import",
                user_id=admin_id,
                status="queued",
                priority=0,
                payload={},
                created_at=base - timedelta(minutes=2),
            ),
            "m3": Job(
                kind="download",
                user_id=member_id,
                status="queued",
                priority=0,
                payload={"tidal_id": "110004"},
                created_at=base - timedelta(minutes=2),
            ),
        }
        db.add_all(jobs.values())
        db.flush()
        ids = {label: int(job.id) for label, job in jobs.items()}
        times = {label: job.created_at for label, job in jobs.items()}
        db.commit()

    admin_labels = ["a1", "m1", "a2", "a3", "m2", "a4", "a5", "m3"]
    all_kinds = ["download", "import", "listen_import", "monitor_artist"]
    expected_admin_ids = [
        ids[label]
        for label in sorted(
            admin_labels,
            key=lambda label: (times[label], ids[label]),
            reverse=True,
        )
    ]

    full = client.get("/api/jobs")
    assert full.status_code == 200, full.text
    full_payload = full.json()
    assert full_payload["downloads_enabled"] is True
    assert full_payload["total"] == len(admin_labels)
    assert full_payload["kinds"] == all_kinds
    assert [item["id"] for item in full_payload["jobs"]] == expected_admin_ids

    # Pages split the same-created_at group at every boundary without overlap or gaps.
    offsets = (0, 2, 4, 6)
    pages = [
        client.get("/api/jobs", params={"limit": 2, "offset": offset}) for offset in offsets
    ]
    page_ids = [[item["id"] for item in page.json()["jobs"]] for page in pages]
    for page in pages:
        assert page.status_code == 200, page.text
        payload = page.json()
        assert payload["total"] == len(admin_labels)
        assert payload["kinds"] == all_kinds
    assert all(len(page_ids[index]) == 2 for index in range(4))
    flattened = [job_id for page in page_ids for job_id in page]
    assert len(flattened) == len(set(flattened))
    assert flattened == expected_admin_ids
    assert times["m2"] == times["a3"] and times["a3"] == times["a2"]
    assert page_ids[0][1] == ids["a3"] and page_ids[1][0] == ids["a2"]
    beyond = client.get("/api/jobs", params={"limit": 2, "offset": 99}).json()
    assert beyond["jobs"] == []
    assert beyond["total"] == len(admin_labels)
    assert beyond["kinds"] == all_kinds

    admin_downloads = client.get("/api/jobs", params={"kind": "download"}).json()
    admin_download_ids = {ids[label] for label in ("a1", "m1", "a4", "m3")}
    assert admin_downloads["total"] == 4
    assert admin_downloads["kinds"] == all_kinds
    assert {item["id"] for item in admin_downloads["jobs"]} == admin_download_ids
    assert all(item["kind"] == "download" for item in admin_downloads["jobs"])

    admin_no_match = client.get("/api/jobs", params={"kind": "does_not_exist"})
    assert admin_no_match.status_code == 200
    assert admin_no_match.json()["jobs"] == []
    assert admin_no_match.json()["total"] == 0
    assert admin_no_match.json()["kinds"] == all_kinds

    # A member sees only their own jobs, counts and kinds across every page.
    member_labels = ["m1", "m2", "m3"]
    expected_member_ids = [
        ids[label]
        for label in sorted(
            member_labels,
            key=lambda label: (times[label], ids[label]),
            reverse=True,
        )
    ]
    member_kinds = ["download", "listen_import"]
    member_full = member_client.get("/api/jobs")
    assert member_full.status_code == 200, member_full.text
    member_full_payload = member_full.json()
    assert member_full_payload["total"] == 3
    assert member_full_payload["kinds"] == member_kinds
    assert [item["id"] for item in member_full_payload["jobs"]] == expected_member_ids
    assert set(expected_member_ids) == {ids["m1"], ids["m2"], ids["m3"]}
    assert not (
        {ids[label] for label in admin_labels if label.startswith("a")}
        & set(expected_member_ids)
    )

    member_pages = [
        member_client.get("/api/jobs", params={"limit": 1, "offset": offset})
        for offset in (0, 1, 2)
    ]
    member_page_ids: list[list[int]] = []
    for page in member_pages:
        assert page.status_code == 200, page.text
        payload = page.json()
        assert payload["total"] == 3
        assert payload["kinds"] == member_kinds
        member_page_ids.append([item["id"] for item in payload["jobs"]])
    flattened_member = [job_id for page in member_page_ids for job_id in page]
    assert len(flattened_member) == len(set(flattened_member))
    assert flattened_member == expected_member_ids

    member_downloads = member_client.get("/api/jobs", params={"kind": "download"}).json()
    assert member_downloads["total"] == 2
    assert member_downloads["kinds"] == member_kinds
    assert {item["id"] for item in member_downloads["jobs"]} == {ids["m1"], ids["m3"]}

    member_admin_kind = member_client.get("/api/jobs", params={"kind": "import"}).json()
    assert member_admin_kind["jobs"] == []
    assert member_admin_kind["total"] == 0
    assert member_admin_kind["kinds"] == member_kinds

    member_no_match = member_client.get(
        "/api/jobs", params={"kind": "does_not_exist"}
    ).json()
    assert member_no_match["jobs"] == []
    assert member_no_match["total"] == 0
    assert member_no_match["kinds"] == member_kinds

    for params in (
        {"kind": ""},
        {"kind": "   "},
        {"kind": "x" * 65},
        {"limit": 0},
        {"limit": 101},
        {"offset": -1},
    ):
        invalid = client.get("/api/jobs", params=params)
        assert invalid.status_code == 422, (params, invalid.text)


def test_job_runs_ordered_chronologically_across_manual_retry(
    client: TestClient, app: Any
) -> None:
    csrf, admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    app.state.settings.downloads_enabled = True

    base = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    with app.state.session_factory() as db:
        job = Job(
            kind="download",
            user_id=admin_id,
            status="failed",
            priority=0,
            payload={"tidal_id": "970002"},
            progress=10,
            error="third boom",
            attempts=3,
            started_at=base + timedelta(minutes=2),
            finished_at=base + timedelta(minutes=3),
        )
        db.add(job)
        db.flush()
        job_id = int(job.id)
        db.add_all(
            [
                JobRun(
                    job_id=job_id,
                    attempt=1,
                    claim_token="cycle-one-1",
                    status="failed",
                    error="first boom",
                    started_at=base,
                    finished_at=base + timedelta(minutes=1),
                ),
                JobRun(
                    job_id=job_id,
                    attempt=2,
                    claim_token="cycle-one-2",
                    status="failed",
                    error="second boom",
                    started_at=base + timedelta(minutes=1),
                    finished_at=base + timedelta(minutes=2),
                ),
                JobRun(
                    job_id=job_id,
                    attempt=3,
                    claim_token="cycle-one-3",
                    status="failed",
                    error="third boom",
                    started_at=base + timedelta(minutes=2),
                    finished_at=base + timedelta(minutes=3),
                ),
            ]
        )
        db.commit()

    first = client.get(f"/api/jobs/{job_id}/runs")
    assert first.status_code == 200, first.text
    first_items = first.json()["items"]
    assert [item["attempt"] for item in first_items] == [1, 2, 3]
    assert [item["error"] for item in first_items] == [
        "first boom",
        "second boom",
        "third boom",
    ]

    retried = client.post(f"/api/jobs/{job_id}/retry", headers=headers)
    assert retried.status_code == 200, retried.text
    with app.state.session_factory() as db:
        row = db.get(Job, job_id)
        assert row is not None
        assert row.status == "queued"
        assert row.attempts == 0

    with app.state.session_factory() as db:
        db.add_all(
            [
                JobRun(
                    job_id=job_id,
                    attempt=1,
                    claim_token="cycle-two-1",
                    status="failed",
                    error="retry first boom",
                    started_at=base + timedelta(minutes=10),
                    finished_at=base + timedelta(minutes=11),
                ),
                JobRun(
                    job_id=job_id,
                    attempt=2,
                    claim_token="cycle-two-2",
                    status="done",
                    error=None,
                    started_at=base + timedelta(minutes=11),
                    finished_at=base + timedelta(minutes=12),
                ),
            ]
        )
        db.commit()

    after_retry = client.get(f"/api/jobs/{job_id}/runs")
    assert after_retry.status_code == 200, after_retry.text
    items = after_retry.json()["items"]
    assert [item["attempt"] for item in items] == [1, 2, 3, 1, 2]
    assert [item["status"] for item in items] == [
        "failed",
        "failed",
        "failed",
        "failed",
        "done",
    ]
    started_at_values = [datetime.fromisoformat(item["started_at"]) for item in items]
    assert started_at_values == sorted(started_at_values)
    assert set(items[0]) == {
        "attempt",
        "status",
        "error",
        "started_at",
        "finished_at",
    }
    assert items[-1]["error"] is None


def test_manual_retry_clears_stale_warnings_and_preserves_extra_and_runs(
    client: TestClient, app: Any
) -> None:
    csrf, admin_id = _admin_login(client)
    headers = mutation_headers(csrf)

    base = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
    with app.state.session_factory() as db:
        failed = Job(
            kind="import",
            user_id=admin_id,
            status="failed",
            priority=0,
            payload={},
            extra={
                "warnings": ["stale warning"],
                "recovery": {"stage": "retryable", "kept": 7},
                "note": "keep me",
            },
            progress=10,
            error="boom",
            attempts=2,
            started_at=base,
            finished_at=base + timedelta(minutes=1),
        )
        paused = Job(
            kind="import",
            user_id=admin_id,
            status="paused",
            priority=0,
            payload={},
            extra={"warnings": ["pause warning"], "note": "preserve on resume"},
            progress=20,
            attempts=1,
            started_at=base,
        )
        db.add_all([failed, paused])
        db.flush()
        db.add(
            JobRun(
                job_id=failed.id,
                attempt=1,
                claim_token="retry-warning-1",
                status="failed",
                error="first boom",
                started_at=base,
                finished_at=base + timedelta(minutes=1),
            )
        )
        db.commit()
        failed_id = int(failed.id)
        paused_id = int(paused.id)

    retried = client.post(f"/api/jobs/{failed_id}/retry", headers=headers)
    assert retried.status_code == 200, retried.text
    with app.state.session_factory() as db:
        row = db.get(Job, failed_id)
        assert row is not None
        assert row.status == "queued"
        assert row.extra == {"recovery": {"stage": "retryable", "kept": 7}, "note": "keep me"}
        runs = db.scalars(select(JobRun).where(JobRun.job_id == failed_id)).all()
        assert len(runs) == 1
        assert runs[0].error == "first boom"

    resumed = client.post(f"/api/jobs/{paused_id}/resume", headers=headers)
    assert resumed.status_code == 200, resumed.text
    with app.state.session_factory() as db:
        row = db.get(Job, paused_id)
        assert row is not None
        assert row.status == "queued"
        assert row.extra == {"warnings": ["pause warning"], "note": "preserve on resume"}

def test_artist_resync_retry_is_rejected_and_resume_keeps_manifest(
    client: TestClient, app: Any
) -> None:
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    manifest = {"artist_id": 42, "albums": [], "downloads": []}
    extra = {
        "stage": "sync",
        "manifest": manifest,
        "expected_version": "version-1",
    }
    with app.state.session_factory() as db:
        failed = Job(
            kind="artist_resync",
            status="failed",
            priority=0,
            payload={"artist_id": 42, "version": "version-1"},
            extra=dict(extra),
            progress=50,
            attempts=2,
            error="boom",
        )
        cancelled = Job(
            kind="artist_resync",
            status="cancelled",
            priority=0,
            payload={"artist_id": 42, "version": "version-1"},
            extra=dict(extra),
            progress=50,
            attempts=1,
        )
        paused = Job(
            kind="artist_resync",
            status="paused",
            priority=0,
            payload={"artist_id": 42, "version": "version-1"},
            extra=dict(extra),
            progress=50,
            attempts=1,
        )
        db.add_all([failed, cancelled, paused])
        db.commit()
        failed_id = int(failed.id)
        cancelled_id = int(cancelled.id)
        paused_id = int(paused.id)

    for job_id in (failed_id, cancelled_id):
        retried = client.post(f"/api/jobs/{job_id}/retry", headers=headers)
        assert retried.status_code == 409
        assert retried.json()["detail"] == "Start a new re-sync from the artist page"
    resume_failed = client.post(f"/api/jobs/{failed_id}/resume", headers=headers)
    assert resume_failed.status_code == 409
    assert (
        resume_failed.json()["detail"]
        == "Start a new re-sync from the artist page"
    )
    resumed = client.post(f"/api/jobs/{paused_id}/resume", headers=headers)
    assert resumed.status_code == 200
    with app.state.session_factory() as db:
        row = db.get(Job, paused_id)
        assert row is not None
        assert row.status == "queued"
        assert row.extra["manifest"] == manifest
        assert row.extra["expected_version"] == "version-1"
