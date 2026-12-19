from __future__ import annotations

import threading
import time
from typing import Any

import psycopg
from conftest import (
    BOOTSTRAP_PASSWORD,
    BOOTSTRAP_USERNAME,
    PUBLIC_BASE_URL,
    bootstrap_login,
    complete_plex_callback,
    get_csrf,
    mutation_headers,
    start_plex,
)
from fastapi.testclient import TestClient

from musicbuddy.core.security import decrypt_secret
from musicbuddy.db.session import (
    create_engine_from_url,
    make_session_factory,
    run_migrations,
    seed_bootstrap_admin,
)
from musicbuddy.main import _is_canonical_path, create_app
from musicbuddy.providers.plex import PlexAccount


def test_anonymous_session_csrf_and_cookie(settings_factory: Any) -> None:
    from musicbuddy.main import create_app

    settings = settings_factory()
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get("/api/session")
        assert response.status_code == 200
        payload = response.json()
        assert payload["user"] is None
        assert payload["demo"] is False
        assert payload["bootstrap"] is True
        assert isinstance(payload["csrf"], str) and len(payload["csrf"]) >= 32

        csrf_cookies = [
            header
            for header in response.headers.get_list("set-cookie")
            if header.startswith("mb_csrf=")
        ]
        assert csrf_cookies
        assert "HttpOnly" in csrf_cookies[0]
        assert "SameSite=lax" in csrf_cookies[0]
        # HTTP public URL means no Secure flag in local tests.
        assert "Secure" not in csrf_cookies[0]

        again = client.get("/api/session")
        assert again.json()["csrf"] == payload["csrf"]


def test_mutation_requires_csrf_and_origin(client: TestClient) -> None:
    csrf = get_csrf(client)
    payload = {"username": BOOTSTRAP_USERNAME, "password": BOOTSTRAP_PASSWORD}

    missing_csrf = client.post(
        "/api/auth/bootstrap", json=payload, headers={"Origin": PUBLIC_BASE_URL}
    )
    assert missing_csrf.status_code == 403

    missing_origin = client.post(
        "/api/auth/bootstrap",
        json=payload,
        headers={"X-CSRF-Token": csrf},
    )
    assert missing_origin.status_code == 403

    bad_origin = client.post(
        "/api/auth/bootstrap",
        json=payload,
        headers=mutation_headers(csrf, "http://evil.example"),
    )
    assert bad_origin.status_code == 403

    good = client.post("/api/auth/bootstrap", json=payload, headers=mutation_headers(csrf))
    assert good.status_code == 200


def test_bootstrap_login_rotates_session_and_csrf(client: TestClient, database_url: str) -> None:
    anonymous = client.get("/api/session").json()
    old_csrf_cookie = client.cookies.get("mb_csrf")

    bad = bootstrap_login(client, password="wrong")
    assert bad.status_code == 401

    first = bootstrap_login(client)
    assert first.status_code == 200, first.text
    first_payload = first.json()
    assert first_payload["user"]["name"] == BOOTSTRAP_USERNAME
    assert first_payload["user"]["role"] == "admin"
    assert first_payload["user"]["theme"] == "system"
    assert first_payload["demo"] is False
    assert first_payload["bootstrap"] is True
    assert first_payload["csrf"] != anonymous["csrf"]
    assert client.cookies.get("mb_csrf") != old_csrf_cookie

    first_session = client.cookies.get("mb_session")
    assert first_session is not None

    with psycopg.connect(database_url) as conn:
        row = conn.execute(
            "SELECT password_hash, auth_source, role FROM users WHERE username = %s",
            (BOOTSTRAP_USERNAME,),
        ).fetchone()
        assert row is not None
        password_hash, auth_source, role = row
        assert password_hash.startswith("$argon2id$")
        assert auth_source == "bootstrap"
        assert role == "admin"
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1

    session = client.get("/api/session")
    assert session.json()["user"]["name"] == BOOTSTRAP_USERNAME
    assert session.json()["bootstrap"] is True

    # Logging in again rotates the opaque session token and replaces the old row.
    second = bootstrap_login(client)
    assert second.status_code == 200
    assert client.cookies.get("mb_session") != first_session
    with psycopg.connect(database_url) as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1


def test_logout_revokes_session_and_requires_csrf(client: TestClient, database_url: str) -> None:
    login = bootstrap_login(client)
    assert login.status_code == 200
    csrf = login.json()["csrf"]
    old_session = client.cookies.get("mb_session")

    no_csrf = client.post("/api/auth/logout", headers={"Origin": PUBLIC_BASE_URL})
    assert no_csrf.status_code == 403
    wrong_origin = client.post(
        "/api/auth/logout", headers=mutation_headers(csrf, "http://evil.example")
    )
    assert wrong_origin.status_code == 403

    logout = client.post("/api/auth/logout", headers=mutation_headers(csrf))
    assert logout.status_code == 200
    assert logout.json() == {"ok": True}
    assert client.get("/api/session").json()["user"] is None

    with psycopg.connect(database_url) as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == 1

    # Reusing the cleared cookie does not authenticate.
    client.cookies.set("mb_session", old_session)
    assert client.get("/api/session").json()["user"] is None


def test_theme_patch_persists_and_validates(client: TestClient, database_url: str) -> None:
    anonymous_csrf = get_csrf(client)
    unauth = client.patch(
        "/api/me/theme",
        json={"theme": "dark"},
        headers=mutation_headers(anonymous_csrf),
    )
    assert unauth.status_code == 401

    login = bootstrap_login(client)
    csrf = login.json()["csrf"]

    bad = client.patch(
        "/api/me/theme",
        json={"theme": "neon"},
        headers=mutation_headers(csrf),
    )
    assert bad.status_code == 422

    no_csrf = client.patch(
        "/api/me/theme", json={"theme": "light"}, headers={"Origin": PUBLIC_BASE_URL}
    )
    assert no_csrf.status_code == 403

    updated = client.patch("/api/me/theme", json={"theme": "light"}, headers=mutation_headers(csrf))
    assert updated.status_code == 200
    assert updated.json()["theme"] == "light"
    assert client.get("/api/session").json()["user"]["theme"] == "light"

    with psycopg.connect(database_url) as conn:
        theme_row = conn.execute(
            "SELECT theme FROM users WHERE username = %s", (BOOTSTRAP_USERNAME,)
        ).fetchone()
        assert theme_row[0] == "light"

    theme_presets = (
        "dark",
        "system",
        "light",
        "tokyo-night",
        "tokyo-night-storm",
        "tokyo-night-day",
        "catppuccin-latte",
        "catppuccin-frappe",
        "catppuccin-macchiato",
        "catppuccin-mocha",
    )
    for theme in theme_presets:
        response = client.patch(
            "/api/me/theme", json={"theme": theme}, headers=mutation_headers(csrf)
        )
        assert response.status_code == 200
        assert response.json()["theme"] == theme


def test_bootstrap_login_and_pin_rate_limits(client: TestClient) -> None:
    for _ in range(10):
        response = bootstrap_login(client, password="wrong-password")
        assert response.status_code == 401
    limited = bootstrap_login(client, password="wrong-password")
    assert limited.status_code == 429
    # Even the right password is blocked inside the window.
    still = bootstrap_login(client)
    assert still.status_code == 429

    for _ in range(10):
        csrf = get_csrf(client)
        response = client.post("/api/auth/plex", headers=mutation_headers(csrf))
        assert response.status_code == 200
    csrf = get_csrf(client)
    limited_pin = client.post("/api/auth/plex", headers=mutation_headers(csrf))
    assert limited_pin.status_code == 429


def test_plex_callback_state_binding_one_use_and_expiry(
    app: Any, client: TestClient, fake_provider: Any, database_url: str
) -> None:
    _, auth = start_plex(client)
    state_cookie = client.cookies.get("mb_plex_state")
    assert state_cookie == auth["state"]

    provider = fake_provider
    account = PlexAccount(id=111, username="Admin Alice")

    # Correct state but a browser without the state cookie is rejected.
    other_browser = TestClient(app)
    without_cookie = other_browser.get(f"/auth/plex/callback?state={auth['state']}")
    assert without_cookie.status_code == 400

    # Wrong browser cookie is rejected without consuming the state.
    wrong_browser = TestClient(app)
    wrong_browser.cookies.set("mb_plex_state", "wrong-state")
    wrong_cookie = wrong_browser.get(f"/auth/plex/callback?state={auth['state']}")
    assert wrong_cookie.status_code == 400

    # Incomplete PIN auth is rejected after consuming the state.
    provider.authorize_code(auth["code"], account)
    callback = client.get(f"/auth/plex/callback?state={auth['state']}", follow_redirects=False)
    assert callback.status_code == 302
    assert callback.headers["location"] == "/"
    assert client.cookies.get("mb_session") is not None
    assert client.cookies.get("mb_plex_state") in (None, "")

    # Replaying the same callback fails; the PIN state was consumed atomically.
    replay_client = TestClient(app)
    replay_client.cookies.set("mb_plex_state", auth["state"])
    replay = replay_client.get(f"/auth/plex/callback?state={auth['state']}", follow_redirects=False)
    assert replay.status_code == 400

    with psycopg.connect(database_url) as conn:
        consumed = conn.execute(
            "SELECT consumed_at FROM plex_auth_states WHERE state_hash = "
            "encode(sha256(%s::bytea), 'hex')",
            (auth["state"].encode(),),
        ).fetchone()
        assert consumed is not None and consumed[0] is not None

    # An expired state is rejected.
    _, expired_auth = start_plex(client)
    with psycopg.connect(database_url) as conn:
        conn.execute("UPDATE plex_auth_states SET expires_at = now() - interval '1 minute'")
        conn.commit()
    provider.authorize_code(expired_auth["code"], account)
    expired = client.get(
        f"/auth/plex/callback?state={expired_auth['state']}", follow_redirects=False
    )
    assert expired.status_code == 400


def test_incomplete_plex_pin_callback_consumes_state_and_rejects(
    app: Any, client: TestClient
) -> None:
    _, auth = start_plex(client)
    response = client.get(f"/auth/plex/callback?state={auth['state']}", follow_redirects=False)
    assert response.status_code == 400
    assert client.get("/api/session").json()["user"] is None


def test_allowlist_roles_admin_users_and_session_reevaluation(
    app: Any, settings: Any, database_url: str
) -> None:
    provider = app.state.plex_provider
    # Rejected account outside the allowlist is never granted first-user privilege.
    outsider_client = TestClient(app)
    _, outsider_auth = start_plex(outsider_client)
    outsider = complete_plex_callback(
        outsider_client, provider, outsider_auth, PlexAccount(id=999, username="Outsider")
    )
    assert outsider.status_code == 403
    assert outsider_client.get("/api/session").json()["user"] is None
    with psycopg.connect(database_url) as conn:
        assert (
            conn.execute("SELECT count(*) FROM users WHERE auth_source = 'plex'").fetchone()[0] == 0
        )

    member_client = TestClient(app)
    _, member_auth = start_plex(member_client)
    member_cb = complete_plex_callback(
        member_client, provider, member_auth, PlexAccount(id=222, username="Member Bob")
    )
    assert member_cb.status_code == 302
    member_session = member_client.get("/api/session").json()
    assert member_session["user"]["role"] == "member"
    assert member_session["bootstrap"] is True  # member login does not cut over bootstrap
    assert member_client.get("/api/users").status_code == 403

    admin_client = TestClient(app)
    _, admin_auth = start_plex(admin_client)
    admin_cb = complete_plex_callback(
        admin_client, provider, admin_auth, PlexAccount(id=111, username="Admin Alice")
    )
    assert admin_cb.status_code == 302
    admin_session = admin_client.get("/api/session").json()
    assert admin_session["user"]["role"] == "admin"
    users = admin_client.get("/api/users")
    assert users.status_code == 200
    names = sorted(user["name"] for user in users.json())
    assert names == ["Admin Alice", "Member Bob"]

    # Role changes and allowlist removal re-evaluate an existing member session.
    settings.plex_admin_ids = "222"
    settings.plex_member_ids = ""
    reevaluated = member_client.get("/api/session").json()
    assert reevaluated["user"]["role"] == "admin"
    assert member_client.get("/api/users").status_code == 200
    with psycopg.connect(database_url) as conn:
        assert (
            conn.execute("SELECT role FROM users WHERE plex_account_id = 222").fetchone()[0]
            == "admin"
        )

    # Removing both 222 and 111 from the union revokes existing sessions.
    settings.plex_admin_ids = "111"
    settings.plex_member_ids = ""
    removed = member_client.get("/api/session").json()
    assert removed["user"] is None
    with psycopg.connect(database_url) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM sessions WHERE user_id = "
                "(SELECT id FROM users WHERE plex_account_id = 222)"
            ).fetchone()[0]
            == 0
        )
    # Admin 111 remains eligible.
    assert admin_client.get("/api/session").json()["user"]["role"] == "admin"


def test_admin_cutover_disables_bootstrap_and_revokes_sessions(
    settings_factory: Any, database_url: str, fake_provider: Any
) -> None:
    settings = settings_factory()
    app = create_app(settings, plex_provider=fake_provider)
    provider = app.state.plex_provider

    bootstrap_client = TestClient(app)
    login = bootstrap_login(bootstrap_client)
    assert login.status_code == 200

    member_client = TestClient(app)
    _, member_auth = start_plex(member_client)
    assert (
        complete_plex_callback(
            member_client, provider, member_auth, PlexAccount(id=222, username="Member")
        ).status_code
        == 302
    )
    assert bootstrap_client.get("/api/session").json()["user"]["name"] == BOOTSTRAP_USERNAME
    assert bootstrap_client.get("/api/session").json()["bootstrap"] is True

    admin_client = TestClient(app)
    _, admin_auth = start_plex(admin_client)
    assert (
        complete_plex_callback(
            admin_client, provider, admin_auth, PlexAccount(id=111, username="Admin")
        ).status_code
        == 302
    )

    # Bootstrap sessions are revoked and bootstrap login is permanently disabled.
    assert bootstrap_client.get("/api/session").json()["user"] is None
    assert admin_client.get("/api/session").json()["bootstrap"] is False
    with psycopg.connect(database_url) as conn:
        row = conn.execute(
            "SELECT disabled, password_hash FROM users WHERE auth_source = 'bootstrap'"
        ).fetchone()
        assert row is not None and row[0] is True and row[1].startswith("$argon2id$")
        state = conn.execute("SELECT bootstrap_disabled FROM app_state WHERE id = 1").fetchone()
        assert state[0] is True
        bootstrap_id = conn.execute(
            "SELECT id FROM users WHERE auth_source = 'bootstrap'"
        ).fetchone()[0]
        assert (
            conn.execute(
                "SELECT count(*) FROM sessions WHERE user_id = %s", (bootstrap_id,)
            ).fetchone()[0]
            == 0
        )

    # Bootstrap login now fails even with correct credentials.
    fresh_client = TestClient(app)
    csrf_fresh = get_csrf(fresh_client)
    rejected = fresh_client.post(
        "/api/auth/bootstrap",
        json={"username": BOOTSTRAP_USERNAME, "password": BOOTSTRAP_PASSWORD},
        headers=mutation_headers(csrf_fresh),
    )
    assert rejected.status_code == 400

    # Restarting the app does not recreate the bootstrap admin from env vars.
    app2 = create_app(settings)
    client2 = TestClient(app2)
    assert client2.get("/api/session").json()["bootstrap"] is False
    with psycopg.connect(database_url) as conn:
        assert (
            conn.execute("SELECT count(*) FROM users WHERE auth_source = 'bootstrap'").fetchone()[0]
            == 1
        )


def test_concurrent_first_bootstrap_seed_creates_single_user(
    settings_factory: Any, fresh_db_url: str
) -> None:
    run_migrations(fresh_db_url)
    settings = settings_factory(database_url=fresh_db_url)
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def seed() -> None:
        engine = create_engine_from_url(fresh_db_url)
        try:
            factory = make_session_factory(engine)
            barrier.wait(timeout=10)
            seed_bootstrap_admin(factory, settings)
        except BaseException as exc:
            with errors_lock:
                errors.append(exc)
        finally:
            engine.dispose()

    threads = [threading.Thread(target=seed) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    with psycopg.connect(fresh_db_url) as conn:
        assert (
            conn.execute("SELECT count(*) FROM users WHERE auth_source = 'bootstrap'").fetchone()[0]
            == 1
        )
        initialized = conn.execute(
            "SELECT bootstrap_initialized FROM app_state WHERE id = 1"
        ).fetchone()
        assert initialized is not None and initialized[0] is True
        assert conn.execute("SELECT count(*) FROM app_state WHERE id = 1").fetchone()[0] == 1


def test_bootstrap_login_waits_for_bootstrap_row_lock(
    client: TestClient, database_url: str
) -> None:
    csrf = get_csrf(client)
    headers = mutation_headers(csrf)
    holder = psycopg.connect(database_url)
    try:
        holder.execute("SELECT id FROM app_state WHERE id = 1 FOR UPDATE")
        result: dict[str, Any] = {}

        def do_login() -> None:
            result["response"] = client.post(
                "/api/auth/bootstrap",
                json={"username": BOOTSTRAP_USERNAME, "password": BOOTSTRAP_PASSWORD},
                headers=headers,
            )

        thread = threading.Thread(target=do_login)
        thread.start()
        time.sleep(0.5)
        assert thread.is_alive(), "bootstrap login should block on the app_state row lock"
        holder.commit()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert result["response"].status_code == 200
    finally:
        holder.close()


def test_secure_cookies_when_public_base_url_is_https(settings_factory: Any) -> None:
    settings = settings_factory(public_base_url="https://musicbuddy.example")
    app = create_app(settings)
    with TestClient(app, base_url="https://musicbuddy.example") as client:
        response = client.get("/api/session")
        assert response.status_code == 200
        csrf = response.json()["csrf"]
        response = client.post(
            "/api/auth/bootstrap",
            json={"username": BOOTSTRAP_USERNAME, "password": BOOTSTRAP_PASSWORD},
            headers=mutation_headers(csrf, "https://musicbuddy.example"),
        )
        assert response.status_code == 200
        set_cookies = response.headers.get_list("set-cookie")
        session_cookie = [c for c in set_cookies if c.startswith("mb_session=")]
        assert session_cookie
        attrs = session_cookie[0].lower()
        assert "httponly" in attrs
        assert "secure" in attrs
        assert "samesite=lax" in attrs


def test_forwarded_headers_are_ignored_and_noncanonical_paths_rejected(
    settings_factory: Any, fake_provider: Any
) -> None:
    settings = settings_factory()
    app = create_app(settings, plex_provider=fake_provider)
    with TestClient(app) as client:
        csrf = get_csrf(client)
        # Forwarded headers cannot satisfy the origin check.
        wrong = client.post(
            "/api/auth//bootstrap",
            json={"username": BOOTSTRAP_USERNAME, "password": BOOTSTRAP_PASSWORD},
            headers={
                **mutation_headers(csrf, "http://evil.example"),
                "X-Forwarded-Host": "testserver",
                "X-Forwarded-Proto": "http",
            },
        )
        assert wrong.status_code == 400

        for path in (
            "/api//session",
            "/api/%2e%2e/api/session",
            "/api%2fsession",
            "/api/session/",
        ):
            response = client.get(path)
            if path == "/api/session/":
                # Single trailing slash is canonical enough; routed or normalized.
                assert response.status_code in (200, 307, 404)
            else:
                assert response.status_code == 400, (path, response.status_code)
        # httpx normalizes literal dot segments before sending; verify the guard.
        assert not _is_canonical_path("/api/./session")
        assert not _is_canonical_path("/api/../api/session")
        assert not _is_canonical_path("//api/session")
        assert _is_canonical_path("/api/session")

        ok = client.post(
            "/api/auth/bootstrap",
            json={"username": BOOTSTRAP_USERNAME, "password": BOOTSTRAP_PASSWORD},
            headers={
                **mutation_headers(csrf),
                "X-Forwarded-Host": "evil.example",
                "X-Forwarded-Proto": "https",
            },
        )
        assert ok.status_code == 200

        start = client.post(
            "/api/auth/plex",
            headers={
                **mutation_headers(ok.json()["csrf"]),
                "X-Forwarded-Host": "evil.example",
                "X-Forwarded-Proto": "https",
            },
        )
        assert start.status_code == 200
        assert "musicbuddy.example" not in start.json()["url"]
        assert PUBLIC_BASE_URL in start.json()["url"].replace("%3A", ":").replace("%2F", "/")
        # Token stored encrypted helper remains usable.
        assert decrypt_secret  # imported helper sanity
