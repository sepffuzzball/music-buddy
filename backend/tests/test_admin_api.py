from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from conftest import (
    TEST_APP_KEY,
    bootstrap_login,
    complete_plex_callback,
    get_csrf,
    mutation_headers,
    start_plex,
)
from fastapi.testclient import TestClient
from sqlalchemy import select

from musicbuddy.core import limiter, settings_store
from musicbuddy.core.security import utcnow
from musicbuddy.core.settings_store import DEFAULT_SCHEDULES
from musicbuddy.db.models import User
from musicbuddy.db.music import (
    Album,
    AppSetting,
    Artist,
    Job,
    Notification,
    ProviderState,
    SchedulerRun,
    UsageDaily,
    UsageLedger,
)
from musicbuddy.jobs.registry import PRIORITY
from musicbuddy.providers.plex import PlexAccount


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


def test_settings_get_patch_mask_and_validation(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    _admin_login(client)
    member_client, member_csrf, _ = _member_login(app, fake_provider)

    response = client.get("/api/settings")
    assert response.status_code == 200, response.text
    defaults = response.json()
    assert defaults["daily_tracks"] == 500
    assert defaults["daily_gb"] == 25
    assert defaults["apprise_urls"] == []
    assert defaults["review_threshold"] == 0.9
    assert isinstance(defaults["schedules"], dict)
    assert defaults["schedules"]["plex_poll"] == DEFAULT_SCHEDULES["plex_poll"]

    csrf, _ = _admin_login(client)
    headers = mutation_headers(csrf)
    raw_urls = ["discord://webhook/token-secret", "mailto://user:pass@example.com"]
    patched = client.patch(
        "/api/settings",
        json={"apprise_urls": raw_urls, "daily_tracks": 123},
        headers=headers,
    )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["daily_tracks"] == 123
    assert body["daily_gb"] == 25
    assert isinstance(body["apprise_urls"], list)
    assert len(body["apprise_urls"]) == 2
    assert all(isinstance(item, str) for item in body["apprise_urls"])
    assert body["apprise_urls"][0].startswith("discord://")
    assert "token-secret" not in body["apprise_urls"][0]
    assert "pass" not in body["apprise_urls"][1]
    assert body["apprise_urls"] != raw_urls

    with app.state.session_factory() as db:
        stored = settings_store.load(db, TEST_APP_KEY)
        assert stored.apprise_urls == raw_urls
        raw_row = db.get(AppSetting, "apprise_urls")
        assert raw_row is not None
        assert raw_row.value != raw_urls
        assert "token-secret" not in str(raw_row.value)
        assert "pass" not in str(raw_row.value)

    # Reading again still masks the stored secrets.
    reread = client.get("/api/settings")
    assert reread.status_code == 200
    assert reread.json()["apprise_urls"] == body["apprise_urls"]

    partial = client.patch(
        "/api/settings",
        json={
            "track_pause_s": [3, 7],
            "quiet_hours_start": "22:00",
            "quiet_hours_end": "06:00",
        },
        headers=headers,
    )
    assert partial.status_code == 200, partial.text
    partial_body = partial.json()
    assert partial_body["track_pause_s"] == [3, 7]
    assert partial_body["quiet_hours_start"] == "22:00"
    assert partial_body["quiet_hours_end"] == "06:00"
    assert partial_body["daily_tracks"] == 123
    assert partial_body["apprise_urls"] == body["apprise_urls"]

    low_threshold = client.patch(
        "/api/settings", json={"review_threshold": 0.4}, headers=headers
    )
    assert low_threshold.status_code == 422
    low_detail = low_threshold.json()["detail"]
    assert isinstance(low_detail, list)
    assert any(err["loc"] == ["body", "review_threshold"] for err in low_detail)
    assert all("msg" in err for err in low_detail)

    high_threshold = client.patch(
        "/api/settings", json={"review_threshold": 1.5}, headers=headers
    )
    assert high_threshold.status_code == 422
    assert any(
        err["loc"] == ["body", "review_threshold"]
        for err in high_threshold.json()["detail"]
    )

    unknown = client.patch(
        "/api/settings", json={"bogus_setting": 1}, headers=headers
    )
    assert unknown.status_code == 422
    assert any(
        err["loc"] == ["body", "bogus_setting"]
        for err in unknown.json()["detail"]
    )

    cleared_quiet = client.patch(
        "/api/settings",
        json={"quiet_hours_start": None, "quiet_hours_end": None},
        headers=headers,
    )
    assert cleared_quiet.status_code == 200
    half_quiet = client.patch(
        "/api/settings", json={"quiet_hours_start": "23:00"}, headers=headers
    )
    assert half_quiet.status_code == 422
    assert any(
        "quiet_hours_end" in err["loc"] and err.get("msg")
        for err in half_quiet.json()["detail"]
    )

    bad_cron = client.patch(
        "/api/settings",
        json={"schedules": {"plex_poll": "not a cron"}},
        headers=headers,
    )
    assert bad_cron.status_code == 422
    bad_detail = bad_cron.json()["detail"]
    assert isinstance(bad_detail, list) and bad_detail
    assert any("schedules" in err["loc"] for err in bad_detail)
    assert all(err.get("msg") for err in bad_detail)

    bad_timezone = client.patch(
        "/api/settings", json={"timezone": "Not/AZone"}, headers=headers
    )
    assert bad_timezone.status_code == 422
    assert any(
        err["loc"] == ["body", "timezone"]
        for err in bad_timezone.json()["detail"]
    )

    assert (
        client.patch("/api/settings", json={"daily_tracks": 1}).status_code == 403
    )
    member_get = member_client.get("/api/settings")
    assert member_get.status_code == 403
    member_patch = member_client.patch(
        "/api/settings", json={"daily_tracks": 1}, headers=mutation_headers(member_csrf)
    )
    assert member_patch.status_code == 403


def test_settings_notifications_test_creates_notification(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    csrf, admin_id = _admin_login(client)
    member_client, member_csrf, member_id = _member_login(app, fake_provider)

    member_denied = member_client.post(
        "/api/settings/notifications/test", headers=mutation_headers(member_csrf)
    )
    assert member_denied.status_code == 403

    missing_csrf = client.post("/api/settings/notifications/test")
    assert missing_csrf.status_code == 403

    response = client.post(
        "/api/settings/notifications/test", headers=mutation_headers(csrf)
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}

    with app.state.session_factory() as db:
        rows = db.scalars(select(Notification).where(Notification.kind == "test")).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.user_id == admin_id
        assert row.title
        assert row.body
        assert row.kind == "test"
        admin_notifications = client.get("/api/notifications").json()
        assert admin_notifications["unread"] == 1
        assert admin_notifications["items"][0]["kind"] == "test"
        # The test notification belongs to the admin, not members.
        member_items = member_client.get("/api/notifications").json()["items"]
        assert all(item["kind"] != "test" for item in member_items)
        assert member_id != admin_id


def test_limits_reports_usage_caps_providers_and_queue(
    client: TestClient, app: Any, monkeypatch: Any
) -> None:
    _admin_login(client)

    now = utcnow()
    today = now.astimezone(ZoneInfo("UTC")).date()
    with app.state.session_factory() as db:
        settings_store.update(db, {"daily_tracks": 321, "daily_gb": 7.5})
        db.add(
            UsageDaily(
                day=today,
                provider=limiter.TIDAL_PROVIDER,
                tracks=120,
                bytes=123456,
            )
        )
        db.add_all(
            [
                ProviderState(
                    provider="tidal",
                    consecutive_429=2,
                    backoff_until=now + timedelta(minutes=30),
                    paused_until=None,
                    last_error="HTTP 429",
                ),
                ProviderState(
                    provider="musicbrainz",
                    consecutive_429=0,
                    backoff_until=now - timedelta(minutes=5),
                    paused_until=None,
                    last_error=None,
                ),
            ]
        )
        db.add_all(
            [
                Job(
                    kind="import",
                    user_id=None,
                    status="queued",
                    priority=0,
                    payload={},
                ),
                Job(
                    kind="import",
                    user_id=None,
                    status="queued",
                    priority=0,
                    payload={"tag": "second"},
                ),
                Job(
                    kind="download",
                    user_id=None,
                    status="pending_approval",
                    priority=0,
                    payload={"tidal_id": "1"},
                ),
                Job(
                    kind="download",
                    user_id=None,
                    status="done",
                    priority=0,
                    payload={"tidal_id": "2"},
                ),
            ]
        )
        db.commit()

    fake_stats = SimpleNamespace(f_blocks=100, f_frsize=1024, f_bavail=50)
    monkeypatch.setattr(limiter, "statvfs", lambda _path: fake_stats)

    member_client, member_csrf, _ = _member_login(app, app.state.plex_provider)
    assert member_client.get("/api/limits").status_code == 403

    response = client.get("/api/limits")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["usage_today"] == {"tracks": 120, "bytes": 123456}
    assert payload["caps"] == {"tracks": 321, "gb": 7.5}
    assert payload["quiet_now"] is False
    assert payload["disk_ok"] is True
    assert payload["queue_depth"] == 2

    by_provider = {item["provider"]: item for item in payload["providers"]}
    assert set(by_provider) == {"tidal", "musicbrainz"}
    assert by_provider["tidal"]["consecutive_429"] == 2
    assert isinstance(by_provider["tidal"]["blocked_until"], str)
    assert datetime.fromisoformat(
        by_provider["tidal"]["blocked_until"]
    ) > now
    assert by_provider["musicbrainz"]["consecutive_429"] == 0
    assert by_provider["musicbrainz"]["blocked_until"] is None

    member_headers = mutation_headers(member_csrf)
    assert member_client.post(
        "/api/settings/notifications/test", headers=member_headers
    ).status_code == 403


def test_schedules_merges_settings_with_scheduler_runs(
    client: TestClient, app: Any
) -> None:
    _admin_login(client)
    now = utcnow()
    last_run = now - timedelta(hours=2)
    next_run = now + timedelta(minutes=10)
    with app.state.session_factory() as db:
        db.add(
            SchedulerRun(
                name="plex_poll",
                last_run=last_run,
                next_run=next_run,
            )
        )
        db.add(
            SchedulerRun(
                name="download_gate",
                last_run=now,
                next_run=now,
            )
        )
        db.commit()

    response = client.get("/api/schedules")
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert {item["name"] for item in items} == set(DEFAULT_SCHEDULES)
    by_name = {item["name"]: item for item in items}
    assert by_name["plex_poll"]["cron"] == DEFAULT_SCHEDULES["plex_poll"]
    assert by_name["plex_poll"]["last_run"] is not None
    assert by_name["plex_poll"]["next_run"] is not None
    assert datetime.fromisoformat(
        by_name["plex_poll"]["last_run"].replace("Z", "+00:00")
    ).timestamp() == last_run.timestamp()
    assert datetime.fromisoformat(
        by_name["plex_poll"]["next_run"].replace("Z", "+00:00")
    ).timestamp() == next_run.timestamp()
    for name in DEFAULT_SCHEDULES:
        if name == "plex_poll":
            continue
        assert by_name[name]["last_run"] is None
        assert by_name[name]["next_run"] is None
        assert by_name[name]["cron"] == DEFAULT_SCHEDULES[name]


def test_approvals_list_approve_reject_and_artist_monitoring(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    csrf, admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)

    now = utcnow()
    with app.state.session_factory() as db:
        artist = Artist(
            name="Approved Artist",
            tidal_id="51001",
            monitored=False,
            owner_id=member_id,
            extra={},
        )
        db.add(artist)
        db.flush()
        album_one = Album(
            artist_id=artist.id,
            title="Pending Album",
            tidal_id="51011",
            kind="album",
            status="pending_approval",
            extra={},
        )
        album_two = Album(
            artist_id=artist.id,
            title="Rejected Album",
            tidal_id="51012",
            kind="album",
            status="pending_approval",
            extra={},
        )
        db.add_all([album_one, album_two])
        db.flush()

        download_job = Job(
            kind="download",
            user_id=member_id,
            status="pending_approval",
            priority=0,
            payload={"tidal_id": "51011"},
            progress=0,
            error="old error",
            claim_token="old-claim",
            created_at=now - timedelta(minutes=3),
        )
        artist_job = Job(
            kind="monitor_artist",
            user_id=member_id,
            status="pending_approval",
            priority=PRIORITY["manual"],
            payload={"artist_id": artist.id},
            progress=0,
            created_at=now - timedelta(minutes=2),
        )
        reject_job = Job(
            kind="download",
            user_id=member_id,
            status="pending_approval",
            priority=0,
            payload={"tidal_id": "51012"},
            progress=0,
            created_at=now - timedelta(minutes=1),
        )
        done_job = Job(
            kind="download",
            user_id=member_id,
            status="done",
            priority=0,
            payload={"tidal_id": "51099"},
            progress=100,
        )
        db.add_all([download_job, artist_job, reject_job, done_job])
        db.commit()
        artist_id = artist.id
        download_job_id = download_job.id
        artist_job_id = artist_job.id
        reject_job_id = reject_job.id

    listing = client.get("/api/approvals")
    assert listing.status_code == 200, listing.text
    items = listing.json()["items"]
    assert [item["id"] for item in items] == [
        download_job_id,
        artist_job_id,
        reject_job_id,
    ]
    for item in items:
        assert set(item) == {"id", "kind", "title", "user", "created_at"}
        assert item["user"] == {"id": member_id, "name": "Member"}
    assert items[0]["kind"] == "download"
    assert items[0]["title"] == "Pending Album"
    assert items[1]["kind"] == "monitor_artist"
    assert items[1]["title"] == "Approved Artist"
    assert items[2]["title"] == "Rejected Album"

    member_list = member_client.get("/api/approvals")
    assert member_list.status_code == 403

    missing_csrf = client.post(f"/api/approvals/{download_job_id}/approve")
    assert missing_csrf.status_code == 403
    member_approve = member_client.post(
        f"/api/approvals/{download_job_id}/approve", headers=member_headers
    )
    assert member_approve.status_code == 403

    approved = client.post(
        f"/api/approvals/{download_job_id}/approve", headers=headers
    )
    assert approved.status_code == 200, approved.text
    assert approved.json() == {"id": download_job_id}
    with app.state.session_factory() as db:
        job = db.get(Job, download_job_id)
        assert job is not None
        assert job.status == "queued"
        assert job.finished_at is None
        assert job.error is None
        assert job.claim_token is None

    approved_artist = client.post(
        f"/api/approvals/{artist_job_id}/approve", headers=headers
    )
    assert approved_artist.status_code == 200, approved_artist.text
    assert approved_artist.json() == {"id": artist_job_id}
    with app.state.session_factory() as db:
        artist = db.get(Artist, artist_id)
        assert artist is not None
        assert artist.monitored is True
        assert isinstance(artist.extra, dict)
        assert isinstance(artist.extra.get("monitored_at"), str)
        approval_job = db.get(Job, artist_job_id)
        assert approval_job is not None
        assert approval_job.status == "done"
        assert approval_job.progress == 100
        assert approval_job.finished_at is not None
        sync = db.scalar(
            select(Job).where(
                Job.kind == "discography_sync",
                Job.payload == {"artist_id": artist_id},
            )
        )
        assert sync is not None
        assert sync.status == "queued"
        assert sync.user_id == member_id
        assert sync.priority == PRIORITY["backfill"]

    rejected = client.post(
        f"/api/approvals/{reject_job_id}/reject", headers=headers
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json() == {"id": reject_job_id}
    with app.state.session_factory() as db:
        job = db.get(Job, reject_job_id)
        assert job is not None
        assert job.status == "rejected"
        assert job.finished_at is not None

    already_done = client.post(
        f"/api/approvals/{download_job_id}/approve", headers=headers
    )
    assert already_done.status_code == 409
    missing = client.post("/api/approvals/999999/approve", headers=headers)
    assert missing.status_code == 404
    invalid_action = client.post(
        f"/api/approvals/{download_job_id}/maybe", headers=headers
    )
    assert invalid_action.status_code == 422
    assert admin_id != member_id


def test_approvals_enforce_quota_and_keep_monitored_artist_monitored(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    _member_client, _member_csrf, member_id = _member_login(app, fake_provider)

    now = utcnow()
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.quota_artists_week = 1
        user.quota_gb_week = 1
        artist = Artist(
            name="Quota Artist",
            tidal_id="52001",
            monitored=False,
            owner_id=member_id,
            extra={},
        )
        db.add(artist)
        db.flush()
        artist_job = Job(
            kind="monitor_artist",
            user_id=member_id,
            status="pending_approval",
            priority=0,
            payload={"artist_id": artist.id},
            progress=0,
        )
        download_job = Job(
            kind="download",
            user_id=member_id,
            status="pending_approval",
            priority=0,
            payload={"tidal_id": "52011"},
            progress=0,
        )
        db.add_all([artist_job, download_job])
        db.add_all(
            [
                UsageLedger(
                    user_id=member_id,
                    kind="artist_activation",
                    amount=1,
                    artist_id=999,
                    created_at=now - timedelta(days=1),
                ),
                UsageLedger(
                    user_id=member_id,
                    kind="download_bytes",
                    amount=1024**3,
                    created_at=now - timedelta(days=1),
                ),
            ]
        )
        db.commit()
        artist_id = artist.id
        artist_job_id = artist_job.id
        download_job_id = download_job.id

    blocked_artist = client.post(
        f"/api/approvals/{artist_job_id}/approve", headers=headers
    )
    assert blocked_artist.status_code == 409, blocked_artist.text
    assert blocked_artist.json() == {"detail": "Member's weekly quota reached"}
    with app.state.session_factory() as db:
        job = db.get(Job, artist_job_id)
        assert job is not None
        assert job.status == "pending_approval"
        artist = db.get(Artist, artist_id)
        assert artist is not None
        assert artist.monitored is False

    blocked_download = client.post(
        f"/api/approvals/{download_job_id}/approve", headers=headers
    )
    assert blocked_download.status_code == 409, blocked_download.text
    assert blocked_download.json() == {"detail": "Member's weekly quota reached"}
    with app.state.session_factory() as db:
        job = db.get(Job, download_job_id)
        assert job is not None
        assert job.status == "pending_approval"

    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.quota_artists_week = None
        user.quota_gb_week = None
        monitored = Artist(
            name="Already Monitored",
            tidal_id="52002",
            monitored=True,
            owner_id=member_id,
            extra={"monitored_at": "keep-me"},
        )
        db.add(monitored)
        db.flush()
        pending = Job(
            kind="monitor_artist",
            user_id=member_id,
            status="pending_approval",
            priority=0,
            payload={"artist_id": monitored.id},
            progress=0,
        )
        db.add(pending)
        db.commit()
        monitored_id = monitored.id
        pending_id = pending.id

    approved = client.post(f"/api/approvals/{pending_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert approved.json() == {"id": pending_id}
    with app.state.session_factory() as db:
        artist = db.get(Artist, monitored_id)
        assert artist is not None
        assert artist.monitored is True
        job = db.get(Job, pending_id)
        assert job is not None
        assert job.status == "done"


def test_patch_user_admin_fields_list_and_validation(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    csrf, admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)

    admin_list = client.get("/api/users")
    assert admin_list.status_code == 200
    users = {user["id"]: user for user in admin_list.json()}
    assert users[admin_id]["needs_approval"] is False
    assert users[admin_id]["quota_artists_week"] is None
    assert users[admin_id]["quota_gb_week"] is None
    assert users[member_id]["needs_approval"] is False

    assert member_client.get("/api/users").status_code == 403
    member_patch = member_client.patch(
        f"/api/users/{member_id}",
        json={"needs_approval": True},
        headers=member_headers,
    )
    assert member_patch.status_code == 403
    assert (
        client.patch(
            f"/api/users/{member_id}", json={"needs_approval": True}
        ).status_code
        == 403
    )

    updated = client.patch(
        f"/api/users/{member_id}",
        json={
            "needs_approval": True,
            "quota_artists_week": 3,
            "quota_gb_week": 10,
        },
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    payload = updated.json()
    assert payload["id"] == member_id
    assert payload["role"] == "member"
    assert payload["needs_approval"] is True
    assert payload["quota_artists_week"] == 3
    assert payload["quota_gb_week"] == 10
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        assert user.needs_approval is True
        assert user.quota_artists_week == 3
        assert user.quota_gb_week == 10

    listed = client.get("/api/users").json()
    member_row = next(user for user in listed if user["id"] == member_id)
    assert member_row["needs_approval"] is True
    assert member_row["quota_artists_week"] == 3
    assert member_row["quota_gb_week"] == 10

    cleared = client.patch(
        f"/api/users/{member_id}",
        json={"quota_artists_week": None, "quota_gb_week": None},
        headers=headers,
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["quota_artists_week"] is None
    assert cleared.json()["quota_gb_week"] is None
    assert cleared.json()["needs_approval"] is True
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        assert user.quota_artists_week is None
        assert user.quota_gb_week is None
        assert user.needs_approval is True

    negative_artists = client.patch(
        f"/api/users/{member_id}",
        json={"quota_artists_week": -1},
        headers=headers,
    )
    assert negative_artists.status_code == 422
    negative_gb = client.patch(
        f"/api/users/{member_id}",
        json={"quota_gb_week": -5},
        headers=headers,
    )
    assert negative_gb.status_code == 422
    missing = client.patch(
        "/api/users/999999", json={"needs_approval": True}, headers=headers
    )
    assert missing.status_code == 404


def test_admin_endpoints_require_admin_and_auth(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    _admin_login(client)
    member_client, member_csrf, _ = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)
    anonymous = TestClient(app)

    get_paths = [
        "/api/settings",
        "/api/limits",
        "/api/schedules",
        "/api/approvals",
        "/api/users",
    ]
    for path in get_paths:
        assert anonymous.get(path).status_code == 401
        assert member_client.get(path).status_code == 403, path

    anonymous_headers = mutation_headers(get_csrf(anonymous))
    assert (
        anonymous.post(
            "/api/settings/notifications/test", headers=anonymous_headers
        ).status_code
        == 401
    )
    assert (
        member_client.post(
            "/api/settings/notifications/test", headers=member_headers
        ).status_code
        == 403
    )
    assert (
        member_client.patch(
            "/api/settings", json={"daily_tracks": 10}, headers=member_headers
        ).status_code
        == 403
    )
    assert (
        member_client.post(
            "/api/approvals/1/approve", headers=member_headers
        ).status_code
        == 403
    )
    assert (
        member_client.patch(
            "/api/users/1", json={"needs_approval": True}, headers=member_headers
        ).status_code
        == 403
    )

    assert anonymous.get("/api/settings").status_code == 401
    assert anonymous.get("/api/wanted").status_code == 401
    assert anonymous.get("/api/calendar?start=2026-01-01&end=2026-01-02").status_code == 401
    assert anonymous.get("/api/notifications").status_code == 401
    assert datetime.now(UTC).tzinfo is UTC
