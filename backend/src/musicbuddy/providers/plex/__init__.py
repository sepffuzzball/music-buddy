"""Plex provider interface and httpx implementation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import httpx

PLEX_BASE_URL = "https://plex.tv"
PLEX_PRODUCT = "MusicBuddy"


class PlexProviderError(RuntimeError):
    """Raised when Plex cannot complete a provider operation."""


@dataclass(frozen=True)
class PlexPin:
    pin_id: int
    code: str
    auth_token: str | None = None


@dataclass(frozen=True)
class PlexAccount:
    id: int
    username: str
    email: str | None = None
    thumb: str | None = None


@runtime_checkable
class PlexProvider(Protocol):
    async def create_pin(self, client_identifier: str) -> PlexPin: ...

    async def get_pin(self, pin_id: int, client_identifier: str) -> PlexPin: ...

    async def get_account(self, token: str, client_identifier: str) -> PlexAccount: ...


def _parse_pin(data: Any) -> PlexPin:
    if not isinstance(data, dict):
        raise PlexProviderError("Invalid Plex PIN response")
    try:
        pin_id = int(data["id"])
        code = str(data["code"])
    except (KeyError, TypeError, ValueError):
        raise PlexProviderError("Invalid Plex PIN response") from None
    raw_token = data.get("authToken") or data.get("auth_token")
    token = str(raw_token) if raw_token else None
    return PlexPin(pin_id=pin_id, code=code, auth_token=token)


def _parse_account(data: Any) -> PlexAccount:
    if not isinstance(data, dict):
        raise PlexProviderError("Invalid Plex user response")
    raw_id = data.get("id")
    if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)):
        raise PlexProviderError("Invalid Plex account ID")
    try:
        account_id = int(raw_id)
    except ValueError:
        raise PlexProviderError("Invalid Plex account ID") from None
    if account_id <= 0:
        raise PlexProviderError("Invalid Plex account ID")
    username = data.get("username") or data.get("title") or data.get("email")
    if not isinstance(username, str) or not username:
        username = f"Plex {account_id}"
    email = data.get("email")
    raw_thumb = data.get("thumb")
    thumb = (
        raw_thumb.strip()
        if isinstance(raw_thumb, str) and raw_thumb.strip()
        else None
    )
    return PlexAccount(
        id=account_id,
        username=username,
        email=str(email) if isinstance(email, str) and email else None,
        thumb=thumb,
    )


class PlexHttpProvider:
    """Plex PIN/OAuth provider backed by https://plex.tv with httpx."""

    def __init__(
        self,
        *,
        base_url: str = PLEX_BASE_URL,
        product: str = PLEX_PRODUCT,
        timeout: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._product = product
        self._timeout = timeout
        self._client = client

    def _headers(self, client_identifier: str, *, token: str | None = None) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "X-Plex-Product": self._product,
            "X-Plex-Client-Identifier": client_identifier,
        }
        if token is not None:
            headers["X-Plex-Token"] = token
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        client_identifier: str,
        token: str | None = None,
        params: dict[str, str] | None = None,
    ) -> Any:
        url = f"{self._base_url}{path}"
        headers = self._headers(client_identifier, token=token)
        try:
            if self._client is not None:
                response = await self._client.request(
                    method, url, headers=headers, params=params, timeout=self._timeout
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.request(method, url, headers=headers, params=params)
            if response.status_code < 200 or response.status_code >= 300:
                raise PlexProviderError(f"Plex request failed with status {response.status_code}")
            return response.json()
        except PlexProviderError:
            raise
        except (httpx.HTTPError, ValueError):
            raise PlexProviderError("Plex request failed") from None

    async def create_pin(self, client_identifier: str) -> PlexPin:
        data = await self._request(
            "POST",
            "/api/v2/pins",
            client_identifier=client_identifier,
            params={"strong": "true"},
        )
        return _parse_pin(data)

    async def get_pin(self, pin_id: int, client_identifier: str) -> PlexPin:
        data = await self._request(
            "GET",
            f"/api/v2/pins/{pin_id}",
            client_identifier=client_identifier,
        )
        return _parse_pin(data)

    async def get_account(self, token: str, client_identifier: str) -> PlexAccount:
        data = await self._request(
            "GET",
            "/api/v2/user",
            client_identifier=client_identifier,
            token=token,
        )
        return _parse_account(data)


from musicbuddy.providers.plex.fake import (  # noqa: E402
    FakePlexImageProvider,
    FakePlexProvider,
)
from musicbuddy.providers.plex.image import (  # noqa: E402
    MAX_IMAGE_BYTES,
    PlexHttpImageProvider,
    PlexImage,
    PlexImageProvider,
    image_provider_for,
    plex_image_path,
)

__all__ = [
    "MAX_IMAGE_BYTES",
    "FakePlexImageProvider",
    "FakePlexProvider",
    "PlexAccount",
    "PlexHttpImageProvider",
    "PlexHttpProvider",
    "PlexImage",
    "PlexImageProvider",
    "PlexPin",
    "PlexProvider",
    "PlexProviderError",
    "image_provider_for",
    "plex_image_path",
]
