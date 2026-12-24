from __future__ import annotations

from datetime import timedelta
from typing import Any

from conftest import (
    bootstrap_login,
    complete_plex_callback,
    mutation_headers,
    start_plex,
)
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text

from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.db.models import User
from musicbuddy.db.music import Album, Artist, Job
from musicbuddy.providers.plex import PlexAccount
from musicbuddy.providers.tidal import FakeSourceProvider, TidalProviderError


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


def _install_provider(app: Any, artists: dict[str, str]) -> None:
    rows = [{"id": tidal_id, "name": name} for tidal_id, name in artists.items()]
    app.state.tidal_source_factory = lambda db, settings: FakeSourceProvider(
        artists=rows
    )


def test_add_artist_uses_provider_name_and_applies_policy_on_create(
    client: TestClient, app: Any
) -> None:
    csrf, admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    _install_provider(app, {"880001": "Canonical Artist"})

    response = client.post(
        "/api/library/artists",
        json={
            "tidal_id": "880001",
            "name": "Client Supplied Alias",
            "policy": "future",
            "release_types": ["album", "single", "album"],
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"id", "status"}
    assert response.json()["status"] == "monitored"
    artist_id = int(response.json()["id"])

    with app.state.session_factory() as db:
        artist = db.get(Artist, artist_id)
        assert artist is not None
        assert artist.tidal_id == "880001"
        assert artist.name == "Canonical Artist"
        assert artist.owner_id == admin_id
        assert artist.monitored is True
        assert artist.policy == "future"
        assert artist.release_types == ["album", "single"]


def test_add_artist_omitted_policy_and_types_use_defaults(
    client: TestClient, app: Any
) -> None:
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    _install_provider(app, {"880002": "Default Artist"})

    response = client.post(
        "/api/library/artists",
        json={"tidal_id": "880002", "name": "Whatever"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    artist_id = int(response.json()["id"])

    with app.state.session_factory() as db:
        artist = db.get(Artist, artist_id)
        assert artist is not None
        assert artist.name == "Default Artist"
        assert artist.policy == "all"
        assert artist.release_types == ["album", "ep", "single"]


def test_add_artist_rejects_invalid_policy_and_release_types(
    client: TestClient, app: Any
) -> None:
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    _install_provider(app, {"880003": "Bad Policy", "880004": "Bad Type"})

    bad_policy = client.post(
        "/api/library/artists",
        json={"tidal_id": "880003", "name": "Bad Policy", "policy": "everything"},
        headers=headers,
    )
    assert bad_policy.status_code == 422, bad_policy.text

    bad_type = client.post(
        "/api/library/artists",
        json={
            "tidal_id": "880004",
            "name": "Bad Type",
            "release_types": ["album", "bogus"],
        },
        headers=headers,
    )
    assert bad_type.status_code == 422, bad_type.text

    with app.state.session_factory() as db:
        assert db.scalars(select(Artist)).all() == []


def test_add_artist_links_unique_same_name_unlinked_imported_artist(
    client: TestClient, app: Any
) -> None:
    csrf, admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    _install_provider(app, {"880005": "Imported Artist"})

    with app.state.session_factory() as db:
        imported = Artist(
            name="Imported Artist",
            tidal_id=None,
            mbid="mbid-imported",
            monitored=False,
            policy="all",
            owner_id=None,
            extra={"source": "import"},
        )
        db.add(imported)
        db.flush()
        album = Album(artist_id=imported.id, title="Imported Album", extra={})
        db.add(album)
        db.commit()
        imported_id = int(imported.id)
        album_id = int(album.id)

    response = client.post(
        "/api/library/artists",
        json={
            "tidal_id": "880005",
            "name": "ignored by provider",
            "policy": "albums",
            "release_types": ["album", "live"],
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"id": imported_id, "status": "monitored"}

    with app.state.session_factory() as db:
        artists = db.scalars(select(Artist)).all()
        assert len(artists) == 1
        linked = artists[0]
        assert linked.id == imported_id
        assert linked.tidal_id == "880005"
        assert linked.name == "Imported Artist"
        assert linked.mbid == "mbid-imported"
        assert linked.owner_id is None
        assert linked.extra.get("source") == "import"
        assert isinstance(linked.extra.get("monitored_at"), str)
        assert linked.policy == "albums"
        assert linked.release_types == ["album", "live"]
        assert linked.monitored is True
        stored_album = db.get(Album, album_id)
        assert stored_album is not None
        assert stored_album.artist_id == imported_id
        assert linked.owner_id != admin_id

    library = client.get("/api/library").json()
    assert library["total"] == 1
    assert [album["artist_id"] for album in library["albums"]] == [imported_id]


def test_add_artist_same_name_match_is_case_and_whitespace_insensitive(
    client: TestClient, app: Any
) -> None:
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    _install_provider(app, {"880006": "  MiXeD CaSe  "})

    with app.state.session_factory() as db:
        imported = Artist(
            name="  MiXeD CaSe  ",
            tidal_id=None,
            monitored=False,
            policy="all",
            extra={},
        )
        db.add(imported)
        db.commit()
        imported_id = int(imported.id)

    response = client.post(
        "/api/library/artists",
        json={"tidal_id": "880006", "name": "client name"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["id"] == imported_id

    with app.state.session_factory() as db:
        artists = db.scalars(select(Artist)).all()
        assert len(artists) == 1
        assert artists[0].id == imported_id
        assert artists[0].tidal_id == "880006"


def test_add_artist_conflicts_when_several_unlinked_artists_share_name(
    client: TestClient, app: Any
) -> None:
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    _install_provider(app, {"880007": "Duplicate"})

    with app.state.session_factory() as db:
        first = Artist(name="Duplicate", tidal_id=None, extra={})
        second = Artist(name=" duplicate ", tidal_id=None, extra={})
        db.add_all([first, second])
        db.commit()
        first_id = int(first.id)
        second_id = int(second.id)

    response = client.post(
        "/api/library/artists",
        json={
            "tidal_id": "880007",
            "name": "Duplicate",
            "policy": "future",
            "release_types": ["single"],
        },
        headers=headers,
    )
    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": (
            "Several library artists are named Duplicate. "
            "An admin can use Match on TIDAL on the correct row in "
            "Library > Artists."
        )
    }

    with app.state.session_factory() as db:
        artists = db.scalars(select(Artist).order_by(Artist.id)).all()
        assert [artist.id for artist in artists] == [first_id, second_id]
        assert all(artist.tidal_id is None for artist in artists)
        assert all(artist.monitored is False for artist in artists)
        assert all(artist.policy == "all" for artist in artists)
        assert db.scalars(select(Job)).all() == []


def test_add_artist_creates_new_row_when_same_name_has_different_tidal_id(
    client: TestClient, app: Any
) -> None:
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    _install_provider(app, {"880008": "Shared Name"})

    with app.state.session_factory() as db:
        existing = Artist(
            name="Shared Name",
            tidal_id="880100",
            monitored=True,
            policy="all",
            extra={},
        )
        db.add(existing)
        db.commit()
        existing_id = int(existing.id)

    response = client.post(
        "/api/library/artists",
        json={"tidal_id": "880008", "name": "shared name"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    created_id = int(response.json()["id"])
    assert created_id != existing_id

    with app.state.session_factory() as db:
        artists = db.scalars(select(Artist).order_by(Artist.id)).all()
        assert len(artists) == 2
        assert artists[0].id == existing_id
        assert artists[0].tidal_id == "880100"
        assert artists[1].id == created_id
        assert artists[1].tidal_id == "880008"
        assert artists[1].name == "Shared Name"


def test_add_artist_does_not_change_policy_of_already_monitored_artist(
    client: TestClient, app: Any
) -> None:
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    _install_provider(
        app, {"880009": "Already Monitored", "880010": "Linked Monitored"}
    )

    with app.state.session_factory() as db:
        existing = Artist(
            name="Already Monitored",
            tidal_id="880009",
            monitored=True,
            policy="albums",
            release_types=["ep"],
            extra={},
        )
        linked_monitored = Artist(
            name="Linked Monitored",
            tidal_id=None,
            monitored=True,
            policy="albums_eps",
            release_types=["live"],
            extra={},
        )
        db.add_all([existing, linked_monitored])
        db.commit()
        existing_id = int(existing.id)
        linked_id = int(linked_monitored.id)

    unchanged = client.post(
        "/api/library/artists",
        json={
            "tidal_id": "880009",
            "name": "Already Monitored",
            "policy": "future",
            "release_types": ["single"],
        },
        headers=headers,
    )
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json() == {"id": existing_id, "status": "monitored"}

    linked_unchanged = client.post(
        "/api/library/artists",
        json={
            "tidal_id": "880010",
            "name": "Linked Monitored",
            "policy": "future",
            "release_types": ["single"],
        },
        headers=headers,
    )
    assert linked_unchanged.status_code == 200, linked_unchanged.text
    assert linked_unchanged.json() == {"id": linked_id, "status": "monitored"}

    with app.state.session_factory() as db:
        first = db.get(Artist, existing_id)
        assert first is not None
        assert first.policy == "albums"
        assert first.release_types == ["ep"]
        second = db.get(Artist, linked_id)
        assert second is not None
        assert second.tidal_id == "880010"
        assert second.policy == "albums_eps"
        assert second.release_types == ["live"]


def test_add_artist_member_approval_new_row_keeps_policy_and_release_types(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    csrf, _admin_id = _admin_login(client)
    admin_headers = mutation_headers(csrf)
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)
    _install_provider(app, {"880011": "Pending Choice Artist"})
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.needs_approval = True
        db.commit()

    pending = member_client.post(
        "/api/library/artists",
        json={
            "tidal_id": "880011",
            "name": "client alias",
            "policy": "albums_eps",
            "release_types": ["album", "ep", "album"],
        },
        headers=member_headers,
    )
    assert pending.status_code == 202, pending.text
    pending_payload = pending.json()
    assert pending_payload["status"] == "pending_approval"
    approval_id = int(pending_payload["id"])

    with app.state.session_factory() as db:
        artist = db.scalar(select(Artist).where(Artist.tidal_id == "880011"))
        assert artist is not None
        assert artist.name == "Pending Choice Artist"
        assert artist.monitored is False
        assert artist.policy == "albums_eps"
        assert artist.release_types == ["album", "ep"]
        artist_id = int(artist.id)
        job = db.get(Job, approval_id)
        assert job is not None
        assert job.kind == "monitor_artist"
        assert job.status == "pending_approval"
        assert job.extra["artist_add"] == {
            "link_artist_id": None,
            "tidal_id": "880011",
            "name": "Pending Choice Artist",
            "policy": "albums_eps",
            "release_types": ["album", "ep"],
        }

    approved = client.post(
        f"/api/approvals/{approval_id}/approve", headers=admin_headers
    )
    assert approved.status_code == 200, approved.text

    with app.state.session_factory() as db:
        artist = db.get(Artist, artist_id)
        assert artist is not None
        assert artist.monitored is True
        assert artist.policy == "albums_eps"
        assert artist.release_types == ["album", "ep"]


def test_add_artist_rejected_member_request_leaves_imported_artist_unchanged(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    csrf, _admin_id = _admin_login(client)
    admin_headers = mutation_headers(csrf)
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)
    _install_provider(app, {"880012": "Deferred Imported"})
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.needs_approval = True
        imported = Artist(
            name="Deferred Imported",
            tidal_id=None,
            mbid="deferred-mbid",
            monitored=False,
            policy="albums",
            release_types=["ep"],
            owner_id=None,
            extra={},
        )
        db.add_all([user, imported])
        db.commit()
        imported_id = int(imported.id)

    pending = member_client.post(
        "/api/library/artists",
        json={
            "tidal_id": "880012",
            "name": "ignored alias",
            "policy": "future",
            "release_types": ["single"],
        },
        headers=member_headers,
    )
    assert pending.status_code == 202, pending.text
    approval_id = int(pending.json()["id"])

    with app.state.session_factory() as db:
        imported = db.get(Artist, imported_id)
        assert imported is not None
        assert imported.tidal_id is None
        assert imported.name == "Deferred Imported"
        assert imported.mbid == "deferred-mbid"
        assert imported.monitored is False
        assert imported.policy == "albums"
        assert imported.release_types == ["ep"]
        job = db.get(Job, approval_id)
        assert job is not None
        assert job.status == "pending_approval"
        assert job.extra["artist_add"] == {
            "link_artist_id": imported_id,
            "tidal_id": "880012",
            "name": "Deferred Imported",
            "policy": "future",
            "release_types": ["single"],
        }

    rejected = client.post(
        f"/api/approvals/{approval_id}/reject", headers=admin_headers
    )
    assert rejected.status_code == 200, rejected.text

    with app.state.session_factory() as db:
        imported = db.get(Artist, imported_id)
        assert imported is not None
        assert imported.tidal_id is None
        assert imported.monitored is False
        assert imported.policy == "albums"
        assert imported.release_types == ["ep"]
        job = db.get(Job, approval_id)
        assert job is not None
        assert job.status == "rejected"


def test_add_artist_approved_member_request_links_artist_and_applies_policy(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    csrf, _admin_id = _admin_login(client)
    admin_headers = mutation_headers(csrf)
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)
    _install_provider(app, {"880013": "Approved Imported"})
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.needs_approval = True
        imported = Artist(
            name="Approved Imported",
            tidal_id=None,
            mbid="approved-mbid",
            monitored=False,
            policy="all",
            release_types=["album"],
            owner_id=None,
            extra={"source": "import"},
        )
        db.add_all([user, imported])
        db.flush()
        album = Album(artist_id=imported.id, title="Imported Album", extra={})
        db.add(album)
        db.commit()
        imported_id = int(imported.id)
        album_id = int(album.id)

    pending = member_client.post(
        "/api/library/artists",
        json={
            "tidal_id": "880013",
            "name": "ignored alias",
            "policy": "albums_eps",
            "release_types": ["album", "ep", "album"],
        },
        headers=member_headers,
    )
    assert pending.status_code == 202, pending.text
    approval_id = int(pending.json()["id"])

    with app.state.session_factory() as db:
        imported = db.get(Artist, imported_id)
        assert imported is not None
        assert imported.tidal_id is None
        assert imported.policy == "all"

    approved = client.post(
        f"/api/approvals/{approval_id}/approve", headers=admin_headers
    )
    assert approved.status_code == 200, approved.text

    with app.state.session_factory() as db:
        imported = db.get(Artist, imported_id)
        assert imported is not None
        assert imported.tidal_id == "880013"
        assert imported.name == "Approved Imported"
        assert imported.mbid == "approved-mbid"
        assert imported.owner_id is None
        assert imported.monitored is True
        assert imported.policy == "albums_eps"
        assert imported.release_types == ["album", "ep"]
        assert imported.extra.get("source") == "import"
        assert isinstance(imported.extra.get("monitored_at"), str)
        album = db.get(Album, album_id)
        assert album is not None
        assert album.artist_id == imported_id
        assert db.scalar(
            select(Job).where(
                Job.kind == "discography_sync",
                Job.payload == {"artist_id": imported_id},
            )
        ) is not None


def test_add_artist_approval_conflicts_if_target_got_different_tidal_id(
    client: TestClient, app: Any, fake_provider: Any
) -> None:
    csrf, _admin_id = _admin_login(client)
    admin_headers = mutation_headers(csrf)
    member_client, member_csrf, member_id = _member_login(app, fake_provider)
    member_headers = mutation_headers(member_csrf)
    _install_provider(app, {"880014": "Conflict Imported"})
    with app.state.session_factory() as db:
        user = db.get(User, member_id)
        assert user is not None
        user.needs_approval = True
        imported = Artist(
            name="Conflict Imported",
            tidal_id=None,
            monitored=False,
            policy="albums",
            extra={},
        )
        db.add_all([user, imported])
        db.commit()
        imported_id = int(imported.id)

    pending = member_client.post(
        "/api/library/artists",
        json={"tidal_id": "880014", "name": "Conflict Imported", "policy": "future"},
        headers=member_headers,
    )
    assert pending.status_code == 202, pending.text
    approval_id = int(pending.json()["id"])

    with app.state.session_factory() as db:
        imported = db.get(Artist, imported_id)
        assert imported is not None
        imported.tidal_id = "990014"
        db.commit()

    conflict = client.post(
        f"/api/approvals/{approval_id}/approve", headers=admin_headers
    )
    assert conflict.status_code == 409, conflict.text

    with app.state.session_factory() as db:
        imported = db.get(Artist, imported_id)
        assert imported is not None
        assert imported.tidal_id == "990014"
        assert imported.monitored is False
        assert imported.policy == "albums"
        job = db.get(Job, approval_id)
        assert job is not None
        assert job.status == "pending_approval"


def test_add_artist_handles_tidal_id_unique_race(client: TestClient, app: Any) -> None:
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)
    _install_provider(app, {"880015": "Race Artist"})
    with app.state.session_factory() as db:
        bind = db.get_bind()
    fired = False
    raced_id: int | None = None

    def before_execute(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        nonlocal fired, raced_id
        normalized = " ".join(statement.split())
        if fired or not normalized.startswith("INSERT INTO artists "):
            return
        if "monitored" not in normalized:
            return
        fired = True
        with bind.connect() as other:
            row = other.execute(
                text(
                    "INSERT INTO artists (name, tidal_id) "
                    "VALUES ('Race Winner', '880015') RETURNING id"
                )
            ).scalar_one()
            other.commit()
            raced_id = int(row)

    event.listen(bind, "before_cursor_execute", before_execute)
    try:
        response = client.post(
            "/api/library/artists",
            json={"tidal_id": "880015", "name": "Client Race Name"},
            headers=headers,
        )
    finally:
        event.remove(bind, "before_cursor_execute", before_execute)

    assert response.status_code == 200, response.text
    assert raced_id is not None
    assert response.json()["id"] == raced_id

    with app.state.session_factory() as db:
        artists = db.scalars(select(Artist)).all()
        assert len(artists) == 1
        assert artists[0].id == raced_id
        assert artists[0].tidal_id == "880015"
        assert artists[0].name == "Race Winner"


def test_add_artist_errors_map_unlinked_unknown_blocked_and_provider_failure(
    client: TestClient, app: Any
) -> None:
    csrf, _admin_id = _admin_login(client)
    headers = mutation_headers(csrf)

    unlinked = client.post(
        "/api/library/artists",
        json={"tidal_id": "880020", "name": "Unlinked"},
        headers=headers,
    )
    assert unlinked.status_code == 400, unlinked.text
    assert unlinked.json() == {
        "detail": "TIDAL download account is not linked"
    }

    _install_provider(app, {"880021": "Known Artist"})
    unknown = client.post(
        "/api/library/artists",
        json={"tidal_id": "880022", "name": "Unknown Artist"},
        headers=headers,
    )
    assert unknown.status_code == 404, unknown.text

    app.state.tidal_source_factory = None
    class BlockedProvider(FakeSourceProvider):
        def artist_details(
            self,
            artist_tidal_id: str,
            *,
            top_tracks_limit: int = 5,
            include_bio: bool = False,
        ) -> dict[str, Any] | None:
            assert include_bio is False
            raise ProviderBlocked("tidal", utcnow() + timedelta(minutes=5))

    app.state.tidal_source_provider = BlockedProvider()
    blocked = client.post(
        "/api/library/artists",
        json={"tidal_id": "880021", "name": "Known Artist"},
        headers=headers,
    )
    assert blocked.status_code == 503, blocked.text
    assert "paused until" in blocked.json()["detail"]

    class BrokenProvider(FakeSourceProvider):
        def artist_details(
            self,
            artist_tidal_id: str,
            *,
            top_tracks_limit: int = 5,
            include_bio: bool = False,
        ) -> dict[str, Any] | None:
            assert include_bio is False
            raise TidalProviderError("boom")

    app.state.tidal_source_provider = BrokenProvider()
    failed = client.post(
        "/api/library/artists",
        json={"tidal_id": "880021", "name": "Known Artist"},
        headers=headers,
    )
    assert failed.status_code == 502, failed.text
    assert failed.json() == {"detail": "TIDAL is unavailable"}
