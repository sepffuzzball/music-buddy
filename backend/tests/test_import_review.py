from __future__ import annotations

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
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from musicbuddy.api import import_review
from musicbuddy.core import recycle
from musicbuddy.core.security import utcnow
from musicbuddy.db.listening import Listen
from musicbuddy.db.music import Album, Artist, ReviewItem, Track
from musicbuddy.providers.plex import PlexAccount

ADMIN_MBID = "123e4567-e89b-12d3-a456-426614174000"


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


def _seed_track(
    app: Any,
    *,
    path: str = "Artist/Album/01 - Song.flac",
    title: str = "Song",
    confidence: float = 0.4,
    extra: dict[str, Any] | None = None,
    mbid: str | None = None,
) -> dict[str, int]:
    with app.state.session_factory() as db:
        artist = Artist(name="Artist", tidal_id=None, extra={})
        db.add(artist)
        db.flush()
        album = Album(artist_id=artist.id, title="Album", tidal_id=None, extra={})
        db.add(album)
        db.flush()
        track = Track(
            album_id=album.id,
            title=title,
            path=path,
            mbid=mbid,
            confidence=confidence,
            extra=dict(extra or {}),
        )
        db.add(track)
        db.commit()
        return {
            "artist": int(artist.id),
            "album": int(album.id),
            "track": int(track.id),
        }


def _write_audio(root: Path, relative: str, data: bytes = b"audio-bytes") -> Path:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def _recycle_files(root: Path) -> list[Path]:
    recycle_dir = root / ".recycle"
    if not recycle_dir.is_dir():
        return []
    return [
        entry
        for entry in recycle_dir.iterdir()
        if entry.name != ".lock" and not entry.name.endswith(".json")
    ]


def test_import_review_requires_admin_and_csrf(
    client: TestClient, app: Any, fake_provider: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    app.state.settings.library_path = str(library)
    ids = _seed_track(app)
    track_id = ids["track"]
    _write_audio(library, "Artist/Album/01 - Song.flac")

    assert client.get(f"/api/library/review/{track_id}/file").status_code == 401

    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    preview = client.get(f"/api/library/review/{track_id}/file")
    assert preview.status_code == 200, preview.text

    assert client.post(f"/api/library/review/{track_id}/ignore").status_code == 403
    assert client.post(
        f"/api/library/review/{track_id}/ignore", headers=headers
    ).status_code == 200

    other = _seed_track(app, path="Artist/Album/02 - Other.flac")
    other_id = other["track"]
    _write_audio(library, "Artist/Album/02 - Other.flac")
    preview_other = client.get(f"/api/library/review/{other_id}/file").json()
    assert client.post(
        f"/api/library/review/{other_id}/recycle",
        json=preview_other,
    ).status_code == 403
    assert client.patch(
        f"/api/library/review/{other_id}",
        json={"mbid": ADMIN_MBID},
    ).status_code == 403

    member_client, member_csrf, _member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)
    assert member_client.get(f"/api/library/review/{other_id}/file").status_code == 403
    assert member_client.post(
        f"/api/library/review/{other_id}/ignore", headers=member_headers
    ).status_code == 403
    assert member_client.post(
        f"/api/library/review/{other_id}/recycle",
        json=preview_other,
        headers=member_headers,
    ).status_code == 403
    assert member_client.patch(
        f"/api/library/review/{other_id}",
        json={"mbid": ADMIN_MBID},
        headers=member_headers,
    ).status_code == 403

    for response in (
        client.get("/api/library/review/999999/file"),
        client.post("/api/library/review/999999/ignore", headers=headers),
        client.post(
            "/api/library/review/999999/recycle",
            json={"path": "Artist/Album/01.flac", "version": "v"},
            headers=headers,
        ),
        client.patch(
            "/api/library/review/999999",
            json={"mbid": ADMIN_MBID},
            headers=headers,
        ),
    ):
        assert response.status_code == 404, response.text


def test_ignore_hides_track_and_persists_metadata(
    client: TestClient, app: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    app.state.settings.library_path = str(library)
    original_extra = {
        "metadata": {"TITLE": ["Old"]},
        "match_source": "name_duration",
        "needs_review": True,
        "mb_lookup": "deferred",
        "custom": {"keep": True},
    }
    ids = _seed_track(
        app,
        path="Artist/Album/01 - Song.flac",
        confidence=0.42,
        mbid="old-mbid",
        extra=original_extra,
    )
    track_id = ids["track"]
    source = _write_audio(library, "Artist/Album/01 - Song.flac")
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)

    before = client.get("/api/library").json()
    assert before["review_total"] == 1
    assert [item["id"] for item in before["review"]] == [track_id]

    ignored = client.post(f"/api/library/review/{track_id}/ignore", headers=headers)
    assert ignored.status_code == 200, ignored.text
    assert ignored.json() == {"id": track_id}

    after = client.get("/api/library").json()
    assert after["review_total"] == 0
    assert after["review"] == []
    assert source.is_file()

    with app.state.session_factory() as db:
        track = db.get(Track, track_id)
        assert track is not None
        assert track.id == track_id
        assert track.path == "Artist/Album/01 - Song.flac"
        assert track.mbid == "old-mbid"
        assert track.confidence == pytest.approx(0.42)
        assert track.extra == {
            "metadata": {"TITLE": ["Old"]},
            "match_source": "name_duration",
            "needs_review": False,
            "import_review": "ignored",
            "custom": {"keep": True},
        }

    assert (
        client.post(f"/api/library/review/{track_id}/ignore", headers=headers).status_code
        == 409
    )
    assert (
        client.patch(
            f"/api/library/review/{track_id}",
            json={"mbid": ADMIN_MBID},
            headers=headers,
        ).status_code
        == 409
    )
    assert client.get(f"/api/library/review/{track_id}/file").status_code == 409


def test_manual_match_updates_metadata_and_hides_track(
    client: TestClient, app: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    app.state.settings.library_path = str(library)
    ids = _seed_track(
        app,
        path="Artist/Album/01 - Song.flac",
        confidence=0.4,
        extra={
            "match_source": "name_duration",
            "needs_review": True,
            "mb_lookup": "deferred",
            "metadata": {"TITLE": ["Song"]},
        },
    )
    track_id = ids["track"]
    _write_audio(library, "Artist/Album/01 - Song.flac")
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)

    invalid = client.patch(
        f"/api/library/review/{track_id}",
        json={"mbid": "not-a-uuid"},
        headers=headers,
    )
    assert invalid.status_code == 422

    matched = client.patch(
        f"/api/library/review/{track_id}",
        json={"mbid": ADMIN_MBID},
        headers=headers,
    )
    assert matched.status_code == 200, matched.text
    assert matched.json() == {"id": track_id}
    with app.state.session_factory() as db:
        track = db.get(Track, track_id)
        assert track is not None
        assert track.mbid == ADMIN_MBID
        assert track.confidence == 1.0
        assert track.extra == {
            "match_source": "manual",
            "needs_review": False,
            "import_review": "matched",
            "metadata": {"TITLE": ["Song"]},
        }

    library_after = client.get("/api/library").json()
    assert library_after["review_total"] == 0
    assert library_after["review"] == []

    assert (
        client.patch(
            f"/api/library/review/{track_id}",
            json={"mbid": ADMIN_MBID},
            headers=headers,
        ).status_code
        == 409
    )
    assert (
        client.post(f"/api/library/review/{track_id}/ignore", headers=headers).status_code
        == 409
    )


def test_preview_file_returns_exact_path_version_and_no_store(
    client: TestClient, app: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    app.state.settings.library_path = str(library)
    ids = _seed_track(app, path="Artist/Album/01 - Song.flac")
    _write_audio(library, "Artist/Album/01 - Song.flac")
    _admin_login(client)

    response = client.get(f"/api/library/review/{ids['track']}/file")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert set(payload) == {"path", "version"}
    assert payload["path"] == "Artist/Album/01 - Song.flac"
    assert isinstance(payload["version"], str)
    assert len(payload["version"]) == 64

    again = client.get(f"/api/library/review/{ids['track']}/file").json()
    assert again == payload


@pytest.mark.parametrize(
    ("path", "setup"),
    [
        ("/absolute/01.flac", "file"),
        ("Artist/../outside.flac", "file"),
        ("Artist/.hidden/01.flac", "file"),
        ("Artist/Album/notes.txt", "file"),
        ("Artist/Album/dir.flac", "dir"),
        ("Artist/Album/link.flac", "symlink"),
        ("Artist/Album/linkdir/01.flac", "symlink_parent"),
    ],
)
def test_preview_and_recycle_reject_unsafe_or_non_audio_paths(
    client: TestClient,
    app: Any,
    tmp_path: Path,
    path: str,
    setup: str,
) -> None:
    library = tmp_path / "library"
    app.state.settings.library_path = str(library)
    library.mkdir(parents=True, exist_ok=True)
    if setup == "file":
        target = library / path.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"audio")
    elif setup == "dir":
        (library / path).mkdir(parents=True, exist_ok=True)
    elif setup == "symlink":
        target = library / "Artist" / "Album" / "real.flac"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"audio")
        (library / path).symlink_to(target)
    elif setup == "symlink_parent":
        outside = tmp_path / "outside"
        outside.mkdir(parents=True, exist_ok=True)
        (outside / "01.flac").write_bytes(b"audio")
        (library / "Artist" / "Album").mkdir(parents=True, exist_ok=True)
        (library / "Artist" / "Album" / "linkdir").symlink_to(
            outside, target_is_directory=True
        )
    ids = _seed_track(app, path=path)
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)

    preview = client.get(f"/api/library/review/{ids['track']}/file")
    assert preview.status_code == 409, preview.text

    recycled = client.post(
        f"/api/library/review/{ids['track']}/recycle",
        json={"path": path, "version": "x" * 64},
        headers=headers,
    )
    assert recycled.status_code == 409, recycled.text
    with app.state.session_factory() as db:
        assert db.get(Track, ids["track"]) is not None
    assert _recycle_files(library) == []


def test_recycle_rejects_missing_changed_and_stale_file_or_row(
    client: TestClient, app: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    app.state.settings.library_path = str(library)
    ids = _seed_track(app, path="Artist/Album/01 - Song.flac")
    track_id = ids["track"]
    source = _write_audio(library, "Artist/Album/01 - Song.flac")
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)

    preview = client.get(f"/api/library/review/{track_id}/file").json()
    wrong_path = client.post(
        f"/api/library/review/{track_id}/recycle",
        json={"path": "Artist/Album/02.flac", "version": preview["version"]},
        headers=headers,
    )
    assert wrong_path.status_code == 409
    assert source.is_file()

    wrong_version = client.post(
        f"/api/library/review/{track_id}/recycle",
        json={"path": preview["path"], "version": "0" * 64},
        headers=headers,
    )
    assert wrong_version.status_code == 409
    assert source.is_file()

    source.write_bytes(b"changed-bytes")
    changed = client.post(
        f"/api/library/review/{track_id}/recycle",
        json=preview,
        headers=headers,
    )
    assert changed.status_code == 409, changed.text
    assert source.read_bytes() == b"changed-bytes"
    with app.state.session_factory() as db:
        assert db.get(Track, track_id) is not None

    fresh_preview = client.get(f"/api/library/review/{track_id}/file").json()
    assert fresh_preview["version"] != preview["version"]
    with app.state.session_factory() as db:
        track = db.get(Track, track_id)
        assert track is not None
        track.title = "Renamed"
        db.commit()
    stale_row = client.post(
        f"/api/library/review/{track_id}/recycle",
        json=fresh_preview,
        headers=headers,
    )
    assert stale_row.status_code == 409

    source.unlink()
    missing = client.post(
        f"/api/library/review/{track_id}/recycle",
        json={"path": preview["path"], "version": "0" * 64},
        headers=headers,
    )
    assert missing.status_code == 409
    assert _recycle_files(library) == []


def test_recycle_moves_one_file_preserves_listens_and_closes_duplicates(
    client: TestClient, app: Any, tmp_path: Path
) -> None:
    library = tmp_path / "library"
    app.state.settings.library_path = str(library)
    ids = _seed_track(app, path="Artist/Album/01 - Song.flac")
    track_id = ids["track"]
    source = _write_audio(library, "Artist/Album/01 - Song.flac", b"audio-one")
    csrf, admin_id = _admin_login(client)
    headers = mutation_headers(csrf)

    with app.state.session_factory() as db:
        other = Track(
            album_id=ids["album"],
            title="Other",
            path="Artist/Album/02 - Other.flac",
            confidence=1.0,
            extra={},
        )
        db.add(other)
        db.flush()
        other_id = int(other.id)
        listen = Listen(
            listened_at=other.created_at,
            source="plex_webhook",
            client="plex",
            artist_name="Artist",
            track_name="Song",
            track_id=track_id,
            match_status="matched",
        )
        item = ReviewItem(
            kind="duplicate",
            status="open",
            candidates=[track_id, other_id],
            recommended_track_id=track_id,
            dedupe_key="dup:recycle",
        )
        db.add_all([listen, item])
        db.commit()
        listen_id = int(listen.id)
        item_id = int(item.id)

    preview = client.get(f"/api/library/review/{track_id}/file")
    assert preview.status_code == 200, preview.text
    preview_body = preview.json()
    recycled = client.post(
        f"/api/library/review/{track_id}/recycle",
        json=preview_body,
        headers=headers,
    )
    assert recycled.status_code == 200, recycled.text
    assert recycled.json() == {"id": track_id}
    assert not source.exists()
    moved = _recycle_files(library)
    assert len(moved) == 1
    assert moved[0].read_bytes() == b"audio-one"

    with app.state.session_factory() as db:
        assert db.get(Track, track_id) is None
        assert db.get(Track, other_id) is not None
        assert db.get(Album, ids["album"]) is not None
        assert db.get(Artist, ids["artist"]) is not None
        listen_row = db.get(Listen, listen_id)
        assert listen_row is not None
        assert listen_row.track_id is None
        assert listen_row.match_status == "matched"
        item_row = db.get(ReviewItem, item_id)
        assert item_row is not None
        assert item_row.status == "dismissed"
        assert item_row.resolved_by == admin_id
        assert item_row.resolved_at is not None
        assert item_row.candidates == [other_id]
        assert item_row.recommended_track_id == other_id

    assert (
        client.post(
            f"/api/library/review/{track_id}/recycle",
            json=preview_body,
            headers=headers,
        ).status_code
        == 404
    )


def test_recycle_replay_after_failed_commit_cleans_up_only(
    client: TestClient,
    app: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    app.state.settings.library_path = str(library)
    ids = _seed_track(app, path="Artist/Album/01 - Song.flac")
    track_id = ids["track"]
    source = _write_audio(library, "Artist/Album/01 - Song.flac", b"audio-one")
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    with app.state.session_factory() as db:
        listen = Listen(
            listened_at=utcnow(),
            source="plex_webhook",
            client="plex",
            artist_name="Artist",
            track_name="Song",
            track_id=track_id,
            match_status="matched",
        )
        db.add(listen)
        db.commit()
        listen_id = int(listen.id)

    preview = client.get(f"/api/library/review/{track_id}/file").json()
    original_commit = Session.commit
    failed = {"once": True}

    def flaky_commit(self: Session) -> None:
        if failed["once"] and not source.exists():
            failed["once"] = False
            raise RuntimeError("simulated commit failure")
        original_commit(self)

    monkeypatch.setattr(Session, "commit", flaky_commit)
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        client.post(
            f"/api/library/review/{track_id}/recycle",
            json=preview,
            headers=headers,
        )
    monkeypatch.setattr(Session, "commit", original_commit)

    with app.state.session_factory() as db:
        assert db.get(Track, track_id) is not None
    assert len(_recycle_files(library)) == 1
    assert not (library / "Artist/Album/01 - Song.flac").exists()

    recovery = client.get(f"/api/library/review/{track_id}/file")
    assert recovery.status_code == 200, recovery.text
    recovery_body = recovery.json()
    assert recovery_body["path"] == preview["path"]
    assert recovery_body["version"] != preview["version"]

    retried = client.post(
        f"/api/library/review/{track_id}/recycle",
        json=recovery_body,
        headers=headers,
    )
    assert retried.status_code == 200, retried.text
    assert retried.json() == {"id": track_id}
    assert len(_recycle_files(library)) == 1
    with app.state.session_factory() as db:
        assert db.get(Track, track_id) is None
        listen_row = db.get(Listen, listen_id)
        assert listen_row is not None
        assert listen_row.track_id is None


def test_recycle_locks_review_rows_before_album_and_track(
    client: TestClient,
    app: Any,
    tmp_path: Path,
    database_url: str,
) -> None:
    import psycopg

    library = tmp_path / "library"
    app.state.settings.library_path = str(library)
    ids = _seed_track(app, path="Artist/Album/01 - Song.flac")
    track_id = ids["track"]
    source = _write_audio(library, "Artist/Album/01 - Song.flac", b"audio-one")
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    with app.state.session_factory() as db:
        item = ReviewItem(
            kind="duplicate",
            status="open",
            candidates=[track_id],
            recommended_track_id=track_id,
            dedupe_key="dup:lock-order",
        )
        db.add(item)
        db.commit()
        item_id = int(item.id)
    preview = client.get(f"/api/library/review/{track_id}/file").json()

    holder = psycopg.connect(database_url)
    try:
        with holder.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM review_items WHERE id = %s FOR UPDATE", (item_id,)
            )
            assert cursor.fetchone() is not None

        def set_lock_timeout(connection: Any) -> None:
            connection.execute(text("SET LOCAL lock_timeout = '250ms'"))

        event.listen(app.state.engine, "begin", set_lock_timeout)
        try:
            with pytest.raises(OperationalError):
                client.post(
                    f"/api/library/review/{track_id}/recycle",
                    json=preview,
                    headers=headers,
                )
        finally:
            event.remove(app.state.engine, "begin", set_lock_timeout)

        assert source.is_file()
        assert _recycle_files(library) == []
        with app.state.session_factory() as db:
            assert db.get(Track, track_id) is not None
    finally:
        holder.rollback()
        holder.close()


def test_recycle_replay_after_background_row_update_uses_stable_op_id(
    client: TestClient,
    app: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    app.state.settings.library_path = str(library)
    ids = _seed_track(app, path="Artist/Album/01 - Song.flac")
    track_id = ids["track"]
    source = _write_audio(library, "Artist/Album/01 - Song.flac", b"audio-one")
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    preview = client.get(f"/api/library/review/{track_id}/file").json()
    with app.state.session_factory() as db:
        track = db.get(Track, track_id)
        assert track is not None
        op_id_before = import_review.op_id_for_track(track)

    original_commit = Session.commit
    failed = {"once": True}

    def flaky_commit(self: Session) -> None:
        if failed["once"] and not source.exists():
            failed["once"] = False
            raise RuntimeError("simulated commit failure")
        original_commit(self)

    monkeypatch.setattr(Session, "commit", flaky_commit)
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        client.post(
            f"/api/library/review/{track_id}/recycle",
            json=preview,
            headers=headers,
        )
    monkeypatch.setattr(Session, "commit", original_commit)

    assert not source.exists()
    assert len(_recycle_files(library)) == 1
    with app.state.session_factory() as db:
        track = db.get(Track, track_id)
        assert track is not None
        extra = dict(track.extra or {})
        extra["background_note"] = "updated"
        track.extra = extra
        track.title = "Background Rename"
        db.commit()
    with app.state.session_factory() as db:
        track = db.get(Track, track_id)
        assert track is not None
        assert import_review.op_id_for_track(track) == op_id_before
        assert recycle.find(library, op_id_before) is not None

    recovery = client.get(f"/api/library/review/{track_id}/file")
    assert recovery.status_code == 200, recovery.text
    recovery_body = recovery.json()
    assert recovery_body["version"] != preview["version"]
    retried = client.post(
        f"/api/library/review/{track_id}/recycle",
        json=recovery_body,
        headers=headers,
    )
    assert retried.status_code == 200, retried.text
    assert retried.json() == {"id": track_id}
    assert len(_recycle_files(library)) == 1
    with app.state.session_factory() as db:
        assert db.get(Track, track_id) is None


def test_recycle_maps_post_rename_conflict_to_409_and_keeps_track(
    client: TestClient,
    app: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    app.state.settings.library_path = str(library)
    ids = _seed_track(app, path="Artist/Album/01 - Song.flac")
    track_id = ids["track"]
    source = _write_audio(library, "Artist/Album/01 - Song.flac", b"old-audio")
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    preview = client.get(f"/api/library/review/{track_id}/file").json()
    original_rename = recycle._rename_data

    def swap_then_rename(
        parent_fd: int, name: str, recycle_fd: int, dest_name: str
    ) -> None:
        source.unlink()
        source.write_bytes(b"replacement-audio")
        original_rename(parent_fd, name, recycle_fd, dest_name)

    monkeypatch.setattr(recycle, "_rename_data", swap_then_rename)
    response = client.post(
        f"/api/library/review/{track_id}/recycle",
        json=preview,
        headers=headers,
    )
    assert response.status_code == 409, response.text
    assert source.read_bytes() == b"replacement-audio"
    assert _recycle_files(library) == []
    with app.state.session_factory() as db:
        assert db.get(Track, track_id) is not None


def test_recycle_replay_refuses_when_original_reappears(
    client: TestClient,
    app: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = tmp_path / "library"
    app.state.settings.library_path = str(library)
    ids = _seed_track(app, path="Artist/Album/01 - Song.flac")
    track_id = ids["track"]
    source = _write_audio(library, "Artist/Album/01 - Song.flac", b"audio-one")
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    preview = client.get(f"/api/library/review/{track_id}/file").json()
    # Derive the recovery version from a simulated failed commit below.
    original_commit = Session.commit
    failed = {"once": True}

    def flaky_commit(self: Session) -> None:
        if failed["once"] and not source.exists():
            failed["once"] = False
            raise RuntimeError("simulated commit failure")
        original_commit(self)

    monkeypatch.setattr(Session, "commit", flaky_commit)
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        client.post(
            f"/api/library/review/{track_id}/recycle",
            json=preview,
            headers=headers,
        )
    monkeypatch.setattr(Session, "commit", original_commit)

    recovery = client.get(f"/api/library/review/{track_id}/file").json()
    source.write_bytes(b"replacement")

    preview_after = client.get(f"/api/library/review/{track_id}/file")
    assert preview_after.status_code == 409, preview_after.text
    retried = client.post(
        f"/api/library/review/{track_id}/recycle",
        json=recovery,
        headers=headers,
    )
    assert retried.status_code == 409, retried.text
    with app.state.session_factory() as db:
        assert db.get(Track, track_id) is not None
    assert source.read_bytes() == b"replacement"
    assert len(_recycle_files(library)) == 1
