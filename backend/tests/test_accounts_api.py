"""Tests for admin Plex account mapping API routes."""

from __future__ import annotations

from typing import Any

from conftest import bootstrap_login, mutation_headers
from fastapi.testclient import TestClient
from sqlalchemy import select

from musicbuddy.core.security import utcnow
from musicbuddy.db.listening import Listen, PlexAccount
from musicbuddy.db.models import User


def _admin_headers(client: TestClient) -> dict[str, str]:
    response = bootstrap_login(client)
    assert response.status_code == 200, response.text
    csrf = str(response.json()["csrf"])
    return mutation_headers(csrf)


def _add_user(app: Any, name: str = "Listener") -> int:
    with app.state.session_factory() as db:
        user = User(
            name=name,
            role="member",
            theme="system",
            auth_source="bootstrap",
            username=f"plex-user-{name.lower()}",
        )
        db.add(user)
        db.commit()
        return int(user.id)


def test_list_and_patch_plex_accounts_backfills_listens(
    client: TestClient, app: Any
) -> None:
    headers = _admin_headers(client)
    user_id = _add_user(app, "Listener")

    with app.state.session_factory() as db:
        account = PlexAccount(
            server_account_id=1,
            name="Plex Listener",
            plex_account_id=99,
            user_id=None,
        )
        db.add(account)
        db.flush()
        db.add(
            Listen(
                user_id=None,
                server_account_id=1,
                listened_at=utcnow(),
                source="plex_webhook",
                client="plex",
                artist_name="Artist",
                track_name="Track",
                artist_mbids=[],
                match_status="pending",
                sources=["plex_webhook"],
                extra={},
            )
        )
        db.commit()
        account_id = int(account.id)

    listed = client.get("/api/admin/plex-accounts")
    assert listed.status_code == 200, listed.text
    assert listed.json() == {
        "items": [
            {
                "id": account_id,
                "server_account_id": 1,
                "name": "Plex Listener",
                "plex_account_id": 99,
                "mapping": "auto",
                "user": None,
                "unattributed_listens": 1,
            }
        ]
    }

    missing_csrf = client.patch(
        f"/api/admin/plex-accounts/{account_id}",
        json={"user_id": user_id},
    )
    assert missing_csrf.status_code == 403

    patched = client.patch(
        f"/api/admin/plex-accounts/{account_id}",
        json={"user_id": user_id},
        headers=headers,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json() == {
        "id": account_id,
        "server_account_id": 1,
        "name": "Plex Listener",
        "plex_account_id": 99,
        "mapping": "manual",
        "user": {"id": user_id, "name": "Listener"},
        "unattributed_listens": 0,
    }

    with app.state.session_factory() as db:
        account = db.get(PlexAccount, account_id)
        assert account is not None
        assert account.user_id == user_id
        assert account.mapping == "manual"
        listens = db.scalars(select(Listen)).all()
        assert len(listens) == 1
        assert listens[0].user_id == user_id

    unmapped = client.patch(
        f"/api/admin/plex-accounts/{account_id}",
        json={"user_id": None},
        headers=headers,
    )
    assert unmapped.status_code == 200, unmapped.text
    assert unmapped.json()["user"] is None
    assert unmapped.json()["mapping"] == "manual"
    with app.state.session_factory() as db:
        account = db.get(PlexAccount, account_id)
        assert account is not None
        assert account.mapping == "manual"

    reset = client.patch(
        f"/api/admin/plex-accounts/{account_id}",
        json={"reset": True},
        headers=headers,
    )
    assert reset.status_code == 200, reset.text
    assert reset.json()["mapping"] == "auto"
    assert reset.json()["user"] is None
    with app.state.session_factory() as db:
        account = db.get(PlexAccount, account_id)
        assert account is not None
        assert account.mapping == "auto"
        assert account.user_id is None
        assert account.plex_account_id is None

    missing_user = client.patch(
        f"/api/admin/plex-accounts/{account_id}",
        json={"user_id": 999999},
        headers=headers,
    )
    assert missing_user.status_code == 404

    missing_account = client.patch(
        "/api/admin/plex-accounts/999999",
        json={"user_id": user_id},
        headers=headers,
    )
    assert missing_account.status_code == 404


def test_plex_accounts_endpoint_requires_admin(client: TestClient) -> None:
    assert client.get("/api/admin/plex-accounts").status_code == 401
    assert client.patch(
        "/api/admin/plex-accounts/1", json={"user_id": None}
    ).status_code in (401, 403)
