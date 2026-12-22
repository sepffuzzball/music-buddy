from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from conftest import bootstrap_login
from fastapi.testclient import TestClient

from musicbuddy.api import artists as artists_api
from musicbuddy.core import settings_store
from musicbuddy.core.security import utcnow
from musicbuddy.db.music import Album, Artist, Job, Release, Track


def _admin_login(client: TestClient) -> str:
    response = bootstrap_login(client)
    assert response.status_code == 200, response.text
    return str(response.json()["csrf"])


def _seed_summary_mix(app: Any) -> None:
    today = utcnow().astimezone(UTC).date()
    with app.state.session_factory() as db:
        library_artist = Artist(
            name="Library Artist", tidal_id="91001", monitored=True, extra={}
        )
        unmonitored_artist = Artist(
            name="Unmonitored Artist", tidal_id="91002", monitored=False, extra={}
        )
        wanted_artist = Artist(
            name="Wanted Artist", tidal_id="91003", monitored=True, extra={}
        )
        db.add_all([library_artist, unmonitored_artist, wanted_artist])
        db.flush()

        owned_album = Album(
            artist_id=library_artist.id,
            title="Owned Album",
            tidal_id="92001",
            kind="album",
            status="owned",
            extra={},
        )
        owned_ep = Album(
            artist_id=library_artist.id,
            title="Owned EP",
            tidal_id="92002",
            kind="ep",
            status="owned",
            extra={},
        )
        owned_single = Album(
            artist_id=unmonitored_artist.id,
            title="Owned Single",
            tidal_id="92003",
            kind="single",
            status="owned",
            extra={},
        )
        owned_compilation = Album(
            artist_id=unmonitored_artist.id,
            title="Owned Compilation",
            tidal_id="92004",
            kind="compilation",
            status="owned",
            extra={},
        )
        owned_live = Album(
            artist_id=wanted_artist.id,
            title="Owned Live",
            tidal_id="92005",
            kind="live",
            status="owned",
            extra={},
        )
        wanted = Album(
            artist_id=library_artist.id,
            title="Wanted Album",
            tidal_id="92006",
            kind="album",
            status="wanted",
            extra={},
        )
        queued = Album(
            artist_id=library_artist.id,
            title="Queued Album",
            tidal_id="92007",
            kind="album",
            status="queued",
            extra={},
        )
        downloading = Album(
            artist_id=unmonitored_artist.id,
            title="Downloading Album",
            tidal_id="92008",
            kind="album",
            status="downloading",
            extra={},
        )
        failed = Album(
            artist_id=wanted_artist.id,
            title="Failed Album",
            tidal_id="92009",
            kind="album",
            status="failed",
            extra={},
        )
        pending_approval = Album(
            artist_id=unmonitored_artist.id,
            title="Pending Approval Album",
            tidal_id="92010",
            kind="album",
            status="owned",
            extra={},
        )
        db.add_all(
            [
                owned_album,
                owned_ep,
                owned_single,
                owned_compilation,
                owned_live,
                wanted,
                queued,
                downloading,
                failed,
                pending_approval,
            ]
        )
        db.flush()

        db.add(
            Job(
                kind="download",
                user_id=None,
                status="pending_approval",
                priority=0,
                payload={"tidal_id": "92010"},
                progress=0,
            )
        )
        db.add_all(
            [
                Track(
                    album_id=owned_album.id,
                    title="Low Confidence",
                    path="/library/summary/01.flac",
                    confidence=0.5,
                    extra={},
                ),
                Track(
                    album_id=owned_album.id,
                    title="Ignored Low",
                    path="/library/summary/02.flac",
                    confidence=0.4,
                    extra={"import_review": "ignored"},
                ),
                Track(
                    album_id=owned_ep.id,
                    title="High Confidence",
                    path="/library/summary/03.flac",
                    confidence=1.0,
                    extra={},
                ),
                Track(
                    album_id=owned_compilation.id,
                    title="Threshold",
                    path="/library/summary/04.flac",
                    confidence=0.9,
                    extra={},
                ),
                Track(
                    album_id=owned_live.id,
                    title="Second Review",
                    path="/library/summary/05.flac",
                    confidence=0.2,
                    extra={},
                ),
            ]
        )
        db.add_all(
            [
                Release(
                    artist_id=library_artist.id,
                    title="Future Release",
                    kind="album",
                    release_date=today + timedelta(days=5),
                    source="tidal",
                    status="announced",
                    extra={},
                ),
                Release(
                    artist_id=unmonitored_artist.id,
                    title="Today Release",
                    kind="single",
                    release_date=today,
                    source="tidal",
                    status="available",
                    extra={},
                ),
                Release(
                    artist_id=wanted_artist.id,
                    title="Announced Undated",
                    kind="album",
                    release_date=None,
                    source="tidal",
                    status="announced",
                    extra={},
                ),
                Release(
                    artist_id=wanted_artist.id,
                    title="Past Release",
                    kind="album",
                    release_date=today - timedelta(days=1),
                    source="tidal",
                    status="available",
                    extra={},
                ),
                Release(
                    artist_id=wanted_artist.id,
                    title="Skipped Undated",
                    kind="album",
                    release_date=None,
                    source="tidal",
                    status="skipped",
                    extra={},
                ),
            ]
        )
        db.commit()


def test_library_summary_requires_auth_and_sets_cache_control(
    client: TestClient,
) -> None:
    assert client.get("/api/library/summary").status_code == 401
    _admin_login(client)
    response = client.get("/api/library/summary")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, max-age=30"
    assert response.json() == {
        "artists": {"total": 0, "monitored": 0, "in_library": 0},
        "albums": {"owned": 0, "tracks": 0, "artists": 0, "by_kind": {}},
        "wanted": {
            "total": 0,
            "wanted": 0,
            "queued": 0,
            "downloading": 0,
            "failed": 0,
            "artists": 0,
        },
        "upcoming": {"total": 0},
        "review": {"open": 0},
    }


def test_library_summary_counts_match_seeded_mix_and_existing_endpoints(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    _seed_summary_mix(app)

    response = client.get("/api/library/summary")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload == {
        "artists": {"total": 3, "monitored": 2, "in_library": 3},
        "albums": {
            "owned": 6,
            "tracks": 5,
            "artists": 3,
            "by_kind": {
                "album": 2,
                "ep": 1,
                "single": 1,
                "compilation": 1,
                "live": 1,
            },
        },
        "wanted": {
            "total": 4,
            "wanted": 1,
            "queued": 1,
            "downloading": 0,
            "failed": 1,
            "artists": 2,
        },
        "upcoming": {"total": 3},
        "review": {"open": 2},
    }

    wanted = client.get("/api/wanted")
    assert wanted.status_code == 200, wanted.text
    assert payload["wanted"]["total"] == wanted.json()["total"]

    library = client.get("/api/library")
    assert library.status_code == 200, library.text
    assert payload["review"]["open"] == library.json()["review_total"]


def test_library_summary_upcoming_uses_configured_timezone_boundary(
    client: TestClient, app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _admin_login(client)
    with app.state.session_factory() as db:
        artist = Artist(name="TZ Summary Artist", extra={})
        db.add(artist)
        db.flush()
        db.add(
            Release(
                artist_id=artist.id,
                title="Boundary Release",
                kind="album",
                release_date=date(2026, 12, 20),
                source="tidal",
                status="announced",
                extra={},
            )
        )
        db.commit()

    monkeypatch.setattr(
        artists_api, "utcnow", lambda: datetime(2026, 12, 21, 2, 0, tzinfo=UTC)
    )
    with app.state.session_factory() as db:
        settings_store.update(db, {"timezone": "America/New_York"})
    ny = client.get("/api/library/summary")
    assert ny.status_code == 200, ny.text
    assert ny.json()["upcoming"]["total"] == 1

    with app.state.session_factory() as db:
        settings_store.update(db, {"timezone": "UTC"})
    utc = client.get("/api/library/summary")
    assert utc.status_code == 200, utc.text
    assert utc.json()["upcoming"]["total"] == 0
