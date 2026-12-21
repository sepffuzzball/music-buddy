from __future__ import annotations

from typing import Any

import httpx
import psycopg
import pytest
import respx
from conftest import (
    bootstrap_login,
    get_csrf,
    mutation_headers,
    parse_plex_auth_url,
)
from fastapi.testclient import TestClient

from musicbuddy.core.security import decrypt_secret, utcnow
from musicbuddy.db.listening import NowPlaying
from musicbuddy.main import create_app
from musicbuddy.providers.plex import (
    MAX_IMAGE_BYTES,
    PlexAccount,
    PlexHttpImageProvider,
    PlexHttpProvider,
    PlexProviderError,
    plex_image_path,
)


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
                "avatar": None,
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


@pytest.mark.parametrize(
    ("raw", "plex_url", "expected"),
    [
        (
            "/library/metadata/1/thumb/2",
            "http://plex.test:32400",
            "/library/metadata/1/thumb/2",
        ),
        (
            "/library/metadata/123456789012/art",
            "http://plex.test:32400",
            "/library/metadata/123456789012/art",
        ),
        (
            "/library/metadata/1/art/123456789012345",
            "http://plex.test:32400",
            "/library/metadata/1/art/123456789012345",
        ),
        (
            "http://plex.test:32400/library/metadata/1/thumb/2?X-Plex-Token=secret",
            "http://plex.test:32400",
            "/library/metadata/1/thumb/2",
        ),
        (
            "http://plex.test/library/metadata/1/art/2?width=300",
            "http://plex.test:80",
            "/library/metadata/1/art/2",
        ),
        (
            "HTTP://PLEX.TEST:32400/library/metadata/7/thumb",
            "http://plex.test:32400",
            "/library/metadata/7/thumb",
        ),
        (
            "/library/metadata/1/thumb/2?width=300",
            "http://plex.test:32400",
            None,
        ),
        (
            "/photo/:/transcode?width=1",
            "http://plex.test:32400",
            None,
        ),
        (
            "/photo/metadata/1/thumb/2",
            "http://plex.test:32400",
            None,
        ),
        (
            "/library/metadata/1/photo/2",
            "http://plex.test:32400",
            None,
        ),
        (
            "/library/metadata/1/thumb/2%20",
            "http://plex.test:32400",
            None,
        ),
        (
            "/library/metadata/1/thumb/%32",
            "http://plex.test:32400",
            None,
        ),
        (
            "/library/metadata/1/thumb/2#frag",
            "http://plex.test:32400",
            None,
        ),
        (
            "/library/metadata/1/thumb/",
            "http://plex.test:32400",
            None,
        ),
        (
            "/library/metadata/1/thumb/2/",
            "http://plex.test:32400",
            None,
        ),
        (
            "/library/metadata/1234567890123/thumb/2",
            "http://plex.test:32400",
            None,
        ),
        (
            "/library/metadata/1/thumb/1234567890123456",
            "http://plex.test:32400",
            None,
        ),
        (
            "/library/metadata/x/thumb/2",
            "http://plex.test:32400",
            None,
        ),
        (
            "/library/metadata/1/thumb/2\n",
            "http://plex.test:32400",
            None,
        ),
        (
            "/library/metadata/1/thumb/2\x00",
            "http://plex.test:32400",
            None,
        ),
        (
            "\\library\\metadata\\1\\thumb\\2",
            "http://plex.test:32400",
            None,
        ),
        (
            "//evil/library/metadata/1/thumb/2",
            "http://plex.test:32400",
            None,
        ),
        (
            "http://plex@evil/library/metadata/1/thumb/2",
            "http://plex.test:32400",
            None,
        ),
        (
            "http://plex@plex.test:32400/library/metadata/1/thumb/2",
            "http://plex.test:32400",
            None,
        ),
        (
            "http://user:pass@plex.test:32400/library/metadata/1/thumb/2",
            "http://plex.test:32400",
            None,
        ),
        (
            "http://plex.test:32401/library/metadata/1/thumb/2",
            "http://plex.test:32400",
            None,
        ),
        (
            "https://plex.test:32400/library/metadata/1/thumb/2",
            "http://plex.test:32400",
            None,
        ),
        (
            "http://plex.test:32400/library/metadata/1/thumb/2#frag",
            "http://plex.test:32400",
            None,
        ),
        (
            "http://plex.test:32400/library/metadata/1/thumb/2%20",
            "http://plex.test:32400",
            None,
        ),
        (
            "http://plex.test:32400/photo/x",
            "http://plex.test:32400",
            None,
        ),
        (
            "ftp://plex.test/library/metadata/1/thumb/2",
            "http://plex.test:32400",
            None,
        ),
        (
            "/library/metadata/1/thumb/2?X-Plex-Token=abc",
            "http://plex.test:32400",
            None,
        ),
        ("", "http://plex.test:32400", None),
        ("/other/x", "http://plex.test:32400", None),
        ("library/metadata/1/thumb/2", "http://plex.test:32400", None),
    ],
)
def test_plex_image_path_validation(
    raw: str, plex_url: str, expected: str | None
) -> None:
    assert plex_image_path(raw, plex_url) == expected


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


async def test_http_image_provider_fetches_with_token_header() -> None:
    provider = PlexHttpImageProvider(
        url="http://plex.test:32400/", token="secret-token"
    )
    png = b"\x89PNG\r\n\x1a\nimage-bytes"
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(
            "http://plex.test:32400/library/metadata/1/thumb/2"
        ).mock(
            return_value=httpx.Response(
                200,
                content=png,
                headers={
                    "content-type": "image/png",
                    "content-encoding": "identity",
                },
            )
        )
        image = await provider.fetch_image("/library/metadata/1/thumb/2")
        assert image.data == png
        assert image.content_type == "image/png"
        assert route.called
        request = route.calls[0].request
        assert request.headers["X-Plex-Token"] == "secret-token"
        assert request.headers["Accept-Encoding"] == "identity"
        assert request.headers["Accept"] == "image/*"
        assert "secret-token" not in str(request.url)


async def test_http_image_provider_validates_path_and_strips_query() -> None:
    provider = PlexHttpImageProvider(
        url="http://plex.test:32400", token="secret-token"
    )
    png = b"\x89PNG\r\n\x1a\nimage-bytes"
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(
            "http://plex.test:32400/library/metadata/1/thumb/2"
        ).mock(
            return_value=httpx.Response(
                200, content=png, headers={"content-type": "image/png"}
            )
        )
        image = await provider.fetch_image(
            "http://plex.test:32400/library/metadata/1/thumb/2?X-Plex-Token=evil"
        )
        assert image.data == png
        assert route.called
        assert "X-Plex-Token=evil" not in str(route.calls[0].request.url)

    with respx.mock(assert_all_called=False):
        with pytest.raises(PlexProviderError):
            await provider.fetch_image("/library/metadata/1/thumb/2?width=300")


@pytest.mark.parametrize(
    ("content_type", "payload"),
    [
        ("image/jpeg", b"\xff\xd8\xffjpeg-bytes"),
        ("image/png", b"\x89PNG\r\n\x1a\npng-bytes"),
        (
            "image/webp",
            b"RIFF\x00\x00\x00\x00WEBPwebp-bytes",
        ),
        ("image/gif", b"GIF89agif-bytes"),
    ],
)
async def test_http_image_provider_accepts_supported_images(
    content_type: str, payload: bytes
) -> None:
    provider = PlexHttpImageProvider(
        url="http://plex.test:32400", token="secret-token"
    )
    with respx.mock(assert_all_called=False) as mock:
        mock.get("http://plex.test:32400/library/metadata/1/thumb/2").mock(
            return_value=httpx.Response(
                200, content=payload, headers={"content-type": content_type}
            )
        )
        image = await provider.fetch_image("/library/metadata/1/thumb/2")
        assert image.content_type == content_type
        assert image.data == payload


async def test_http_image_provider_rejects_bad_content_and_size(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = PlexHttpImageProvider(
        url="http://plex.test:32400", token="secret-token"
    )
    path = "/library/metadata/1/thumb/2"
    query_path = (
        f"http://plex.test:32400{path}?X-Plex-Token=query-other-token"
    )
    with caplog.at_level("WARNING"):
        with respx.mock:
            respx.get(
                "http://plex.test:32400/library/metadata/1/thumb/2"
            ).mock(
                return_value=httpx.Response(
                    200,
                    content=b"<html>",
                    headers={"content-type": "text/html"},
                )
            )
            with pytest.raises(PlexProviderError) as excinfo:
                await provider.fetch_image(query_path)
            assert "secret-token" not in str(excinfo.value)
        assert "secret-token" not in caplog.text
        assert "query-other-token" not in caplog.text
        assert path in caplog.text

    with respx.mock:
        respx.get(
            "http://plex.test:32400/library/metadata/1/thumb/2"
        ).mock(
            return_value=httpx.Response(
                200,
                content=b"<svg></svg>",
                headers={"content-type": "image/svg+xml"},
            )
        )
        with pytest.raises(PlexProviderError):
            await provider.fetch_image(path)

    with respx.mock:
        respx.get(
            "http://plex.test:32400/library/metadata/1/thumb/2"
        ).mock(
            return_value=httpx.Response(
                200,
                content=b"not-a-png",
                headers={"content-type": "image/png"},
            )
        )
        with pytest.raises(PlexProviderError):
            await provider.fetch_image(path)

    with respx.mock:
        respx.get(
            "http://plex.test:32400/library/metadata/1/thumb/2"
        ).mock(
            return_value=httpx.Response(
                302,
                headers={
                    "location": "http://plex.test:32400/library/metadata/1/thumb/3"
                },
            )
        )
        with pytest.raises(PlexProviderError):
            await provider.fetch_image(path)

    with respx.mock:
        respx.get(
            "http://plex.test:32400/library/metadata/1/thumb/2"
        ).mock(
            return_value=httpx.Response(
                200,
                content=b"\x89PNG\r\n\x1a\n",
                headers={
                    "content-type": "image/png",
                    "content-length": str(MAX_IMAGE_BYTES + 1),
                },
            )
        )
        with pytest.raises(PlexProviderError):
            await provider.fetch_image(path)

    oversized = _ChunkStream(
        [b"\x89PNG\r\n\x1a\n", b"x" * (1024 * 1024)] * 8
        + [b"x" * (1024 * 1024 + 1)]
    )
    with respx.mock:
        respx.get(
            "http://plex.test:32400/library/metadata/1/thumb/2"
        ).mock(
            return_value=httpx.Response(
                200,
                headers={"content-type": "image/png"},
                stream=oversized,
            )
        )
        with pytest.raises(PlexProviderError):
            await provider.fetch_image(path)

    with respx.mock:
        respx.get(
            "http://plex.test:32400/library/metadata/1/thumb/2"
        ).mock(
            return_value=httpx.Response(
                200,
                headers={
                    "content-type": "image/png",
                    "content-encoding": "gzip",
                },
                stream=_ChunkStream([b"\x89PNG\r\n\x1a\n"]),
            )
        )
        with pytest.raises(PlexProviderError):
            await provider.fetch_image(path)


def test_now_playing_cover_route_proxies_plex_token_never_leaks(
    settings_factory: Any,
) -> None:
    settings = settings_factory(
        plex_url="http://plex.test:32400",
        plex_token="super-secret-token",
    )
    app = create_app(settings)
    png = b"\x89PNG\r\n\x1a\nroute-cover"
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(
            "http://plex.test:32400/library/metadata/1/thumb/2"
        ).mock(
            return_value=httpx.Response(
                200, content=png, headers={"content-type": "image/png"}
            )
        )
        with TestClient(app) as client:
            bootstrap_login(client)
            with app.state.session_factory() as db:
                row = NowPlaying(
                    user_id=None,
                    server_account_id=None,
                    source="plex_webhook",
                    player_key="route-cover",
                    client="plexamp",
                    artist="Artist",
                    track="Track",
                    cover=(
                        "http://plex.test:32400/library/metadata/1/thumb/2"
                        "?X-Plex-Token=stored-secret-token"
                    ),
                    state="playing",
                    position_ms=0,
                    duration_ms=200_000,
                    updated_at=utcnow(),
                )
                db.add(row)
                db.commit()
                row_id = int(row.id)
            listing = client.get("/api/now-playing")
            assert listing.status_code == 200, listing.text
            assert "stored-secret-token" not in listing.text
            assert listing.json()["items"][0]["cover"] == (
                f"/api/now-playing/{row_id}/cover"
            )
            response = client.get(f"/api/now-playing/{row_id}/cover")
            assert response.status_code == 200, response.text
            assert response.content == png
            assert response.headers["content-type"] == "image/png"
            assert response.headers["cache-control"] == "private, max-age=300"
            assert response.headers["x-content-type-options"] == "nosniff"
            assert "super-secret-token" not in response.content.decode("latin-1")
            assert "super-secret-token" not in str(response.headers)
            assert "stored-secret-token" not in str(response.headers)
        assert route.called
        request = route.calls[0].request
        assert request.headers["X-Plex-Token"] == "super-secret-token"
        assert "super-secret-token" not in str(request.url)
        assert "stored-secret-token" not in str(request.url)
