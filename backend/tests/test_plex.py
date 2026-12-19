from __future__ import annotations

from typing import Any

import httpx
import psycopg
import pytest
import respx
from conftest import get_csrf, mutation_headers, parse_plex_auth_url
from fastapi.testclient import TestClient

from musicbuddy.core.security import decrypt_secret
from musicbuddy.main import create_app
from musicbuddy.providers.plex import PlexAccount, PlexHttpProvider, PlexProviderError


async def test_http_provider_strong_pin_headers_and_user() -> None:
    provider = PlexHttpProvider()
    client_id = "flow-client-id"
    with respx.mock(assert_all_called=False) as mock:
        create_route = mock.post("https://plex.tv/api/v2/pins").mock(
            return_value=httpx.Response(200, json={"id": 42, "code": "abcd"})
        )
        get_route = mock.get("https://plex.tv/api/v2/pins/42").mock(
            return_value=httpx.Response(
                200, json={"id": 42, "code": "abcd", "authToken": "plex-token-123"}
            )
        )
        user_route = mock.get("https://plex.tv/api/v2/user").mock(
            return_value=httpx.Response(
                200, json={"id": 111, "username": "Alice", "email": "a@example.test"}
            )
        )

        pin = await provider.create_pin(client_id)
        assert pin.pin_id == 42
        assert pin.code == "abcd"
        assert pin.auth_token is None

        fetched = await provider.get_pin(42, client_id)
        assert fetched.auth_token == "plex-token-123"

        account = await provider.get_account("plex-token-123", client_id)
        assert account == PlexAccount(id=111, username="Alice", email="a@example.test")

        assert create_route.called
        create_request = create_route.calls[0].request
        assert create_request.method == "POST"
        assert create_request.url.params["strong"] == "true"
        assert create_request.headers["X-Plex-Product"] == "MusicBuddy"
        assert create_request.headers["X-Plex-Client-Identifier"] == client_id
        assert "X-Plex-Token" not in create_request.headers

        get_request = get_route.calls[0].request
        assert get_request.headers["X-Plex-Client-Identifier"] == client_id
        assert get_request.headers["X-Plex-Product"] == "MusicBuddy"

        user_request = user_route.calls[0].request
        assert user_request.headers["X-Plex-Client-Identifier"] == client_id
        assert user_request.headers["X-Plex-Product"] == "MusicBuddy"
        assert user_request.headers["X-Plex-Token"] == "plex-token-123"


async def test_http_provider_errors_do_not_leak_token() -> None:
    provider = PlexHttpProvider()
    with respx.mock:
        respx.get("https://plex.tv/api/v2/user").mock(
            return_value=httpx.Response(401, json={"error": "denied"})
        )
        with pytest.raises(PlexProviderError) as excinfo:
            await provider.get_account("super-secret-token", "client")
        assert "super-secret-token" not in str(excinfo.value)
        assert "401" in str(excinfo.value)

    with respx.mock:
        respx.post("https://plex.tv/api/v2/pins").mock(
            return_value=httpx.Response(200, json={"no_id": True})
        )
        with pytest.raises(PlexProviderError):
            await provider.create_pin("client")

    with respx.mock:
        respx.post("https://plex.tv/api/v2/pins").mock(
            return_value=httpx.Response(500, text="oops")
        )
        with pytest.raises(PlexProviderError):
            await provider.create_pin("client")


def test_respx_full_plex_login_flow_encrypts_token(
    settings_factory: Any, database_url: str
) -> None:
    settings = settings_factory()
    provider = PlexHttpProvider()
    app = create_app(settings, plex_provider=provider)

    with respx.mock(assert_all_called=False) as mock:
        create_route = mock.post("https://plex.tv/api/v2/pins").mock(
            return_value=httpx.Response(200, json={"id": 555, "code": "wxyz"})
        )
        get_route = mock.get("https://plex.tv/api/v2/pins/555").mock(
            return_value=httpx.Response(
                200, json={"id": 555, "code": "wxyz", "authToken": "plex-secret-token"}
            )
        )
        user_route = mock.get("https://plex.tv/api/v2/user").mock(
            return_value=httpx.Response(200, json={"id": 111, "username": "Alice"})
        )

        with TestClient(app) as client:
            csrf = get_csrf(client)
            start = client.post("/api/auth/plex", headers=mutation_headers(csrf))
            assert start.status_code == 200
            auth = parse_plex_auth_url(start.json()["url"])
            assert auth["code"] == "wxyz"

            callback = client.get(
                f"/auth/plex/callback?state={auth['state']}",
                follow_redirects=False,
            )
            assert callback.status_code == 302
            assert callback.headers["location"] == "/"
            assert "plex-secret-token" not in callback.text
            assert "plex-secret-token" not in str(callback.headers)

            session = client.get("/api/session")
            assert session.status_code == 200
            payload = session.json()
            assert payload["user"] == {
                "id": payload["user"]["id"],
                "name": "Alice",
                "role": "admin",
                "theme": "system",
            }

        assert create_route.called and get_route.called and user_route.called
        pin_create_id = create_route.calls[0].request.headers["X-Plex-Client-Identifier"]
        pin_get_id = get_route.calls[0].request.headers["X-Plex-Client-Identifier"]
        user_get_id = user_route.calls[0].request.headers["X-Plex-Client-Identifier"]
        assert pin_create_id == pin_get_id == user_get_id == auth["client_id"]
        assert user_route.calls[0].request.headers["X-Plex-Token"] == "plex-secret-token"
        assert create_route.calls[0].request.url.params["strong"] == "true"

    with psycopg.connect(database_url) as conn:
        row = conn.execute(
            "SELECT plex_token_encrypted, role, auth_source FROM users WHERE plex_account_id = 111"
        ).fetchone()
    assert row is not None
    encrypted, role, auth_source = row
    assert role == "admin"
    assert auth_source == "plex"
    assert encrypted != "plex-secret-token"
    assert decrypt_secret(encrypted, settings.app_key) == "plex-secret-token"
