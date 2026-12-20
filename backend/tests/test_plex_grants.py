from __future__ import annotations

from typing import Any

import psycopg
from conftest import (
    PUBLIC_BASE_URL,
    bootstrap_login,
    complete_plex_callback,
    mutation_headers,
    start_plex,
)
from fastapi.testclient import TestClient

from musicbuddy.providers.plex import PlexAccount


def _insert_profile(
    database_url: str,
    *,
    account_id: int | None,
    name: str = "Profile User",
    role: str = "member",
    disabled: bool = False,
    granted: bool = False,
    token: str | None = None,
    quota_artists_week: int | None = 7,
    quota_gb_week: int | None = 9,
) -> int:
    with psycopg.connect(database_url) as conn:
        row = conn.execute(
            """
            INSERT INTO users (
                name, role, theme, auth_source, plex_account_id,
                plex_token_encrypted, disabled, needs_approval,
                plex_login_granted, quota_artists_week, quota_gb_week
            )
            VALUES (%s, %s, 'system', 'plex', %s, %s, %s, false, %s, %s, %s)
            RETURNING id
            """,
            (
                name,
                role,
                account_id,
                token,
                disabled,
                granted,
                quota_artists_week,
                quota_gb_week,
            ),
        ).fetchone()
        conn.commit()
    assert row is not None
    return int(row[0])


def _bootstrap_admin_headers(client: TestClient) -> dict[str, str]:
    login = bootstrap_login(client)
    assert login.status_code == 200, login.text
    return mutation_headers(login.json()["csrf"])


def _plex_login(
    app: Any,
    provider: Any,
    account_id: int,
    username: str,
) -> tuple[TestClient, Any]:
    client = TestClient(app)
    _, auth = start_plex(client)
    response = complete_plex_callback(
        client, provider, auth, PlexAccount(id=account_id, username=username)
    )
    return client, response


def test_default_deny_and_grant_reuses_profile_as_member(
    app: Any,
    client: TestClient,
    fake_provider: Any,
    database_url: str,
) -> None:
    profile_id = _insert_profile(
        database_url,
        account_id=444,
        name="Profile Greta",
        role="admin",
        granted=False,
        token="stored-token",
    )
    headers = _bootstrap_admin_headers(client)

    users = {user["id"]: user for user in client.get("/api/users").json()}
    row = users[profile_id]
    assert row["plex_account_id"] == 444
    assert row["login_access"] == "profile"
    # Effective role only grants admin to configured env admin IDs.
    assert row["role"] == "member"
    assert row["quota_artists_week"] == 7
    assert row["quota_gb_week"] == 9
    assert "plex_token_encrypted" not in row

    # Default deny: an ungranted profile cannot log in and stays untouched.
    denied_client, denied = _plex_login(app, fake_provider, 444, "Profile Greta")
    assert denied.status_code == 403
    assert denied_client.get("/api/session").json()["user"] is None

    # Matching by name never authorizes an arbitrary unknown account or creates one.
    by_name_client, by_name = _plex_login(app, fake_provider, 445, "Profile Greta")
    assert by_name.status_code == 403
    assert by_name_client.get("/api/session").json()["user"] is None
    with psycopg.connect(database_url) as conn:
        stored = conn.execute(
            """
            SELECT name, role, plex_login_granted, plex_token_encrypted
            FROM users WHERE id = %s
            """,
            (profile_id,),
        ).fetchone()
        assert stored == ("Profile Greta", "admin", False, "stored-token")
        assert (
            conn.execute(
                "SELECT count(*) FROM users WHERE auth_source = 'plex'"
            ).fetchone()[0]
            == 1
        )

    granted = client.patch(
        f"/api/users/{profile_id}",
        json={"plex_login_granted": True},
        headers=headers,
    )
    assert granted.status_code == 200, granted.text
    body = granted.json()
    assert body["id"] == profile_id
    assert body["plex_account_id"] == 444
    assert body["login_access"] == "granted"
    assert body["role"] == "member"
    assert "plex_token_encrypted" not in body

    profile_client, callback = _plex_login(app, fake_provider, 444, "Updated Greta")
    assert callback.status_code == 302
    session = profile_client.get("/api/session").json()
    assert session["user"]["id"] == profile_id
    assert session["user"]["role"] == "member"
    assert session["bootstrap"] is True

    with psycopg.connect(database_url) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM users WHERE auth_source = 'plex'"
            ).fetchone()[0]
            == 1
        )
        stored = conn.execute(
            """
            SELECT name, role, plex_login_granted, plex_token_encrypted,
                   quota_artists_week, quota_gb_week
            FROM users WHERE id = %s
            """,
            (profile_id,),
        ).fetchone()
        assert stored is not None
        name, role, granted_flag, token, quota_artists, quota_gb = stored
        assert name == "Updated Greta"
        assert role == "member"
        assert granted_flag is True
        assert isinstance(token, str) and token and token != "stored-token"
        assert quota_artists == 7
        assert quota_gb == 9

    # A member login leaves bootstrap available.
    assert client.get("/api/session").json()["bootstrap"] is True


def test_revoke_destroys_sessions_and_token_and_denies_callback(
    app: Any,
    client: TestClient,
    fake_provider: Any,
    database_url: str,
) -> None:
    profile_id = _insert_profile(database_url, account_id=444, name="Profile Greta")
    headers = _bootstrap_admin_headers(client)
    granted = client.patch(
        f"/api/users/{profile_id}",
        json={"plex_login_granted": True},
        headers=headers,
    )
    assert granted.status_code == 200, granted.text

    first_client, first = _plex_login(app, fake_provider, 444, "Profile Greta")
    second_client, second = _plex_login(app, fake_provider, 444, "Profile Greta")
    assert first.status_code == 302
    assert second.status_code == 302
    with psycopg.connect(database_url) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM sessions WHERE user_id = %s", (profile_id,)
            ).fetchone()[0]
            == 2
        )
        token = conn.execute(
            "SELECT plex_token_encrypted FROM users WHERE id = %s", (profile_id,)
        ).fetchone()
        assert token is not None and token[0] is not None

    revoked = client.patch(
        f"/api/users/{profile_id}",
        json={"plex_login_granted": False},
        headers=headers,
    )
    assert revoked.status_code == 200, revoked.text
    body = revoked.json()
    assert body["id"] == profile_id
    assert body["plex_account_id"] == 444
    assert body["login_access"] == "profile"
    assert body["role"] == "member"
    assert "plex_token_encrypted" not in body

    with psycopg.connect(database_url) as conn:
        stored = conn.execute(
            """
            SELECT plex_login_granted, plex_token_encrypted,
                   quota_artists_week, quota_gb_week
            FROM users WHERE id = %s
            """,
            (profile_id,),
        ).fetchone()
        assert stored == (False, None, 7, 9)
        assert (
            conn.execute(
                "SELECT count(*) FROM sessions WHERE user_id = %s", (profile_id,)
            ).fetchone()[0]
            == 0
        )
        # The admin bootstrap session was not touched.
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1

    assert first_client.get("/api/session").json()["user"] is None
    assert second_client.get("/api/session").json()["user"] is None

    denied_client, denied = _plex_login(app, fake_provider, 444, "Profile Greta")
    assert denied.status_code == 403
    assert denied_client.get("/api/session").json()["user"] is None
    with psycopg.connect(database_url) as conn:
        stored = conn.execute(
            """
            SELECT plex_login_granted, plex_token_encrypted, role
            FROM users WHERE id = %s
            """,
            (profile_id,),
        ).fetchone()
        assert stored == (False, None, "member")


def test_grant_patch_validation_member_and_csrf(
    app: Any,
    client: TestClient,
    fake_provider: Any,
    database_url: str,
) -> None:
    headers = _bootstrap_admin_headers(client)
    bootstrap_id = int(client.get("/api/session").json()["user"]["id"])
    disabled_id = _insert_profile(database_url, account_id=446, disabled=True)
    no_id = _insert_profile(database_url, account_id=None, name="No ID")
    zero_id = _insert_profile(database_url, account_id=0, name="Zero ID")
    env_id = _insert_profile(database_url, account_id=222, name="Env Member")
    valid_id = _insert_profile(database_url, account_id=444, name="Valid Profile")

    for target in (disabled_id, bootstrap_id, no_id, zero_id, env_id):
        for value in (True, False):
            response = client.patch(
                f"/api/users/{target}",
                json={"plex_login_granted": value},
                headers=headers,
            )
            assert response.status_code == 409, (target, value, response.text)

    for bad in (None, 1, "true"):
        response = client.patch(
            f"/api/users/{valid_id}",
            json={"plex_login_granted": bad},
            headers=headers,
        )
        assert response.status_code == 422, (bad, response.text)

    missing = client.patch(
        "/api/users/999999",
        json={"plex_login_granted": True},
        headers=headers,
    )
    assert missing.status_code == 404

    # Non-grant updates still work for disabled, non-Plex and env-eligible users.
    disabled_patch = client.patch(
        f"/api/users/{disabled_id}",
        json={"quota_gb_week": 11},
        headers=headers,
    )
    assert disabled_patch.status_code == 200, disabled_patch.text
    assert disabled_patch.json()["quota_gb_week"] == 11

    bootstrap_patch = client.patch(
        f"/api/users/{bootstrap_id}",
        json={"quota_artists_week": 4},
        headers=headers,
    )
    assert bootstrap_patch.status_code == 200, bootstrap_patch.text
    assert bootstrap_patch.json()["quota_artists_week"] == 4

    env_patch = client.patch(
        f"/api/users/{env_id}",
        json={"needs_approval": True},
        headers=headers,
    )
    assert env_patch.status_code == 200, env_patch.text
    assert env_patch.json()["needs_approval"] is True

    # A configured member cannot grant login access.
    member_client = TestClient(app)
    _, member_auth = start_plex(member_client)
    callback = complete_plex_callback(
        member_client,
        fake_provider,
        member_auth,
        PlexAccount(id=222, username="Env Member"),
    )
    assert callback.status_code == 302
    member_session = member_client.get("/api/session").json()
    assert member_session["user"]["role"] == "member"
    member_headers = mutation_headers(member_session["csrf"])
    forbidden = member_client.patch(
        f"/api/users/{valid_id}",
        json={"plex_login_granted": True},
        headers=member_headers,
    )
    assert forbidden.status_code == 403

    # CSRF and same-origin guards apply to grant changes.
    no_csrf = client.patch(
        f"/api/users/{valid_id}",
        json={"plex_login_granted": True},
        headers={"Origin": PUBLIC_BASE_URL},
    )
    assert no_csrf.status_code == 403
    bad_origin = client.patch(
        f"/api/users/{valid_id}",
        json={"plex_login_granted": True},
        headers=mutation_headers(headers["X-CSRF-Token"], "http://evil.example"),
    )
    assert bad_origin.status_code == 403
    no_origin = client.patch(
        f"/api/users/{valid_id}",
        json={"plex_login_granted": True},
        headers={"X-CSRF-Token": headers["X-CSRF-Token"]},
    )
    assert no_origin.status_code == 403

    still_ungranted = client.get("/api/users").json()
    valid_row = next(user for user in still_ungranted if user["id"] == valid_id)
    assert valid_row["login_access"] == "profile"


def test_env_bootstrap_protection_and_effective_roles(
    app: Any,
    client: TestClient,
    fake_provider: Any,
    database_url: str,
) -> None:
    _bootstrap_admin_headers(client)
    bootstrap_id = int(client.get("/api/session").json()["user"]["id"])
    env_admin_id = _insert_profile(
        database_url, account_id=111, name="Env Admin", role="member"
    )
    env_member_id = _insert_profile(
        database_url, account_id=222, name="Env Member", role="admin"
    )
    granted_id = _insert_profile(
        database_url, account_id=444, name="Granted", role="admin", granted=True
    )

    users = {user["id"]: user for user in client.get("/api/users").json()}
    assert users[bootstrap_id]["login_access"] == "bootstrap"
    assert users[bootstrap_id]["plex_account_id"] is None
    assert users[bootstrap_id]["role"] == "admin"
    assert users[env_admin_id]["login_access"] == "configured"
    assert users[env_admin_id]["role"] == "admin"
    assert users[env_member_id]["login_access"] == "configured"
    assert users[env_member_id]["role"] == "member"
    assert users[granted_id]["login_access"] == "granted"
    assert users[granted_id]["role"] == "member"

    # Env member and granted member logins do not cut over bootstrap.
    member_client, member_cb = _plex_login(app, fake_provider, 222, "Env Member")
    assert member_cb.status_code == 302
    member_session = member_client.get("/api/session").json()
    assert member_session["user"]["id"] == env_member_id
    assert member_session["user"]["role"] == "member"
    assert member_session["bootstrap"] is True

    granted_client, granted_cb = _plex_login(app, fake_provider, 444, "Granted")
    assert granted_cb.status_code == 302
    granted_session = granted_client.get("/api/session").json()
    assert granted_session["user"]["id"] == granted_id
    assert granted_session["user"]["role"] == "member"
    assert granted_session["bootstrap"] is True

    assert client.get("/api/session").json()["user"]["id"] == bootstrap_id
    assert client.get("/api/session").json()["bootstrap"] is True

    # Only an env admin login gets admin and cuts over bootstrap.
    admin_client, admin_cb = _plex_login(app, fake_provider, 111, "Renamed Admin")
    assert admin_cb.status_code == 302
    admin_session = admin_client.get("/api/session").json()
    assert admin_session["user"]["id"] == env_admin_id
    assert admin_session["user"]["role"] == "admin"
    assert admin_session["bootstrap"] is False

    assert client.get("/api/session").json()["user"] is None
    with psycopg.connect(database_url) as conn:
        bootstrap_row = conn.execute(
            "SELECT disabled FROM users WHERE id = %s", (bootstrap_id,)
        ).fetchone()
        assert bootstrap_row == (True,)
        state = conn.execute(
            "SELECT bootstrap_disabled FROM app_state WHERE id = 1"
        ).fetchone()
        assert state == (True,)
        assert (
            conn.execute(
                "SELECT count(*) FROM sessions WHERE user_id = %s", (bootstrap_id,)
            ).fetchone()[0]
            == 0
        )


def test_disabled_profiles_and_nonpositive_account_ids_denied(
    app: Any,
    client: TestClient,
    fake_provider: Any,
    database_url: str,
) -> None:
    _bootstrap_admin_headers(client)
    disabled_env_id = _insert_profile(
        database_url, account_id=222, name="Disabled Env", disabled=True
    )
    disabled_granted_id = _insert_profile(
        database_url,
        account_id=446,
        name="Disabled Granted",
        disabled=True,
        granted=True,
    )
    zero_id = _insert_profile(
        database_url, account_id=0, name="Zero Account", granted=True
    )

    env_client, env_cb = _plex_login(app, fake_provider, 222, "Disabled Env")
    assert env_cb.status_code == 403
    granted_client, granted_cb = _plex_login(app, fake_provider, 446, "Disabled Granted")
    assert granted_cb.status_code == 403
    zero_client, zero_cb = _plex_login(app, fake_provider, 0, "Zero Account")
    assert zero_cb.status_code == 403

    assert env_client.get("/api/session").json()["user"] is None
    assert granted_client.get("/api/session").json()["user"] is None
    assert zero_client.get("/api/session").json()["user"] is None
    with psycopg.connect(database_url) as conn:
        rows = conn.execute(
            """
            SELECT id, disabled, plex_token_encrypted
            FROM users WHERE id = ANY(%s)
            """,
            ([disabled_env_id, disabled_granted_id, zero_id],),
        ).fetchall()
        by_id = {int(row[0]): row for row in rows}
        assert by_id[disabled_env_id][1:] == (True, None)
        assert by_id[disabled_granted_id][1:] == (True, None)
        assert by_id[zero_id][1:] == (False, None)
        assert (
            conn.execute(
                "SELECT count(*) FROM sessions WHERE user_id = ANY(%s)",
                ([disabled_env_id, disabled_granted_id, zero_id],),
            ).fetchone()[0]
            == 0
        )


def test_resolve_session_requires_grant_for_profile_login(
    app: Any,
    client: TestClient,
    fake_provider: Any,
    database_url: str,
) -> None:
    _bootstrap_admin_headers(client)
    profile_id = _insert_profile(
        database_url, account_id=447, name="Resolve Grant", granted=True
    )
    profile_client, callback = _plex_login(app, fake_provider, 447, "Resolve Grant")
    assert callback.status_code == 302
    assert profile_client.get("/api/session").json()["user"]["id"] == profile_id

    # Clearing the stored grant denies the existing session on the next resolve.
    with psycopg.connect(database_url) as conn:
        conn.execute(
            "UPDATE users SET plex_login_granted = false WHERE id = %s", (profile_id,)
        )
        conn.commit()
    assert profile_client.get("/api/session").json()["user"] is None
    with psycopg.connect(database_url) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM sessions WHERE user_id = %s", (profile_id,)
            ).fetchone()[0]
            == 0
        )
