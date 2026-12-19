"""Tests for Plex webhook and ListenBrainz-compatible ingest endpoints."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from conftest import (
    bootstrap_login,
    complete_plex_callback,
    get_csrf,
    mutation_headers,
    start_plex,
)
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from musicbuddy.api import ingest as ingest_api
from musicbuddy.core.security import hash_token
from musicbuddy.db.listening import (
    Listen,
    ListenObservation,
    NowPlaying,
    PlexAccount,
    RelayOutbox,
)
from musicbuddy.db.models import User
from musicbuddy.db.music import Link, Notification
from musicbuddy.main import create_app
from musicbuddy.providers.plex import PlexAccount as PlexProviderAccount

PLEX_METADATA: dict[str, Any] = {
    "type": "track",
    "ratingKey": "1001",
    "title": "Track",
    "parentTitle": "Album",
    "grandparentTitle": "Artist",
    "duration": 200_000,
    "Guid": [{"id": "mbid://recording-1"}, {"id": "isrc://ISRC-1"}],
}


def _webhook_payload(
    event: str,
    *,
    account_id: int = 1,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "event": event,
        "Account": {"id": account_id, "title": "Listener"},
        "Player": {"uuid": "player-1", "title": "Plexamp", "local": True},
        "Metadata": PLEX_METADATA if metadata is None else metadata,
    }


def _post_webhook(
    client: TestClient,
    secret: str,
    payload: dict[str, Any],
    *,
    extra_files: dict[str, Any] | None = None,
) -> Any:
    files: dict[str, Any] = {
        "payload": (None, json.dumps(payload), "application/json"),
    }
    if extra_files:
        files.update(extra_files)
    return client.post(f"/hooks/plex/{secret}", files=files)


def _set_webhook_secret(app: Any, secret: str) -> None:
    with app.state.session_factory() as db:
        db.add(
            Link(
                key="plex_webhook",
                user_id=None,
                secret=hash_token(secret),
                extra={},
            )
        )
        db.commit()


def _make_user(app: Any, name: str = "Listener") -> int:
    with app.state.session_factory() as db:
        user = User(
            name=name,
            role="member",
            theme="system",
            auth_source="bootstrap",
            username=f"user-{name.lower()}",
        )
        db.add(user)
        db.commit()
        return int(user.id)


def _make_lb_token(app: Any, name: str = "Listener") -> tuple[int, str]:
    user_id = _make_user(app, name)
    token = f"lb-token-{name.lower()}"
    with app.state.session_factory() as db:
        db.add(
            Link(
                key=f"lb_ingest:{user_id}",
                user_id=user_id,
                secret=hash_token(token),
                extra={},
            )
        )
        db.commit()
    return user_id, token


def _listen(
    *,
    listened_at: int = 1_700_000_000,
    artist: str = "Artist",
    track: str = "Track",
    release: str = "Album",
    additional: dict[str, Any] | None = None,
    mbid_mapping: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "listened_at": listened_at,
        "track_metadata": {
            "artist_name": artist,
            "track_name": track,
            "release_name": release,
            "additional_info": additional or {},
        },
    }
    if mbid_mapping is not None:
        item["mbid_mapping"] = mbid_mapping
    return item


def _admin_login(client: TestClient) -> str:
    response = bootstrap_login(client)
    assert response.status_code == 200, response.text
    return str(response.json()["csrf"])


def _member_client(app: Any, fake_provider: Any) -> tuple[TestClient, str, int]:
    member_client = TestClient(app)
    _, auth = start_plex(member_client)
    callback = complete_plex_callback(
        member_client,
        fake_provider,
        auth,
        PlexProviderAccount(id=222, username="Member"),
    )
    assert callback.status_code == 302
    session = member_client.get("/api/session").json()
    csrf = get_csrf(member_client)
    return member_client, csrf, int(session["user"]["id"])


def _lb_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Token {token}"}


def test_webhook_bad_secret_returns_404(client: TestClient, app: Any) -> None:
    _set_webhook_secret(app, "good-secret")
    response = _post_webhook(client, "wrong-secret", _webhook_payload("media.stop"))
    assert response.status_code == 404
    with app.state.session_factory() as db:
        assert db.scalar(select(func.count(Listen.id))) == 0


def test_webhook_oversize_body_returns_413(client: TestClient, app: Any) -> None:
    _set_webhook_secret(app, "secret")
    response = _post_webhook(
        client,
        "secret",
        _webhook_payload("media.stop"),
        extra_files={"thumb": ("thumb.jpg", b"x" * (1024 * 1024), "image/jpeg")},
    )
    assert response.status_code == 413


def test_webhook_allows_thirty_events_in_rapid_succession(
    client: TestClient, app: Any
) -> None:
    _set_webhook_secret(app, "hook-secret")
    for _ in range(30):
        response = _post_webhook(
            client, "hook-secret", _webhook_payload("media.play")
        )
        assert response.status_code == 200, response.text


def test_webhook_multipart_scrobble_records_listen(
    client: TestClient, app: Any
) -> None:
    _set_webhook_secret(app, "hook-secret")
    with app.state.session_factory() as db:
        user = User(
            name="Listener",
            role="member",
            theme="system",
            auth_source="bootstrap",
            username="listener",
        )
        db.add(user)
        db.flush()
        db.add(
            PlexAccount(
                server_account_id=1,
                name="Listener",
                user_id=user.id,
            )
        )
        db.commit()
        user_id = int(user.id)

    response = _post_webhook(
        client, "hook-secret", _webhook_payload("media.scrobble")
    )
    assert response.status_code == 200, response.text
    assert response.json() == {}
    with app.state.session_factory() as db:
        listens = db.scalars(select(Listen)).all()
        assert len(listens) == 1
        listen = listens[0]
        assert listen.user_id == user_id
        assert listen.source == "plex_webhook"
        assert listen.client == "plexamp"
        assert listen.artist_name == "Artist"
        assert listen.track_name == "Track"
        assert listen.recording_mbid == "recording-1"
        assert listen.plex_rating_key == "1001"


def test_webhook_unknown_event_returns_200(
    client: TestClient, app: Any
) -> None:
    _set_webhook_secret(app, "hook-secret")
    response = _post_webhook(
        client, "hook-secret", _webhook_payload("media.unknown")
    )
    assert response.status_code == 200
    assert response.json() == {}
    with app.state.session_factory() as db:
        assert db.scalar(select(func.count(Listen.id))) == 0


def test_webhook_account_zero_is_ignored_and_notifies(
    client: TestClient, app: Any
) -> None:
    _set_webhook_secret(app, "hook-secret")
    response = _post_webhook(
        client,
        "hook-secret",
        _webhook_payload("media.play", account_id=0),
    )
    assert response.status_code == 200, response.text
    with app.state.session_factory() as db:
        assert db.scalar(select(func.count(Listen.id))) == 0
        assert db.scalar(select(func.count(PlexAccount.id))) == 0
        notifications = db.scalars(select(Notification)).all()
        assert len(notifications) == 1
        assert notifications[0].kind == "plex_account_zero"


def test_webhook_rejects_non_canonical_paths(
    client: TestClient, app: Any
) -> None:
    _set_webhook_secret(app, "hook-secret")
    for path in (
        "/hooks/plex//hook-secret",
        "/hooks/plex/./hook-secret",
        "/hooks/plex/%2fhook-secret",
        "/hooks/plex/../plex/hook-secret",
    ):
        response = client.post(path)
        assert response.status_code == 400, path


def test_spa_does_not_serve_ingest_paths(
    settings_factory: Any, fake_provider: Any, tmp_path: Path
) -> None:
    static_dir = tmp_path / "dist"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html>spa</html>")
    app = create_app(
        settings_factory(static_dir=str(static_dir)),
        plex_provider=fake_provider,
    )
    with TestClient(app) as spa_client:
        fallback = spa_client.get("/some/spa/route")
        assert fallback.status_code == 200
        assert fallback.text == "<html>spa</html>"
        for path in (
            "/1/not-a-route",
            "/hooks/not-a-route",
            "/auth/lastfm/callback",
        ):
            response = spa_client.get(path)
            assert response.status_code in {401, 404, 405}, path
            assert response.headers.get("content-type", "").split(";")[0] != "text/html"
            assert response.text != "<html>spa</html>"


def test_lb_validate_token_valid_and_invalid(
    client: TestClient, app: Any
) -> None:
    _, token = _make_lb_token(app, "Alice")

    valid = client.get("/1/validate-token", headers=_lb_headers(token))
    assert valid.status_code == 200
    assert valid.json() == {
        "code": 200,
        "message": "Token valid.",
        "valid": True,
        "user_name": "Alice",
    }

    query_valid = client.get(f"/1/validate-token?token={token}")
    assert query_valid.status_code == 200
    assert query_valid.json()["valid"] is True

    invalid = client.get("/1/validate-token", headers=_lb_headers("nope"))
    assert invalid.status_code == 200
    assert invalid.json() == {
        "code": 200,
        "message": "Token invalid.",
        "valid": False,
    }

    missing = client.get("/1/validate-token")
    assert missing.status_code == 200
    assert missing.json()["valid"] is False


def test_lb_submit_single_records_listen(
    client: TestClient, app: Any
) -> None:
    user_id, token = _make_lb_token(app, "Alice")
    listened_epoch = 1_700_000_000
    listen = _listen(
        listened_at=listened_epoch,
        additional={
            "media_player": "Music Assistant",
            "duration_ms": 200_000,
            "duration_played": 120,
            "recording_mbid": "rec-1",
            "release_mbid": "rel-1",
            "artist_mbids": ["art-1", "art-2"],
            "isrc": "ISRC1",
            "tracknumber": 4,
        },
    )
    response = client.post(
        "/1/submit-listens",
        json={"listen_type": "single", "payload": [listen]},
        headers=_lb_headers(token),
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "ok"}

    with app.state.session_factory() as db:
        rows = db.scalars(select(Listen)).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.user_id == user_id
        assert row.source == "listenbrainz"
        assert row.client == "music_assistant"
        assert row.listened_at == datetime.fromtimestamp(listened_epoch, tz=UTC)
        assert row.artist_name == "Artist"
        assert row.track_name == "Track"
        assert row.release_name == "Album"
        assert row.duration_ms == 200_000
        assert row.played_ms == 120_000
        assert row.recording_mbid == "rec-1"
        assert row.release_mbid == "rel-1"
        assert row.artist_mbids == ["art-1", "art-2"]
        assert row.isrc == "ISRC1"
        assert row.extra["tracknumber"] == 4


def test_lb_submit_import_and_mbid_mapping_fallback(
    client: TestClient, app: Any
) -> None:
    user_id, token = _make_lb_token(app, "Alice")
    with app.state.session_factory() as db:
        for target in ("lastfm", "listenbrainz"):
            db.add(
                Link(
                    key=f"relay:{target}:{user_id}",
                    user_id=user_id,
                    secret="encrypted",
                    extra={"username": "Alice"},
                )
            )
        db.commit()
    first = _listen(
        listened_at=1_700_000_100,
        artist="Artist One",
        track="Track One",
        additional={"duration": 180},
    )
    second = _listen(
        listened_at=1_700_000_200,
        artist="Artist Two",
        track="Track Two",
        mbid_mapping={
            "recording_mbid": "rec-2",
            "release_mbid": "rel-2",
            "artist_mbids": ["art-2"],
            "isrc": "ISRC2",
        },
    )
    response = client.post(
        "/1/submit-listens",
        json={"listen_type": "import", "payload": [first, second]},
        headers=_lb_headers(token),
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "ok"}

    with app.state.session_factory() as db:
        rows = db.scalars(select(Listen).order_by(Listen.listened_at)).all()
        assert len(rows) == 2
        assert all(row.user_id == user_id for row in rows)
        assert all(row.source == "import_listenbrainz" for row in rows)
        assert all(row.extra["via"] == "api" for row in rows)
        assert rows[0].duration_ms == 180_000
        assert rows[0].client == "other"
        assert rows[1].recording_mbid == "rec-2"
        assert rows[1].release_mbid == "rel-2"
        assert rows[1].artist_mbids == ["art-2"]
        assert rows[1].isrc == "ISRC2"
        assert db.scalar(select(func.count(RelayOutbox.id))) == 0
        observations = db.scalars(
            select(ListenObservation).order_by(ListenObservation.event_key)
        ).all()
        assert {obs.event_key for obs in observations} == {
            f"lb:{user_id}:1700000100:"
            + hashlib.sha256(b"artist one|track one").hexdigest()[:32],
            f"lb:{user_id}:1700000200:"
            + hashlib.sha256(b"artist two|track two").hexdigest()[:32],
        }


def test_lb_single_retry_is_idempotent(client: TestClient, app: Any) -> None:
    user_id, token = _make_lb_token(app, "Alice")
    listen = _listen(listened_at=1_700_000_000, artist="Artist!", track="Track")
    payload = {"listen_type": "single", "payload": [listen]}
    for _ in range(2):
        response = client.post(
            "/1/submit-listens", json=payload, headers=_lb_headers(token)
        )
        assert response.status_code == 200, response.text
    with app.state.session_factory() as db:
        rows = db.scalars(select(Listen)).all()
        assert len(rows) == 1
        assert rows[0].source == "listenbrainz"
        assert rows[0].extra.get("via") is None
        observations = db.scalars(select(ListenObservation)).all()
        assert len(observations) == 1
        expected_hash = hashlib.sha256(b"artist|track").hexdigest()[:32]
        assert (
            observations[0].event_key
            == f"lb:{user_id}:1700000000:{expected_hash}"
        )
        assert len(observations[0].event_key) <= 300


def test_lb_music_assistant_client_detection(
    client: TestClient, app: Any
) -> None:
    _, token = _make_lb_token(app, "Selector")
    listens = [
        _listen(
            listened_at=1_700_000_300,
            artist="A1",
            track="T1",
            additional={"media_player": "Music Assistant"},
        ),
        _listen(
            listened_at=1_700_000_400,
            artist="A2",
            track="T2",
            additional={"submission_client": "music-assistant"},
        ),
        _listen(
            listened_at=1_700_000_500,
            artist="A3",
            track="T3",
            additional={"listening_from": "MUSIC ASSISTANT"},
        ),
        _listen(
            listened_at=1_700_000_600,
            artist="A4",
            track="T4",
            additional={"submission_client": "Some Other Client"},
        ),
    ]
    response = client.post(
        "/1/submit-listens",
        json={"listen_type": "import", "payload": listens},
        headers=_lb_headers(token),
    )
    assert response.status_code == 200, response.text
    with app.state.session_factory() as db:
        rows = db.scalars(select(Listen).order_by(Listen.listened_at)).all()
        assert [row.client for row in rows] == [
            "music_assistant",
            "music_assistant",
            "music_assistant",
            "other",
        ]


def test_lb_playing_now_upserts_now_playing(
    client: TestClient, app: Any
) -> None:
    user_id, token = _make_lb_token(app, "Alice")
    playing = {
        "track_metadata": {
            "artist_name": "Artist",
            "track_name": "Track",
            "release_name": "Album",
            "additional_info": {
                "submission_client": "MyClient",
                "media_player": "Music Assistant",
                "duration_ms": 210_000,
            },
        }
    }
    response = client.post(
        "/1/submit-listens",
        json={"listen_type": "playing_now", "payload": [playing]},
        headers=_lb_headers(token),
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "ok"}
    with app.state.session_factory() as db:
        rows = db.scalars(select(NowPlaying)).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.user_id == user_id
        assert row.source == "listenbrainz"
        assert row.player_key == f"lb:{user_id}:MyClient"
        assert row.state == "playing"
        assert row.artist == "Artist"
        assert row.track == "Track"
        assert row.duration_ms == 210_000
        assert db.scalar(select(func.count(Listen.id))) == 0

    updated = {
        "track_metadata": {
            "artist_name": "Artist",
            "track_name": "Second Track",
            "additional_info": {"submission_client": "MyClient"},
        }
    }
    second = client.post(
        "/1/submit-listens",
        json={"listen_type": "playing_now", "payload": [updated]},
        headers=_lb_headers(token),
    )
    assert second.status_code == 200, second.text
    with app.state.session_factory() as db:
        rows = db.scalars(select(NowPlaying)).all()
        assert len(rows) == 1
        assert rows[0].track == "Second Track"

    no_client = {
        "track_metadata": {
            "artist_name": "Artist",
            "track_name": "Third Track",
        }
    }
    third = client.post(
        "/1/submit-listens",
        json={"listen_type": "playing_now", "payload": [no_client]},
        headers=_lb_headers(token),
    )
    assert third.status_code == 200, third.text
    with app.state.session_factory() as db:
        keys = set(db.scalars(select(NowPlaying.player_key)).all())
        assert keys == {f"lb:{user_id}:MyClient", f"lb:{user_id}:client"}


def test_lb_submit_limits_and_errors(
    client: TestClient, app: Any
) -> None:
    _, token = _make_lb_token(app, "Alice")
    headers = _lb_headers(token)

    bad_token = client.post(
        "/1/submit-listens",
        json={"listen_type": "single", "payload": [_listen()]},
        headers=_lb_headers("wrong"),
    )
    assert bad_token.status_code == 401
    assert bad_token.json()["code"] == 401

    missing_token = client.post(
        "/1/submit-listens",
        json={"listen_type": "single", "payload": [_listen()]},
    )
    assert missing_token.status_code == 401

    too_many = client.post(
        "/1/submit-listens",
        json={"listen_type": "import", "payload": [{}] * 1001},
        headers=headers,
    )
    assert too_many.status_code == 400
    assert too_many.json()["code"] == 400

    single_two = client.post(
        "/1/submit-listens",
        json={"listen_type": "single", "payload": [_listen(), _listen()]},
        headers=headers,
    )
    assert single_two.status_code == 400

    playing_two = client.post(
        "/1/submit-listens",
        json={
            "listen_type": "playing_now",
            "payload": [
                {"track_metadata": {"artist_name": "A", "track_name": "T"}},
                {"track_metadata": {"artist_name": "A", "track_name": "T2"}},
            ],
        },
        headers=headers,
    )
    assert playing_two.status_code == 400

    playing_with_time = client.post(
        "/1/submit-listens",
        json={
            "listen_type": "playing_now",
            "payload": [
                {
                    "listened_at": 1_700_000_000,
                    "track_metadata": {
                        "artist_name": "A",
                        "track_name": "T",
                    },
                }
            ],
        },
        headers=headers,
    )
    assert playing_with_time.status_code == 400

    large_listen = _listen(
        additional={"padding": "x" * 11_000},
    )
    too_large_listen = client.post(
        "/1/submit-listens",
        json={"listen_type": "single", "payload": [large_listen]},
        headers=headers,
    )
    assert too_large_listen.status_code == 400

    huge_body = b'{"listen_type":"single","payload":[' + b'"' + b"x" * 10_240_000 + b'"}'
    too_large_body = client.post(
        "/1/submit-listens",
        content=huge_body,
        headers={**headers, "Content-Type": "application/json"},
    )
    assert too_large_body.status_code == 400
    assert too_large_body.json()["code"] == 400

    malformed = client.post(
        "/1/submit-listens",
        content=b"not-json",
        headers={**headers, "Content-Type": "application/json"},
    )
    assert malformed.status_code == 400


def test_lb_failed_auth_rate_limit(client: TestClient, app: Any) -> None:
    _, token = _make_lb_token(app, "Alice")
    for _ in range(20):
        response = client.post(
            "/1/submit-listens",
            json={"listen_type": "single", "payload": [_listen()]},
            headers=_lb_headers("wrong-token"),
        )
        assert response.status_code == 401, response.text
    limited = client.post(
        "/1/submit-listens",
        json={"listen_type": "single", "payload": [_listen()]},
        headers=_lb_headers("wrong-token"),
    )
    assert limited.status_code == 429
    assert limited.json()["code"] == 429
    assert "error" in limited.json()
    assert limited.headers.get("retry-after")
    assert "wrong-token" not in limited.text
    # The failed-auth bucket is checked before token lookup, so even a valid
    # token from the same client is blocked for the rest of the window.
    blocked_valid = client.post(
        "/1/submit-listens",
        json={"listen_type": "single", "payload": [_listen()]},
        headers=_lb_headers(token),
    )
    assert blocked_valid.status_code == 429
    assert blocked_valid.json()["code"] == 429


def test_lb_failed_auth_admission_is_atomic(
    client: TestClient, app: Any, monkeypatch: Any
) -> None:
    _make_lb_token(app, "Alice")
    original = ingest_api._lb_user
    lookup_lock = threading.Lock()
    lookups = 0

    def counting_lb_user(db: Any, token: str | None) -> Any:
        nonlocal lookups
        with lookup_lock:
            lookups += 1
        time.sleep(0.02)
        return original(db, token)

    monkeypatch.setattr(ingest_api, "_lb_user", counting_lb_user)
    results: list[int] = []
    results_lock = threading.Lock()

    def run_wave(size: int) -> None:
        barrier = threading.Barrier(size)

        def send() -> None:
            thread_client = TestClient(app)
            try:
                barrier.wait(timeout=10)
                response = thread_client.post(
                    "/1/submit-listens",
                    json={"listen_type": "single", "payload": [_listen()]},
                    headers=_lb_headers("wrong-token"),
                )
            finally:
                thread_client.close()
            with results_lock:
                results.append(response.status_code)

        threads = [threading.Thread(target=send) for _ in range(size)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert not any(thread.is_alive() for thread in threads)

    # Two waves of 15 stay within the default SQLAlchemy pool size.
    run_wave(15)
    run_wave(15)
    assert lookups <= 20
    assert results.count(401) == 20
    assert results.count(429) == 10
    assert results.count(401) + results.count(429) == 30


def test_lb_validate_token_rate_limit(client: TestClient, app: Any) -> None:
    _, token = _make_lb_token(app, "Alice")
    for _ in range(60):
        response = client.get("/1/validate-token", headers=_lb_headers(token))
        assert response.status_code == 200, response.text
        assert response.json()["valid"] is True
    limited = client.get("/1/validate-token", headers=_lb_headers(token))
    assert limited.status_code == 429
    assert limited.json()["code"] == 429
    assert limited.headers.get("retry-after")
    assert token not in limited.text


def test_lb_submit_listens_rate_limit(client: TestClient, app: Any) -> None:
    _, token = _make_lb_token(app, "Alice")
    headers = {**_lb_headers(token), "Content-Type": "application/json"}
    for _ in range(300):
        response = client.post(
            "/1/submit-listens", content=b"not-json", headers=headers
        )
        assert response.status_code == 400, response.text
    limited = client.post("/1/submit-listens", content=b"not-json", headers=headers)
    assert limited.status_code == 429
    assert limited.json()["code"] == 429
    assert limited.headers.get("retry-after")
    assert token not in limited.text


def test_personal_listen_token_create_and_rotate(
    client: TestClient, app: Any
) -> None:
    csrf = _admin_login(client)
    headers = mutation_headers(csrf)

    initial = client.get("/api/me/listen-token")
    assert initial.status_code == 200, initial.text
    assert initial.json() == {
        "exists": False,
        "submit_url": "http://127.0.0.1",
    }
    assert initial.headers["cache-control"] == "no-store"

    no_csrf = client.post("/api/me/listen-token")
    assert no_csrf.status_code == 403

    created = client.post("/api/me/listen-token", headers=headers)
    assert created.status_code == 200, created.text
    assert created.headers["cache-control"] == "no-store"
    created_body = created.json()
    assert set(created_body) == {"token", "submit_url"}
    assert created_body["submit_url"] == "http://127.0.0.1"
    old_token = created_body["token"]

    after_create = client.get("/api/me/listen-token")
    assert after_create.status_code == 200
    assert after_create.headers["cache-control"] == "no-store"
    assert after_create.json() == {
        "exists": True,
        "submit_url": "http://127.0.0.1",
    }
    assert old_token not in after_create.text

    with app.state.session_factory() as db:
        links = db.scalars(select(Link).where(Link.key.like("lb_ingest:%"))).all()
        assert len(links) == 1
        assert links[0].key == f"lb_ingest:{links[0].user_id}"
        assert links[0].secret == hash_token(old_token)
        assert links[0].secret != old_token

    old_valid = client.get("/1/validate-token", headers=_lb_headers(old_token))
    assert old_valid.json()["valid"] is True

    rotated = client.post("/api/me/listen-token", headers=headers)
    assert rotated.status_code == 200, rotated.text
    assert rotated.headers["cache-control"] == "no-store"
    new_token = rotated.json()["token"]
    assert new_token != old_token

    old_after = client.get("/1/validate-token", headers=_lb_headers(old_token))
    assert old_after.json()["valid"] is False
    new_after = client.get("/1/validate-token", headers=_lb_headers(new_token))
    assert new_after.json()["valid"] is True


def test_admin_plex_webhook_endpoints(
    client: TestClient, app: Any
) -> None:
    csrf = _admin_login(client)
    headers = mutation_headers(csrf)

    initial = client.get("/api/admin/plex-webhook")
    assert initial.status_code == 200, initial.text
    assert initial.json() == {
        "exists": False,
        "account_zero_warning": False,
    }
    assert initial.headers["cache-control"] == "no-store"

    no_csrf = client.post("/api/admin/plex-webhook/rotate")
    assert no_csrf.status_code == 403

    rotated = client.post("/api/admin/plex-webhook/rotate", headers=headers)
    assert rotated.status_code == 200, rotated.text
    assert rotated.headers["cache-control"] == "no-store"
    url = rotated.json()["url"]
    prefix = "http://127.0.0.1/hooks/plex/"
    assert url.startswith(prefix)
    secret = url[len(prefix) :]
    assert secret

    with app.state.session_factory() as db:
        link = db.scalar(select(Link).where(Link.key == "plex_webhook"))
        assert link is not None
        assert link.secret == hash_token(secret)

    after_rotate = client.get("/api/admin/plex-webhook")
    assert after_rotate.json() == {
        "exists": True,
        "account_zero_warning": False,
    }

    hook = _post_webhook(
        client, secret, _webhook_payload("media.play", account_id=0)
    )
    assert hook.status_code == 200, hook.text
    warning = client.get("/api/admin/plex-webhook")
    assert warning.json() == {
        "exists": True,
        "account_zero_warning": True,
    }

    with app.state.session_factory() as db:
        notification = db.scalar(select(Notification))
        assert notification is not None
        notification.delivered_at = datetime.now(UTC)
        notification.created_at = datetime.now(UTC) - timedelta(days=30)
        db.commit()
    old = client.get("/api/admin/plex-webhook")
    assert old.json()["account_zero_warning"] is False

    new_rotate = client.post("/api/admin/plex-webhook/rotate", headers=headers)
    assert new_rotate.status_code == 200
    new_secret = new_rotate.json()["url"][len(prefix) :]
    assert new_secret != secret
    old_url_hook = _post_webhook(client, secret, _webhook_payload("media.stop"))
    assert old_url_hook.status_code == 404


def test_admin_endpoints_forbid_members(
    app: Any, fake_provider: Any
) -> None:
    member_client, member_csrf, _ = _member_client(app, fake_provider)
    headers = mutation_headers(member_csrf)
    assert member_client.get("/api/admin/plex-webhook").status_code == 403
    assert (
        member_client.post("/api/admin/plex-webhook/rotate", headers=headers).status_code
        == 403
    )
    assert member_client.get("/api/admin/plex-accounts").status_code == 403
    assert (
        member_client.patch(
            "/api/admin/plex-accounts/1",
            json={"user_id": None},
            headers=headers,
        ).status_code
        == 403
    )
    assert member_client.get("/api/me/listen-token").status_code == 200
