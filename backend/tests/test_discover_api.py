"""Tests for the M4 discovery REST API (DIS-06..09, USR-04, USR-08)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from urllib.parse import quote

from conftest import bootstrap_login, get_csrf, mutation_headers
from fastapi.testclient import TestClient
from sqlalchemy import select

from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import generate_token, hash_token, utcnow
from musicbuddy.db.discovery import (
    DiscoveryAutoAdd,
    DiscoveryFeedback,
    DiscoveryPrefs,
    Recommendation,
)
from musicbuddy.db.models import User, UserSession
from musicbuddy.db.music import Artist, Job
from musicbuddy.discovery.fake import FakeCatalog
from musicbuddy.discovery.sources import DiscoveryProviders
from musicbuddy.jobs.registry import PRIORITY


def _admin_login(client: TestClient) -> tuple[dict[str, str], int]:
    response = bootstrap_login(client)
    assert response.status_code == 200, response.text
    payload = response.json()
    return mutation_headers(str(payload["csrf"])), int(payload["user"]["id"])


def _add_user(
    app: Any,
    name: str,
    *,
    role: str = "member",
    needs_approval: bool = False,
) -> int:
    with app.state.session_factory() as db:
        user = User(
            name=name,
            role=role,
            theme="system",
            auth_source="bootstrap",
            username=f"user-{name.lower().replace(' ', '-')}",
            needs_approval=needs_approval,
        )
        db.add(user)
        db.commit()
        return int(user.id)


def _login_as(app: Any, user_id: int) -> tuple[TestClient, dict[str, str], int]:
    token = generate_token(16)
    now = utcnow()
    with app.state.session_factory() as db:
        db.add(
            UserSession(
                user_id=user_id,
                token_hash=hash_token(token),
                last_seen_at=now,
                expires_at=now + timedelta(days=1),
            )
        )
        db.commit()
    client = TestClient(app)
    client.cookies.set("mb_session", token)
    csrf = get_csrf(client)
    return client, mutation_headers(csrf), user_id


def _insert_rec(
    app: Any,
    *,
    user_id: int | None,
    artist_key: str,
    name: str,
    score: int = 80,
    artist_mbid: str | None = None,
    tidal_id: str | None = None,
    computed_at: Any | None = None,
) -> int:
    with app.state.session_factory() as db:
        rec = Recommendation(
            user_id=user_id,
            artist_key=artist_key,
            name=name,
            artist_mbid=artist_mbid,
            tidal_id=tidal_id,
            image="https://example.test/art.jpg",
            genres=["indie", "dream pop"],
            top_tracks=[{"title": "A Track", "url": "https://tidal.com/browse/track/1"}],
            tidal_url="https://tidal.com/browse/artist/1",
            score=score,
            raw_score=float(score),
            sources=["lastfm", "listenbrainz"],
            reasons=[],
            explanation="Because you played Seed Artist (42 plays)",
            computed_at=computed_at or utcnow(),
        )
        db.add(rec)
        db.commit()
        return int(rec.id)


def _providers(
    monkeypatch: Any,
    *,
    catalog: Any = None,
) -> None:
    providers = DiscoveryProviders(catalog=catalog)
    monkeypatch.setattr(
        "musicbuddy.api.discover.providers_for",
        lambda db, settings: providers,
    )


def test_discover_scopes_permissions_and_serialization(
    client: TestClient, app: Any, monkeypatch: Any
) -> None:
    _providers(monkeypatch)
    headers, admin_id = _admin_login(client)
    member1_id = _add_user(app, "Member One")
    member2_id = _add_user(app, "Member Two")
    member1, _member1_headers, _ = _login_as(app, member1_id)

    own_id = _insert_rec(
        app,
        user_id=member1_id,
        artist_key="mbid:own-1",
        name="Own Pick",
        artist_mbid="own-1",
        score=91,
    )
    _insert_rec(
        app,
        user_id=member2_id,
        artist_key="mbid:other-1",
        name="Other Pick",
        artist_mbid="other-1",
    )
    _insert_rec(
        app,
        user_id=admin_id,
        artist_key="mbid:admin-1",
        name="Admin Pick",
        artist_mbid="admin-1",
    )
    _insert_rec(
        app,
        user_id=None,
        artist_key="mbid:home-1",
        name="Household Pick",
        artist_mbid="home-1",
        score=77,
    )

    # Member: own feed, household feed, and forbidden user scope.
    mine = member1.get("/api/discover")
    assert mine.status_code == 200, mine.text
    body = mine.json()
    assert [item["id"] for item in body["items"]] == [own_id]
    item = body["items"][0]
    assert item == {
        "id": own_id,
        "artist_key": "mbid:own-1",
        "name": "Own Pick",
        "image": "https://example.test/art.jpg",
        "genres": ["indie", "dream pop"],
        "top_tracks": [
            {"title": "A Track", "url": "https://tidal.com/browse/track/1"}
        ],
        "tidal_url": "https://tidal.com/browse/artist/1",
        "score": 91,
        "explanation": "Because you played Seed Artist (42 plays)",
        "sources": ["lastfm", "listenbrainz"],
    }
    assert body["empty_reason"] is None
    assert body["computed_at"] is not None
    assert body["refreshing"] is False

    household = member1.get("/api/discover?scope=household")
    assert household.status_code == 200, household.text
    assert [i["name"] for i in household.json()["items"]] == ["Household Pick"]

    forbidden = member1.get("/api/discover?scope=user")
    assert forbidden.status_code == 403
    forbidden_target = member1.get(f"/api/discover?scope=user&user_id={member2_id}")
    assert forbidden_target.status_code == 403

    # Admin can view anyone's personal scope.
    admin_scope = client.get(
        f"/api/discover?scope=user&user_id={member1_id}", headers=headers
    )
    assert admin_scope.status_code == 200, admin_scope.text
    assert [i["id"] for i in admin_scope.json()["items"]] == [own_id]

    missing_user_id = client.get("/api/discover?scope=user")
    assert missing_user_id.status_code == 422
    unknown_user = client.get("/api/discover?scope=user&user_id=999999")
    assert unknown_user.status_code == 404
    bad_scope = client.get("/api/discover?scope=nope")
    assert bad_scope.status_code == 422

    # A member cannot act on another member's personal recommendation.
    _insert_rec(
        app,
        user_id=member2_id,
        artist_key="mbid:other-2",
        name="Other Two",
        artist_mbid="other-2",
    )
    with app.state.session_factory() as db:
        other_id = int(
            db.scalar(
                select(Recommendation.id).where(
                    Recommendation.artist_key == "mbid:other-2"
                )
            )
        )
    denied = member1.post(f"/api/discover/{other_id}/dismiss", headers=_member1_headers)
    assert denied.status_code == 404
    assert client.post("/api/discover/999999/dismiss", headers=headers).status_code == 404

    # Acting on a household rec records feedback for the signed-in member.
    with app.state.session_factory() as db:
        home_rec = db.scalar(
            select(Recommendation).where(Recommendation.artist_key == "mbid:home-1")
        )
        assert home_rec is not None
        home_id = int(home_rec.id)
    acted = member1.post(f"/api/discover/{home_id}/dismiss", headers=_member1_headers)
    assert acted.status_code == 200, acted.text
    assert acted.json() == {"ok": True}
    with app.state.session_factory() as db:
        feedback = db.scalar(
            select(DiscoveryFeedback).where(
                DiscoveryFeedback.user_id == member1_id,
                DiscoveryFeedback.artist_key == "mbid:home-1",
            )
        )
        assert feedback is not None and feedback.kind == "dismissed"


def test_discover_visible_filtering_and_empty_reason(
    client: TestClient, app: Any, monkeypatch: Any
) -> None:
    _providers(monkeypatch)
    member_id = _add_user(app, "Viewer")
    member, headers, _ = _login_as(app, member_id)

    # Never computed.
    initial = member.get("/api/discover")
    assert initial.status_code == 200, initial.text
    assert initial.json() == {
        "items": [],
        "computed_at": None,
        "refreshing": False,
        "empty_reason": "not_computed",
        "refresh_job": None,
    }

    # Computed with zero rows.
    with app.state.session_factory() as db:
        db.add(
            Job(
                kind="discovery_refresh",
                user_id=member_id,
                status="done",
                priority=PRIORITY["discovery"],
                payload={"scope": "user", "user_id": member_id},
                progress=100,
                attempts=1,
                next_run=utcnow(),
                finished_at=utcnow(),
            )
        )
        db.commit()
    no_history = member.get("/api/discover")
    assert no_history.status_code == 200, no_history.text
    payload = no_history.json()
    assert payload["items"] == []
    assert payload["empty_reason"] == "no_history"
    assert payload["computed_at"] is not None

    # Rows exist: dismissed, snoozed, expired snooze, and now-owned are hidden.
    visible_id = _insert_rec(
        app, user_id=member_id, artist_key="mbid:visible", name="Visible", score=95
    )
    dismissed_id = _insert_rec(
        app, user_id=member_id, artist_key="mbid:dismissed", name="Dismissed", score=90
    )  # noqa: F841
    snoozed_id = _insert_rec(
        app, user_id=member_id, artist_key="mbid:snoozed", name="Snoozed", score=85
    )  # noqa: F841
    expired_id = _insert_rec(
        app, user_id=member_id, artist_key="mbid:expired", name="Expired", score=80
    )  # noqa: F841
    _insert_rec(
        app,
        user_id=member_id,
        artist_key="mbid:owned",
        name="Owned",
        artist_mbid="owned-mbid",
        score=75,
    )
    now = utcnow()
    with app.state.session_factory() as db:
        db.add_all(
            [
                DiscoveryFeedback(
                    user_id=member_id,
                    artist_key="mbid:dismissed",
                    name="Dismissed",
                    kind="dismissed",
                    until=None,
                ),
                DiscoveryFeedback(
                    user_id=member_id,
                    artist_key="mbid:snoozed",
                    name="Snoozed",
                    kind="snoozed",
                    until=now + timedelta(days=10),
                ),
                DiscoveryFeedback(
                    user_id=member_id,
                    artist_key="mbid:expired",
                    name="Expired",
                    kind="snoozed",
                    until=now - timedelta(days=1),
                ),
                Artist(
                    name="Owned",
                    mbid="owned-mbid",
                    monitored=True,
                    policy="all",
                    extra={},
                ),
            ]
        )
        db.commit()

    filtered = member.get("/api/discover")
    assert filtered.status_code == 200, filtered.text
    body = filtered.json()
    names = [i["name"] for i in body["items"]]
    assert "Visible" in names
    assert "Expired" in names
    assert set(names) == {"Visible", "Expired"}
    assert body["empty_reason"] is None
    assert {i["id"] for i in body["items"]} == {visible_id, expired_id}
    assert dismissed_id != visible_id and snoozed_id != visible_id

    # All hidden gives all_hidden.
    with app.state.session_factory() as db:
        db.add(
            DiscoveryFeedback(
                user_id=member_id,
                artist_key="mbid:visible",
                name="Visible",
                kind="dismissed",
                until=None,
            )
        )
        expired_row = db.scalar(
            select(DiscoveryFeedback).where(
                DiscoveryFeedback.user_id == member_id,
                DiscoveryFeedback.artist_key == "mbid:expired",
            )
        )
        assert expired_row is not None
        expired_row.kind = "dismissed"
        expired_row.until = None
        db.commit()
    all_hidden = member.get("/api/discover")
    assert all_hidden.status_code == 200, all_hidden.text
    assert all_hidden.json()["items"] == []
    assert all_hidden.json()["empty_reason"] == "all_hidden"

    # Personal feeds use the owner's feedback, not the admin viewer's feedback.
    admin_session_headers, real_admin_id = _admin_login(client)
    kept_id = _insert_rec(
        app, user_id=member_id, artist_key="mbid:kept", name="Kept", score=70
    )
    with app.state.session_factory() as db:
        db.add(
            DiscoveryFeedback(
                user_id=real_admin_id,
                artist_key="mbid:kept",
                name="Kept",
                kind="dismissed",
                until=None,
            )
        )
        db.commit()
    admin_view = client.get(
        f"/api/discover?scope=user&user_id={member_id}", headers=admin_session_headers
    )
    assert admin_view.status_code == 200, admin_view.text
    assert [i["id"] for i in admin_view.json()["items"]] == [kept_id]
    assert admin_view.json()["empty_reason"] is None


def test_feed_feedback_owner_for_personal_and_viewer_for_household(
    client: TestClient, app: Any, monkeypatch: Any
) -> None:
    _providers(monkeypatch)
    headers, admin_id = _admin_login(client)
    member_id = _add_user(app, "Feedback Owner")
    member, _member_headers, _ = _login_as(app, member_id)

    admin_personal_id = _insert_rec(
        app,
        user_id=member_id,
        artist_key="mbid:admin-dismissed",
        name="Admin Dismissed",
        score=90,
    )
    _insert_rec(
        app,
        user_id=member_id,
        artist_key="mbid:member-dismissed",
        name="Member Dismissed",
        score=85,
    )
    admin_household_id = _insert_rec(
        app,
        user_id=None,
        artist_key="mbid:admin-dismissed",
        name="Admin Dismissed",
        score=80,
    )
    member_household_id = _insert_rec(
        app,
        user_id=None,
        artist_key="mbid:member-dismissed",
        name="Member Dismissed",
        score=75,
    )
    with app.state.session_factory() as db:
        db.add_all(
            [
                DiscoveryFeedback(
                    user_id=admin_id,
                    artist_key="mbid:admin-dismissed",
                    name="Admin Dismissed",
                    kind="dismissed",
                    until=None,
                ),
                DiscoveryFeedback(
                    user_id=member_id,
                    artist_key="mbid:member-dismissed",
                    name="Member Dismissed",
                    kind="dismissed",
                    until=None,
                ),
            ]
        )
        db.commit()

    # Personal feeds use the owner's feedback: the member's hide applies,
    # the admin's own hide does not.
    member_mine = member.get("/api/discover")
    assert member_mine.status_code == 200, member_mine.text
    assert [i["id"] for i in member_mine.json()["items"]] == [admin_personal_id]

    admin_view = client.get(
        f"/api/discover?scope=user&user_id={member_id}", headers=headers
    )
    assert admin_view.status_code == 200, admin_view.text
    assert [i["id"] for i in admin_view.json()["items"]] == [admin_personal_id]

    # Household feeds use the viewer's feedback, so opposite hide lists
    # produce opposite picks for the two viewers.
    member_home = member.get("/api/discover?scope=household")
    assert member_home.status_code == 200, member_home.text
    assert [i["id"] for i in member_home.json()["items"]] == [admin_household_id]

    admin_home = client.get("/api/discover?scope=household", headers=headers)
    assert admin_home.status_code == 200, admin_home.text
    assert [i["id"] for i in admin_home.json()["items"]] == [member_household_id]


def test_refresh_enqueue_dedupe_rate_limit_and_refreshing(
    client: TestClient, app: Any
) -> None:
    headers, admin_id = _admin_login(client)

    missing_csrf = client.post("/api/discover/refresh", json={"scope": "me"})
    assert missing_csrf.status_code == 403

    first = client.post(
        "/api/discover/refresh", json={"scope": "me"}, headers=headers
    )
    assert first.status_code == 202, first.text
    job_id = int(first.json()["id"])
    with app.state.session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.kind == "discovery_refresh"
        assert job.user_id == admin_id
        assert job.payload == {"scope": "user", "user_id": admin_id}
        assert job.priority == PRIORITY["discovery"]
        assert job.status == "queued"

    feed = client.get("/api/discover?scope=me")
    assert feed.status_code == 200, feed.text
    feed_body = feed.json()
    assert feed_body["refreshing"] is True
    assert feed_body["empty_reason"] == "not_computed"
    assert feed_body["refresh_job"] == {
        "id": job_id,
        "status": "queued",
        "progress": 0,
    }

    again = client.post(
        "/api/discover/refresh", json={"scope": "me"}, headers=headers
    )
    assert again.status_code == 202, again.text
    assert int(again.json()["id"]) == job_id
    with app.state.session_factory() as db:
        rows = db.scalars(
            select(Job).where(Job.kind == "discovery_refresh")
        ).all()
        assert len(rows) == 1

    household = client.post(
        "/api/discover/refresh", json={"scope": "household"}, headers=headers
    )
    assert household.status_code == 202, household.text
    household_id = int(household.json()["id"])
    assert household_id != job_id
    with app.state.session_factory() as db:
        household_job = db.get(Job, household_id)
        assert household_job is not None
        assert household_job.user_id is None
        assert household_job.payload == {"scope": "household"}
        assert household_job.priority == PRIORITY["discovery"]
    household_feed = client.get("/api/discover?scope=household")
    assert household_feed.json()["refreshing"] is True
    assert household_feed.json()["refresh_job"] == {
        "id": household_id,
        "status": "queued",
        "progress": 0,
    }

    bad_scope = client.post(
        "/api/discover/refresh", json={"scope": "user"}, headers=headers
    )
    assert bad_scope.status_code == 422

    # Rate limit is per user: 6/hour, then 429 with Retry-After.
    member_id = _add_user(app, "Limited")
    member, member_headers, _ = _login_as(app, member_id)
    ids = set()
    for _ in range(6):
        response = member.post(
            "/api/discover/refresh", json={"scope": "me"}, headers=member_headers
        )
        assert response.status_code == 202, response.text
        ids.add(int(response.json()["id"]))
    assert len(ids) == 1
    limited = member.post(
        "/api/discover/refresh", json={"scope": "me"}, headers=member_headers
    )
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers
    # Another user's bucket is independent.
    other = client.post(
        "/api/discover/refresh", json={"scope": "me"}, headers=headers
    )
    assert other.status_code == 202, other.text


def test_member_household_refresh_exposes_refresh_job(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    member_id = _add_user(app, "Household Refresher")
    member, member_headers, _ = _login_as(app, member_id)

    response = member.post(
        "/api/discover/refresh", json={"scope": "household"}, headers=member_headers
    )
    assert response.status_code == 202, response.text
    job_id = int(response.json()["id"])
    with app.state.session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.user_id is None
        assert job.payload == {"scope": "household"}

    # A non-admin member sees the ownerless household refresh on the feed.
    feed = member.get("/api/discover?scope=household")
    assert feed.status_code == 200, feed.text
    body = feed.json()
    assert body["refreshing"] is True
    assert body["refresh_job"] == {
        "id": job_id,
        "status": "queued",
        "progress": 0,
    }
    assert set(body["refresh_job"]) == {"id", "status", "progress"}

    # Other viewers of the household scope see the same active refresh.
    admin_feed = client.get("/api/discover?scope=household")
    assert admin_feed.status_code == 200, admin_feed.text
    assert admin_feed.json()["refreshing"] is True
    assert admin_feed.json()["refresh_job"]["id"] == job_id

    # Running progress is reflected, and the job disappears once done.
    with app.state.session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        job.status = "running"
        job.progress = 42
        db.commit()
    running = member.get("/api/discover?scope=household").json()
    assert running["refreshing"] is True
    assert running["refresh_job"] == {
        "id": job_id,
        "status": "running",
        "progress": 42,
    }

    with app.state.session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        job.status = "done"
        job.progress = 100
        job.finished_at = utcnow()
        db.commit()
    done = member.get("/api/discover?scope=household").json()
    assert done["refreshing"] is False
    assert done["refresh_job"] is None

    # A scope='all' refresh also covers the household feed for every viewer.
    with app.state.session_factory() as db:
        all_job = Job(
            kind="discovery_refresh",
            user_id=None,
            status="queued",
            priority=PRIORITY["discovery"],
            payload={"scope": "all"},
            progress=0,
            attempts=0,
            next_run=utcnow(),
        )
        db.add(all_job)
        db.commit()
        all_job_id = int(all_job.id)
    all_feed = member.get("/api/discover?scope=household").json()
    assert all_feed["refreshing"] is True
    assert all_feed["refresh_job"] == {
        "id": all_job_id,
        "status": "queued",
        "progress": 0,
    }


def test_add_grab_dismiss_snooze_and_feedback_contracts(
    client: TestClient, app: Any, monkeypatch: Any
) -> None:
    catalog = FakeCatalog(
        artists={"add me": "555", "grab me": "666"},
        albums={
            "666": [
                {"tidal_id": "111", "title": "Quiet", "popularity": 10},
                {"tidal_id": "222", "title": "Loud", "popularity": 95},
            ],
            "777": {"tidal_id": "333", "title": "Only", "popularity": 5},
        },
    )
    _providers(monkeypatch, catalog=catalog)
    headers, admin_id = _admin_login(client)
    add_id = _insert_rec(
        app,
        user_id=admin_id,
        artist_key="mbid:add-me",
        name="Add Me",
        score=90,
    )
    grab_id = _insert_rec(
        app,
        user_id=admin_id,
        artist_key="mbid:grab-me",
        name="Grab Me",
        tidal_id="666",
        score=85,
    )
    no_album_id = _insert_rec(
        app,
        user_id=admin_id,
        artist_key="mbid:no-album",
        name="No Album",
        tidal_id="999",
        score=80,
    )
    feedback_id = _insert_rec(
        app,
        user_id=admin_id,
        artist_key="mbid:feedback",
        name="Feedback Artist",
        score=75,
    )

    added = client.post(f"/api/discover/{add_id}/add", headers=headers)
    assert added.status_code == 200, added.text
    added_body = added.json()
    assert added_body["status"] == "monitoring"
    assert isinstance(added_body["artist_id"], int)
    with app.state.session_factory() as db:
        artist = db.get(Artist, added_body["artist_id"])
        assert artist is not None
        assert artist.name == "Add Me"
        assert artist.tidal_id == "555"
        assert artist.monitored is True

    grabbed = client.post(f"/api/discover/{grab_id}/grab", headers=headers)
    assert grabbed.status_code == 200, grabbed.text
    grab_body = grabbed.json()
    assert grab_body["status"] == "queued"
    assert isinstance(grab_body["artist_id"], int)
    assert isinstance(grab_body["job_id"], int)
    with app.state.session_factory() as db:
        job = db.get(Job, grab_body["job_id"])
        assert job is not None
        assert job.kind == "download"
        assert job.user_id == admin_id
        assert job.payload == {"tidal_id": "222"}
        assert job.priority == PRIORITY["manual"]

    no_album = client.post(f"/api/discover/{no_album_id}/grab", headers=headers)
    assert no_album.status_code == 200, no_album.text
    no_album_body = no_album.json()
    assert no_album_body["status"] == "no_album"
    assert isinstance(no_album_body["artist_id"], int)
    assert no_album_body["job_id"] is None

    dismissed = client.post(f"/api/discover/{feedback_id}/dismiss", headers=headers)
    assert dismissed.status_code == 200, dismissed.text
    assert dismissed.json() == {"ok": True}

    listing = client.get("/api/discover/feedback")
    assert listing.status_code == 200, listing.text
    items = listing.json()["items"]
    assert len(items) == 1
    assert items[0] == {
        "artist_key": "mbid:feedback",
        "name": "Feedback Artist",
        "kind": "dismissed",
        "until": None,
    }

    # Dismissed -> snooze with the UI's {days: 30} body.
    snoozed = client.post(
        f"/api/discover/{feedback_id}/snooze", json={"days": 30}, headers=headers
    )
    assert snoozed.status_code == 200, snoozed.text
    snooze_body = snoozed.json()
    assert snooze_body["ok"] is True
    until = snooze_body["until"]
    assert isinstance(until, str)
    with app.state.session_factory() as db:
        row = db.scalar(
            select(DiscoveryFeedback).where(
                DiscoveryFeedback.user_id == admin_id,
                DiscoveryFeedback.artist_key == "mbid:feedback",
            )
        )
        assert row is not None
        assert row.kind == "snoozed"
        assert row.until is not None and row.until.isoformat() == until

    listing = client.get("/api/discover/feedback").json()["items"]
    assert listing[0]["kind"] == "snoozed"
    assert listing[0]["until"] == until

    # Snooze bounds: 0, 366 and non-integers are rejected; 1 and 365 accepted.
    for bad in (0, 366, -1):
        bad_response = client.post(
            f"/api/discover/{feedback_id}/snooze",
            json={"days": bad},
            headers=headers,
        )
        assert bad_response.status_code == 422
    for good in (1, 365):
        ok_response = client.post(
            f"/api/discover/{feedback_id}/snooze",
            json={"days": good},
            headers=headers,
        )
        assert ok_response.status_code == 200, ok_response.text

    # Default pause uses configured snooze_days and returns its until.
    default_snooze = client.post(
        f"/api/discover/{feedback_id}/snooze", headers=headers
    )
    assert default_snooze.status_code == 200, default_snooze.text
    assert isinstance(default_snooze.json()["until"], str)

    # URL-encoded key delete returns 204, then 404 once no longer hidden.
    encoded = quote("mbid:feedback", safe="")
    deleted = client.delete(
        f"/api/discover/feedback/{encoded}", headers=headers
    )
    assert deleted.status_code == 204, deleted.text
    assert deleted.content == b""
    assert client.get("/api/discover/feedback").json()["items"] == []
    missing = client.delete(f"/api/discover/feedback/{encoded}", headers=headers)
    assert missing.status_code == 404


def test_add_and_grab_identity_conflict_returns_409_without_changes(
    client: TestClient, app: Any, monkeypatch: Any
) -> None:
    _providers(monkeypatch, catalog=FakeCatalog(albums={}))
    headers, admin_id = _admin_login(client)
    with app.state.session_factory() as db:
        mbid_row = Artist(
            name="MBID Entry",
            mbid="conflict-mbid",
            monitored=False,
            owner_id=admin_id,
            extra={},
        )
        tidal_row = Artist(
            name="Tidal Entry",
            tidal_id="conflict-tidal",
            monitored=False,
            owner_id=admin_id,
            extra={},
        )
        db.add_all([mbid_row, tidal_row])
        db.commit()
        mbid_row_id = int(mbid_row.id)
        tidal_row_id = int(tidal_row.id)
    rec_id = _insert_rec(
        app,
        user_id=admin_id,
        artist_key="mbid:conflict",
        name="Conflict Artist",
        artist_mbid="conflict-mbid",
        tidal_id="conflict-tidal",
    )

    for action in ("add", "grab"):
        response = client.post(
            f"/api/discover/{rec_id}/{action}", headers=headers
        )
        assert response.status_code == 409, response.text
        assert response.json() == {
            "detail": (
                "This artist matches two different library entries. "
                "An admin needs to fix them before it can be added."
            ),
            "code": "artist_identity_conflict",
        }
        with app.state.session_factory() as db:
            assert db.scalars(select(Job)).all() == []
            mbid_row = db.get(Artist, mbid_row_id)
            tidal_row = db.get(Artist, tidal_row_id)
            assert mbid_row is not None
            assert tidal_row is not None
            assert mbid_row.monitored is False
            assert mbid_row.tidal_id is None
            assert tidal_row.monitored is False
            assert tidal_row.mbid is None


def test_add_and_grab_approval_for_member(
    client: TestClient, app: Any, monkeypatch: Any
) -> None:
    catalog = FakeCatalog(
        artists={"pending artist": "888"},
        albums={"888": {"tidal_id": "444", "title": "Pending Album", "popularity": 50}},
    )
    _providers(monkeypatch, catalog=catalog)
    _admin_login(client)
    member_id = _add_user(app, "Approval Member", needs_approval=True)
    member, headers, _ = _login_as(app, member_id)
    rec_id = _insert_rec(
        app,
        user_id=member_id,
        artist_key="mbid:pending",
        name="Pending Artist",
        score=90,
    )

    added = member.post(f"/api/discover/{rec_id}/add", headers=headers)
    assert added.status_code == 200, added.text
    added_body = added.json()
    assert added_body["status"] == "pending_approval"
    assert isinstance(added_body["artist_id"], int)
    with app.state.session_factory() as db:
        artist = db.get(Artist, added_body["artist_id"])
        assert artist is not None
        assert artist.monitored is False
        approval = db.scalar(
            select(Job).where(
                Job.kind == "monitor_artist",
                Job.status == "pending_approval",
            )
        )
        assert approval is not None
        assert approval.user_id == member_id

    grabbed = member.post(f"/api/discover/{rec_id}/grab", headers=headers)
    assert grabbed.status_code == 200, grabbed.text
    grab_body = grabbed.json()
    assert grab_body["status"] == "pending_approval"
    assert isinstance(grab_body["artist_id"], int)
    assert isinstance(grab_body["job_id"], int)
    with app.state.session_factory() as db:
        job = db.get(Job, grab_body["job_id"])
        assert job is not None
        assert job.kind == "download"
        assert job.status == "pending_approval"
        assert job.user_id == member_id


def test_grab_requires_tidal_and_maps_provider_blocked(
    client: TestClient, app: Any, monkeypatch: Any
) -> None:
    headers, admin_id = _admin_login(client)
    rec_id = _insert_rec(
        app,
        user_id=admin_id,
        artist_key="mbid:grab-check",
        name="Grab Check",
        tidal_id="123",
    )

    _providers(monkeypatch, catalog=None)
    missing = client.post(f"/api/discover/{rec_id}/grab", headers=headers)
    assert missing.status_code == 409
    assert missing.json() == {
        "detail": "TIDAL isn't connected, so albums can't be grabbed yet.",
        "code": "tidal_not_connected",
    }

    class BlockedCatalog:
        def resolve_artist(self, name: str, mbid: str | None) -> str | None:
            return "123"

        def top_album(self, artist_tidal_id: str) -> dict[str, Any] | None:
            raise ProviderBlocked("tidal", utcnow() + timedelta(seconds=90))

    _providers(monkeypatch, catalog=BlockedCatalog())
    blocked = client.post(f"/api/discover/{rec_id}/grab", headers=headers)
    assert blocked.status_code == 503
    assert blocked.headers["Retry-After"].isdigit()
    assert int(blocked.headers["Retry-After"]) > 0
    assert "TIDAL is paused until" in blocked.json()["detail"]


def test_discovery_prefs_validation_admin_endpoints_and_member_forbidden(
    client: TestClient, app: Any
) -> None:
    headers, admin_id = _admin_login(client)
    member_id = _add_user(app, "Prefs Member", needs_approval=True)
    member, member_headers, _ = _login_as(app, member_id)
    now = utcnow()

    with app.state.session_factory() as db:
        db.add_all(
            [
                DiscoveryAutoAdd(
                    user_id=member_id,
                    artist_key="mbid:a1",
                    created_at=now - timedelta(days=1),
                ),
                DiscoveryAutoAdd(
                    user_id=member_id,
                    artist_key="mbid:a2",
                    created_at=now - timedelta(days=6),
                ),
                DiscoveryAutoAdd(
                    user_id=member_id,
                    artist_key="mbid:old",
                    created_at=now - timedelta(days=8),
                ),
            ]
        )
        db.commit()

    initial = member.get("/api/me/discovery-prefs")
    assert initial.status_code == 200, initial.text
    assert initial.json() == {
        "auto_add": False,
        "min_score": 70,
        "weekly_cap": 2,
        "needs_approval": True,
        "auto_adds_this_week": 2,
    }

    patched = member.patch(
        "/api/me/discovery-prefs",
        json={"auto_add": True, "min_score": 80},
        headers=member_headers,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json() == {
        "auto_add": True,
        "min_score": 80,
        "weekly_cap": 2,
        "needs_approval": True,
        "auto_adds_this_week": 2,
    }
    with app.state.session_factory() as db:
        row = db.get(DiscoveryPrefs, member_id)
        assert row is not None
        assert row.auto_add is True
        assert row.min_score == 80
        assert row.weekly_cap == 2

    for bad_payload in (
        {"min_score": -1},
        {"min_score": 101},
        {"weekly_cap": -1},
        {"weekly_cap": 21},
        {"auto_add": None},
    ):
        bad = member.patch(
            "/api/me/discovery-prefs", json=bad_payload, headers=member_headers
        )
        assert bad.status_code == 422, (bad_payload, bad.text)

    for good_payload in (
        {"min_score": 0},
        {"min_score": 100},
        {"weekly_cap": 0},
        {"weekly_cap": 20},
    ):
        good = member.patch(
            "/api/me/discovery-prefs", json=good_payload, headers=member_headers
        )
        assert good.status_code == 200, (good_payload, good.text)

    # Admin reads and updates any user's preferences; needs_approval is read-only.
    admin_get = client.get(f"/api/admin/users/{member_id}/discovery-prefs")
    assert admin_get.status_code == 200, admin_get.text
    assert admin_get.json()["needs_approval"] is True
    admin_patch = client.patch(
        f"/api/admin/users/{member_id}/discovery-prefs",
        json={"auto_add": False, "min_score": 65, "weekly_cap": 4},
        headers=headers,
    )
    assert admin_patch.status_code == 200, admin_patch.text
    assert admin_patch.json()["auto_add"] is False
    assert admin_patch.json()["min_score"] == 65
    assert admin_patch.json()["weekly_cap"] == 4
    assert admin_patch.json()["needs_approval"] is True

    admin_own = client.get("/api/me/discovery-prefs")
    assert admin_own.status_code == 200
    assert admin_own.json()["needs_approval"] is False
    assert admin_own.json()["auto_adds_this_week"] == 0
    assert admin_id > 0

    # Members are forbidden from the admin endpoints.
    assert member.get(f"/api/admin/users/{member_id}/discovery-prefs").status_code == 403
    assert (
        member.patch(
            f"/api/admin/users/{member_id}/discovery-prefs",
            json={"auto_add": True},
            headers=member_headers,
        ).status_code
        == 403
    )
    assert client.get("/api/admin/users/999999/discovery-prefs").status_code == 404
    assert (
        client.patch(
            "/api/admin/users/999999/discovery-prefs",
            json={"auto_add": True},
            headers=headers,
        ).status_code
        == 404
    )


def test_all_mutations_require_csrf(client: TestClient, app: Any) -> None:
    _headers, admin_id = _admin_login(client)
    member_id = _add_user(app, "Csrf Member")
    rec_id = _insert_rec(
        app,
        user_id=admin_id,
        artist_key="mbid:csrf",
        name="Csrf Artist",
    )
    with app.state.session_factory() as db:
        db.add(
            DiscoveryFeedback(
                user_id=admin_id,
                artist_key="mbid:csrf",
                name="Csrf Artist",
                kind="dismissed",
                until=None,
            )
        )
        db.commit()

    calls = [
        ("POST", "/api/discover/refresh", {"scope": "me"}),
        ("POST", f"/api/discover/{rec_id}/add", None),
        ("POST", f"/api/discover/{rec_id}/grab", None),
        ("POST", f"/api/discover/{rec_id}/dismiss", None),
        ("POST", f"/api/discover/{rec_id}/snooze", {"days": 30}),
        ("DELETE", "/api/discover/feedback/mbid%3Acsrf", None),
        ("PATCH", "/api/me/discovery-prefs", {"auto_add": True}),
        (
            "PATCH",
            f"/api/admin/users/{member_id}/discovery-prefs",
            {"auto_add": True},
        ),
    ]
    for method, path, body in calls:
        kwargs: dict[str, Any] = {}
        if body is not None:
            kwargs["json"] = body
        response = client.request(method, path, **kwargs)
        assert response.status_code == 403, (method, path, response.text)
