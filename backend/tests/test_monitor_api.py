from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from conftest import (
    bootstrap_login,
    complete_plex_callback,
    get_csrf,
    mutation_headers,
    start_plex,
)
from fastapi.testclient import TestClient
from sqlalchemy import select

from musicbuddy.core.artwork import local_art_hash
from musicbuddy.core.security import hash_token, utcnow
from musicbuddy.db.models import User
from musicbuddy.db.music import (
    Album,
    Artist,
    Job,
    Link,
    Notification,
    Release,
    UsageLedger,
)
from musicbuddy.jobs.registry import PRIORITY
from musicbuddy.providers.plex import PlexAccount
from musicbuddy.providers.tidal import FakeSourceProvider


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


def test_patch_artist_monitoring_policy_types_and_discography_sync(
    client: TestClient, app: Any
) -> None:
    csrf, admin_id = _admin_login(client)
    headers = mutation_headers(csrf)

    assert (
        client.patch(
            "/api/artists/1", json={"monitored": True}, headers=headers
        ).status_code
        == 404
    )

    with app.state.session_factory() as db:
        artist = Artist(
            name="Patch Artist",
            tidal_id="41001",
            monitored=False,
            policy="all",
            extra={},
            release_types=["album", "ep", "single"],
        )
        db.add(artist)
        db.commit()
        artist_id = artist.id

    turn_on = client.patch(
        f"/api/artists/{artist_id}",
        json={
            "monitored": True,
            "policy": "albums_eps",
            "release_types": ["album", "ep", "album"],
        },
        headers=headers,
    )
    assert turn_on.status_code == 200, turn_on.text
    payload = turn_on.json()
    assert payload == {
        "id": artist_id,
        "name": "Patch Artist",
        "tidal_id": "41001",
        "monitored": True,
        "policy": "albums_eps",
        "release_types": ["album", "ep"],
    }
    with app.state.session_factory() as db:
        stored = db.get(Artist, artist_id)
        assert stored is not None
        assert stored.monitored is True
        assert stored.policy == "albums_eps"
        assert stored.release_types == ["album", "ep"]
        assert isinstance(stored.extra, dict)
        assert isinstance(stored.extra.get("monitored_at"), str)
        jobs = db.scalars(select(Job)).all()
        assert len(jobs) == 1
        job = jobs[0]
        assert job.kind == "discography_sync"
        assert job.user_id == admin_id
        assert job.payload == {"artist_id": artist_id}
        assert job.priority == PRIORITY["backfill"]
        assert job.status == "queued"

    # Turning monitoring off does not enqueue another sync.
    turn_off = client.patch(
        f"/api/artists/{artist_id}",
        json={"monitored": False, "policy": "future"},
        headers=headers,
    )
    assert turn_off.status_code == 200, turn_off.text
    assert turn_off.json()["monitored"] is False
    assert turn_off.json()["policy"] == "future"
    with app.state.session_factory() as db:
        jobs = db.scalars(select(Job)).all()
        assert len(jobs) == 1

    bad_policy = client.patch(
        f"/api/artists/{artist_id}",
        json={"policy": "everything"},
        headers=headers,
    )
    assert bad_policy.status_code == 422
    bad_type = client.patch(
        f"/api/artists/{artist_id}",
        json={"release_types": ["bogus"]},
        headers=headers,
    )
    assert bad_type.status_code == 422

    missing_csrf = client.patch(
        f"/api/artists/{artist_id}", json={"monitored": True}
    )
    assert missing_csrf.status_code == 403


def test_patch_artist_member_quota_and_any_artist_access(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    _admin_login(client)
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)

    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.quota_artists_week = 1
        db.add(
            UsageLedger(
                user_id=member_id,
                kind="artist_activation",
                amount=1,
                artist_id=999,
                created_at=utcnow() - timedelta(days=1),
            )
        )
        db.add(
            UsageLedger(
                user_id=member_id,
                kind="artist_activation",
                amount=1,
                artist_id=998,
                created_at=utcnow() - timedelta(days=8),
            )
        )
        target = Artist(
            name="Household Artist",
            tidal_id="42002",
            monitored=False,
            owner_id=None,
            extra={},
        )
        db.add(target)
        db.commit()
        target_id = target.id

    blocked = member_client.patch(
        f"/api/artists/{target_id}",
        json={"monitored": True},
        headers=member_headers,
    )
    assert blocked.status_code == 429, blocked.text
    assert blocked.json() == {"detail": "Weekly artist quota reached"}
    with app.state.session_factory() as db:
        artist = db.get(Artist, target_id)
        assert artist is not None
        assert artist.monitored is False

    # With no weekly quota configured, members may monitor any artist.
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.quota_artists_week = None
        db.commit()

    allowed = member_client.patch(
        f"/api/artists/{target_id}",
        json={"monitored": True},
        headers=member_headers,
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["monitored"] is True

    # Admins are exempt even with a quota set.
    csrf, admin_id = _admin_login(client)
    with app.state.session_factory() as db:
        admin = db.get(User, admin_id)
        assert admin is not None
        admin.quota_artists_week = 0
        other = Artist(
            name="Admin Target",
            tidal_id="42003",
            monitored=False,
            owner_id=admin_id,
            extra={},
            created_at=utcnow(),
        )
        db.add(other)
        db.commit()
        other_id = other.id
    admin_patch = client.patch(
        f"/api/artists/{other_id}",
        json={"monitored": True},
        headers=mutation_headers(csrf),
    )
    assert admin_patch.status_code == 200
    assert admin_patch.json()["monitored"] is True


def test_member_patch_approval_keeps_artist_unchanged_and_reuses_job(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    _admin_login(client)
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    headers = mutation_headers(member_csrf)
    app.state.tidal_source_factory = lambda db, settings: FakeSourceProvider(
        artists=[{"id": "42102", "name": "Already Monitored"}]
    )

    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.needs_approval = True
        target = Artist(
            name="Approval Target",
            tidal_id="42101",
            monitored=False,
            owner_id=None,
            extra={},
        )
        monitored = Artist(
            name="Already Monitored",
            tidal_id="42102",
            monitored=True,
            owner_id=None,
            extra={"monitored_at": "keep-me"},
        )
        db.add_all([target, monitored])
        db.commit()
        target_id = target.id
        monitored_id = monitored.id

    pending = member_client.patch(
        f"/api/artists/{target_id}",
        json={"monitored": True},
        headers=headers,
    )
    assert pending.status_code == 202, pending.text
    pending_body = pending.json()
    assert set(pending_body) == {"id", "status"}
    assert pending_body["status"] == "pending_approval"

    with app.state.session_factory() as db:
        target = db.get(Artist, target_id)
        assert target is not None
        assert target.monitored is False
        assert "monitored_at" not in target.extra
        job = db.get(Job, pending_body["id"])
        assert job is not None
        assert job.kind == "monitor_artist"
        assert job.status == "pending_approval"
        assert job.user_id == member_id
        assert job.payload == {"artist_id": target_id}
        assert db.scalars(select(UsageLedger)).all() == []
        assert db.scalar(
            select(Job).where(Job.kind == "discography_sync")
        ) is None

    again = member_client.patch(
        f"/api/artists/{target_id}",
        json={"monitored": True},
        headers=headers,
    )
    assert again.status_code == 202, again.text
    assert again.json() == pending_body
    with app.state.session_factory() as db:
        assert len(
            db.scalars(
                select(Job).where(
                    Job.kind == "monitor_artist",
                    Job.status == "pending_approval",
                )
            ).all()
        ) == 1

    existing = member_client.patch(
        f"/api/artists/{monitored_id}",
        json={"monitored": True},
        headers=headers,
    )
    assert existing.status_code == 200, existing.text
    assert existing.json()["monitored"] is True

    # Re-requesting an already-monitored artist through the add endpoint keeps it on.
    added = member_client.post(
        "/api/library/artists",
        json={"tidal_id": "42102", "name": "Already Monitored"},
        headers=headers,
    )
    assert added.status_code == 200, added.text
    assert added.json() == {"id": monitored_id, "status": "monitored"}
    with app.state.session_factory() as db:
        monitored = db.get(Artist, monitored_id)
        assert monitored is not None
        assert monitored.monitored is True
        assert monitored.extra["monitored_at"] == "keep-me"
        pending_jobs = db.scalars(
            select(Job).where(
                Job.kind == "monitor_artist",
                Job.payload == {"artist_id": monitored_id},
            )
        ).all()
        assert pending_jobs == []


def test_wanted_lists_monitored_albums_and_pending_approval_downloads(
    client: TestClient, app: Any
) -> None:
    assert client.get("/api/wanted").status_code == 401
    _admin_login(client)

    with app.state.session_factory() as db:
        monitored = Artist(name="Zeta", tidal_id="43001", monitored=True, extra={})
        unmonitored = Artist(name="Alpha", tidal_id="43002", monitored=False, extra={})
        other = Artist(name="Mid", tidal_id="43003", monitored=True, extra={})
        db.add_all([monitored, unmonitored, other])
        db.flush()

        wanted = Album(
            artist_id=monitored.id,
            title="Wanted One",
            tidal_id="43011",
            kind="album",
            status="wanted",
            release_date=date(2026, 5, 1),
            cover="https://covers.example/wanted.jpg",
            extra={},
        )
        downloading_art = {
            "source": "file",
            "name": "cover.jpg",
            "mtime": 10,
            "size": 123,
        }
        downloading = Album(
            artist_id=monitored.id,
            title="Downloading One",
            tidal_id="43012",
            kind="ep",
            status="downloading",
            cover="https://covers.example/remote.jpg",
            extra={"local_art": downloading_art},
        )
        failed = Album(
            artist_id=other.id,
            title="Failed One",
            tidal_id="43013",
            kind="single",
            status="failed",
            cover=None,
            extra={},
        )
        owned = Album(
            artist_id=monitored.id,
            title="Owned One",
            tidal_id="43014",
            kind="album",
            status="owned",
            cover=None,
            extra={},
        )
        hidden = Album(
            artist_id=unmonitored.id,
            title="Hidden Wanted",
            tidal_id="43015",
            kind="album",
            status="wanted",
            cover=None,
            extra={},
        )
        pending = Album(
            artist_id=unmonitored.id,
            title="Pending Approval Album",
            tidal_id="43016",
            kind="album",
            status="owned",
            cover=None,
            extra={},
        )
        db.add_all([wanted, downloading, failed, owned, hidden, pending])
        db.flush()
        downloading_id = downloading.id
        db.add(
            Job(
                kind="download",
                user_id=None,
                status="pending_approval",
                priority=0,
                payload={"tidal_id": "43016"},
                progress=0,
            )
        )
        db.commit()

    response = client.get("/api/wanted")
    assert response.status_code == 200, response.text
    payload = response.json()
    titles = [item["title"] for item in payload["items"]]
    assert titles == [
        "Pending Approval Album",
        "Failed One",
        "Downloading One",
        "Wanted One",
    ]
    assert payload["total"] == 4
    first = payload["items"][0]
    assert first == {
        "id": first["id"],
        "title": "Pending Approval Album",
        "artist": "Alpha",
        "artist_id": first["artist_id"],
        "kind": "album",
        "date": None,
        "cover": None,
        "status": "owned",
        "tidal_id": "43016",
    }
    wanted_item = next(item for item in payload["items"] if item["title"] == "Wanted One")
    assert wanted_item["date"] == "2026-05-01"
    assert wanted_item["cover"] == "https://covers.example/wanted.jpg"
    downloading_item = next(
        item for item in payload["items"] if item["title"] == "Downloading One"
    )
    version = local_art_hash(downloading_art)
    assert downloading_item["cover"] == (
        f"/api/library/albums/{downloading_id}/cover?v={version}"
    )

    page = client.get("/api/wanted?offset=1&limit=2")
    assert page.status_code == 200
    page_payload = page.json()
    assert page_payload["total"] == 4
    assert [item["title"] for item in page_payload["items"]] == [
        "Failed One",
        "Downloading One",
    ]


def test_calendar_filters_cover_and_member_scope(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    _admin_login(client)
    member_client, _, member_id = _member_login(app, fake_provider)

    with app.state.session_factory() as db:
        admin_id = db.scalar(select(User.id).where(User.role == "admin"))
        assert admin_id is not None
        admin_artist = Artist(
            name="Admin Artist", tidal_id="44001", monitored=True, owner_id=admin_id, extra={}
        )
        member_artist = Artist(
            name="Member Artist",
            tidal_id="44002",
            monitored=True,
            owner_id=member_id,
            extra={},
        )
        db.add_all([admin_artist, member_artist])
        db.flush()
        album = Album(
            artist_id=admin_artist.id,
            title="Album With Cover",
            tidal_id="44011",
            kind="album",
            status="owned",
            cover="https://covers.example/album.jpg",
            extra={},
        )
        db.add(album)
        db.flush()
        db.add_all(
            [
                Release(
                    artist_id=admin_artist.id,
                    title="Admin Release",
                    kind="album",
                    release_date=date(2026, 3, 10),
                    source="musicbrainz",
                    status="announced",
                    album_id=album.id,
                    extra={"cover": "https://covers.example/release.jpg"},
                ),
                Release(
                    artist_id=admin_artist.id,
                    title="Admin Single",
                    kind="single",
                    release_date=date(2026, 3, 15),
                    source="tidal",
                    status="available",
                    album_id=album.id,
                    extra={},
                ),
                Release(
                    artist_id=member_artist.id,
                    title="Member Release",
                    kind="ep",
                    release_date=date(2026, 4, 1),
                    source="musicbrainz",
                    status="announced",
                    extra={},
                ),
                Release(
                    artist_id=member_artist.id,
                    title="Outside Range",
                    kind="album",
                    release_date=date(2026, 6, 1),
                    source="musicbrainz",
                    status="announced",
                    extra={},
                ),
                Release(
                    artist_id=member_artist.id,
                    title="Undated",
                    kind="album",
                    release_date=None,
                    source="musicbrainz",
                    status="announced",
                    extra={},
                ),
            ]
        )
        db.commit()
        admin_artist_id = admin_artist.id
        member_artist_id = member_artist.id

    response = client.get(
        "/api/calendar?start=2026-03-01&end=2026-04-30"
    )
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["title"] for item in items] == [
        "Admin Release",
        "Admin Single",
        "Member Release",
    ]
    admin_release = items[0]
    assert admin_release == {
        "id": admin_release["id"],
        "title": "Admin Release",
        "artist": "Admin Artist",
        "artist_id": admin_artist_id,
        "kind": "album",
        "date": "2026-03-10",
        "status": "announced",
        "source": "musicbrainz",
        "cover": "https://covers.example/release.jpg",
    }
    # Falls back to the album cover when the release has none of its own.
    assert items[1]["cover"] == "https://covers.example/album.jpg"

    by_artist = client.get(
        f"/api/calendar?start=2026-03-01&end=2026-04-30&artist_id={member_artist_id}"
    )
    assert [item["title"] for item in by_artist.json()["items"]] == ["Member Release"]

    by_kind = client.get(
        "/api/calendar?start=2026-03-01&end=2026-04-30&kind=single"
    )
    assert [item["title"] for item in by_kind.json()["items"]] == ["Admin Single"]

    by_owner = client.get(
        f"/api/calendar?start=2026-03-01&end=2026-04-30&user_id={member_id}"
    )
    assert [item["title"] for item in by_owner.json()["items"]] == ["Member Release"]

    admin_only = client.get(
        f"/api/calendar?start=2026-03-01&end=2026-04-30&user_id={admin_id}"
    )
    assert [item["title"] for item in admin_only.json()["items"]] == [
        "Admin Release",
        "Admin Single",
    ]

    # Members may filter by their own id or omit it, never by someone else.
    member_own = member_client.get(
        f"/api/calendar?start=2026-03-01&end=2026-04-30&user_id={member_id}"
    )
    assert member_own.status_code == 200
    assert [item["title"] for item in member_own.json()["items"]] == ["Member Release"]
    member_omit = member_client.get("/api/calendar?start=2026-03-01&end=2026-04-30")
    assert member_omit.status_code == 200
    assert len(member_omit.json()["items"]) == 3
    member_other = member_client.get(
        f"/api/calendar?start=2026-03-01&end=2026-04-30&user_id={admin_id}"
    )
    assert member_other.status_code == 403

    assert (
        client.get("/api/calendar?start=2026-04-30&end=2026-03-01").status_code == 422
    )
    assert (
        client.get("/api/calendar?start=2025-01-01&end=2026-03-01").status_code == 422
    )
    assert client.get("/api/calendar?start=2026-03-01").status_code == 422
    assert member_client.get("/api/calendar?start=2026-03-01&end=2026-04-30").status_code == 200


def test_calendar_feed_lifecycle_and_ics_endpoint(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    assert client.get("/api/calendar/feed").status_code == 401
    csrf, admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    _member_login(app, fake_provider)

    today = utcnow().date()
    with app.state.session_factory() as db:
        member = db.scalar(select(User).where(User.role == "member"))
        assert member is not None
        admin_artist = Artist(
            name="Admin Artist",
            tidal_id="45001",
            monitored=True,
            owner_id=admin_id,
            extra={},
        )
        member_artist = Artist(
            name="Member Artist",
            tidal_id="45002",
            monitored=True,
            owner_id=member.id,
            extra={},
        )
        silent_artist = Artist(
            name="Silent Artist",
            tidal_id="45003",
            monitored=False,
            owner_id=admin_id,
            extra={},
        )
        db.add_all([admin_artist, member_artist, silent_artist])
        db.flush()
        db.add_all(
            [
                Release(
                    artist_id=admin_artist.id,
                    title="Upcoming Release",
                    kind="album",
                    release_date=today + timedelta(days=10),
                    source="musicbrainz",
                    status="announced",
                    extra={},
                ),
                Release(
                    artist_id=member_artist.id,
                    title="Recent Release",
                    kind="single",
                    release_date=today - timedelta(days=5),
                    source="musicbrainz",
                    status="available",
                    extra={},
                ),
                Release(
                    artist_id=admin_artist.id,
                    title="Old Release",
                    kind="album",
                    release_date=today - timedelta(days=31),
                    source="musicbrainz",
                    status="available",
                    extra={},
                ),
                Release(
                    artist_id=silent_artist.id,
                    title="Unmonitored Release",
                    kind="album",
                    release_date=today + timedelta(days=2),
                    source="musicbrainz",
                    status="announced",
                    extra={},
                ),
            ]
        )
        db.commit()
        admin_artist_id = admin_artist.id

    absent = client.get("/api/calendar/feed")
    assert absent.status_code == 200, absent.text
    assert absent.json() == {"exists": False}
    assert absent.headers["cache-control"] == "no-store"
    with app.state.session_factory() as db:
        assert db.scalar(select(Link).where(Link.key == f"ical:{admin_id}")) is None

    missing_create_csrf = client.post("/api/calendar/feed")
    assert missing_create_csrf.status_code == 403
    with app.state.session_factory() as db:
        assert db.scalar(select(Link).where(Link.key == f"ical:{admin_id}")) is None

    created = client.post("/api/calendar/feed", headers=headers)
    assert created.status_code == 200, created.text
    assert created.headers["cache-control"] == "no-store"
    created_body = created.json()
    assert set(created_body) == {"url"}
    url = created_body["url"]
    assert isinstance(url, str)
    prefix = "http://127.0.0.1/calendar.ics?token="
    assert url.startswith(prefix)
    token = url[len(prefix) :]
    assert token

    with app.state.session_factory() as db:
        link = db.scalar(select(Link).where(Link.key == f"ical:{admin_id}"))
        assert link is not None
        assert link.user_id == admin_id
        assert link.secret == hash_token(token)
        assert link.secret != token
        assert token not in link.secret

    duplicate = client.post("/api/calendar/feed", headers=headers)
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json() == {"detail": "A calendar link already exists"}
    assert duplicate.headers["cache-control"] == "no-store"
    with app.state.session_factory() as db:
        link = db.scalar(select(Link).where(Link.key == f"ical:{admin_id}"))
        assert link is not None
        assert link.secret == hash_token(token)

    existing = client.get("/api/calendar/feed")
    assert existing.status_code == 200
    assert existing.json() == {"exists": True}
    assert existing.headers["cache-control"] == "no-store"

    rotated_without_csrf = client.post("/api/calendar/feed/rotate")
    assert rotated_without_csrf.status_code == 403
    rotated = client.post("/api/calendar/feed/rotate", headers=headers)
    assert rotated.status_code == 200, rotated.text
    assert rotated.headers["cache-control"] == "no-store"
    rotated_body = rotated.json()
    assert set(rotated_body) == {"url"}
    new_url = rotated_body["url"]
    assert new_url.startswith(prefix)
    new_token = new_url[len(prefix) :]
    assert new_token and new_token != token
    with app.state.session_factory() as db:
        link = db.scalar(select(Link).where(Link.key == f"ical:{admin_id}"))
        assert link is not None
        assert link.secret == hash_token(new_token)

    feed_client = TestClient(app)
    old_response = feed_client.get(f"/calendar.ics?token={token}")
    assert old_response.status_code == 404
    assert old_response.headers["cache-control"] == "no-store"
    bad_response = feed_client.get("/calendar.ics?token=not-a-real-token")
    assert bad_response.status_code == 404
    missing_response = feed_client.get("/calendar.ics")
    assert missing_response.status_code == 404

    household = feed_client.get(f"/calendar.ics?token={new_token}")
    assert household.status_code == 200, household.text
    assert household.headers["content-type"].startswith("text/calendar")
    assert household.headers["cache-control"] == "no-store"
    body = household.text
    assert "BEGIN:VCALENDAR" in body
    assert "Upcoming Release" in body
    assert "Recent Release" in body
    assert "Old Release" not in body
    assert "Unmonitored Release" not in body

    mine = feed_client.get(f"/calendar.ics?token={new_token}&mine=1")
    assert mine.status_code == 200
    assert mine.headers["cache-control"] == "no-store"
    mine_body = mine.text
    assert "Upcoming Release" in mine_body
    assert "Recent Release" not in mine_body
    assert "Old Release" not in mine_body

    with app.state.session_factory() as db:
        release = db.scalar(select(Release).where(Release.title == "Upcoming Release"))
        assert release is not None
        assert release.artist_id == admin_artist_id


def test_notifications_visibility_unread_and_read_state(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    assert client.get("/api/notifications").status_code == 401
    csrf, admin_id = _admin_login(client)
    admin_headers = mutation_headers(csrf)
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)

    now = utcnow()
    with app.state.session_factory() as db:
        shared = Notification(
            user_id=None,
            kind="new_release",
            title="Shared release",
            body="A shared release arrived",
            created_at=now - timedelta(minutes=5),
        )
        shared_admin_only = Notification(
            user_id=None,
            kind="provider_paused",
            title="TIDAL paused",
            body="Paused",
            created_at=now - timedelta(minutes=4),
        )
        shared_link = Notification(
            user_id=None,
            kind="link_failed",
            title="Link failed",
            body="Link failure",
            created_at=now - timedelta(minutes=3),
        )
        tidal_unlinked = Notification(
            user_id=None,
            kind="tidal_unlinked",
            title="TIDAL unlinked",
            body="Account unavailable",
            created_at=now - timedelta(minutes=2),
        )
        admin_own = Notification(
            user_id=admin_id,
            kind="downloaded",
            title="Admin download",
            body="Done",
            created_at=now - timedelta(minutes=2),
            read_at=None,
        )
        member_own = Notification(
            user_id=member_id,
            kind="download_failed",
            title="Member failure",
            body="Failed",
            created_at=now - timedelta(minutes=1),
            read_at=None,
        )
        db.add_all(
            [shared, shared_admin_only, shared_link, tidal_unlinked, admin_own, member_own]
        )
        db.flush()
        db.commit()
        shared_id = shared.id
        admin_own_id = admin_own.id
        member_own_id = member_own.id

    member_list = member_client.get("/api/notifications")
    assert member_list.status_code == 200, member_list.text
    member_payload = member_list.json()
    member_kinds = {item["kind"] for item in member_payload["items"]}
    assert member_kinds == {"new_release", "download_failed"}
    assert member_payload["unread"] == 2
    assert all(isinstance(item["id"], int) for item in member_payload["items"])
    for item in member_payload["items"]:
        assert set(item) == {
            "id",
            "kind",
            "title",
            "body",
            "created_at",
            "read",
        }
        assert item["read"] is False

    admin_list = client.get("/api/notifications")
    assert admin_list.status_code == 200
    admin_payload = admin_list.json()
    admin_kinds = {item["kind"] for item in admin_payload["items"]}
    assert admin_kinds == {
        "new_release",
        "provider_paused",
        "link_failed",
        "tidal_unlinked",
        "downloaded",
    }
    assert admin_payload["unread"] == 5

    unread_only = member_client.get("/api/notifications?unread=1")
    assert unread_only.status_code == 200
    assert unread_only.json()["unread"] == 2
    assert len(unread_only.json()["items"]) == 2

    # Members mark their own row and the shared row without touching admin's.
    read_missing_csrf = member_client.post(
        "/api/notifications/read", json={"ids": [shared_id, member_own_id]}
    )
    assert read_missing_csrf.status_code == 403
    marked = member_client.post(
        "/api/notifications/read",
        json={"ids": [shared_id, member_own_id]},
        headers=member_headers,
    )
    assert marked.status_code == 200, marked.text
    assert marked.json() == {"ok": True}

    with app.state.session_factory() as db:
        own = db.get(Notification, member_own_id)
        assert own is not None
        assert own.read_at is not None
        other = db.get(Notification, admin_own_id)
        assert other is not None
        assert other.read_at is None
        link = db.scalar(select(Link).where(Link.key == f"notif:{member_id}"))
        assert link is not None
        assert link.user_id == member_id
        assert isinstance(link.extra, dict)
        assert isinstance(link.extra.get("notifications_read_before"), str)

    after_member_read = member_client.get("/api/notifications")
    assert after_member_read.json()["unread"] == 0
    assert all(item["read"] for item in after_member_read.json()["items"])
    assert member_client.get("/api/notifications?unread=1").json()["items"] == []

    # The admin's shared watermark is independent and still unread.
    admin_still = client.get("/api/notifications")
    assert admin_still.json()["unread"] == 5

    admin_marked = client.post(
        "/api/notifications/read", json={}, headers=admin_headers
    )
    assert admin_marked.status_code == 200
    assert admin_marked.json() == {"ok": True}
    with app.state.session_factory() as db:
        own = db.get(Notification, admin_own_id)
        assert own is not None
        assert own.read_at is not None
    after_admin = client.get("/api/notifications")
    assert after_admin.json()["unread"] == 0
    assert all(item["read"] for item in after_admin.json()["items"])
    assert client.get("/api/notifications?unread=1").json()["items"] == []

    # An unrelated notification row remains hidden from both users.
    with app.state.session_factory() as db:
        other_user = User(
            username="other",
            name="Other",
            role="member",
            theme="dark",
            auth_source="plex",
            plex_account_id=333,
        )
        db.add(other_user)
        db.flush()
        db.add(
            Notification(
                user_id=other_user.id,
                kind="downloaded",
                title="Other only",
                body="Private",
                created_at=datetime.now(UTC),
            )
        )
        db.commit()
    assert all(
        item["title"] != "Other only"
        for item in member_client.get("/api/notifications").json()["items"]
    )


def test_wanted_and_calendar_require_mutation_csrf(client: TestClient) -> None:
    _admin_login(client)
    # Fetch a session cookie so CSRF validation, not auth, is what fails.
    assert get_csrf(client)
    response = client.post("/api/calendar/feed/rotate")
    assert response.status_code == 403
    create = client.post("/api/calendar/feed")
    assert create.status_code == 403
