"""Plex artwork provider and image path validation."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx

from musicbuddy.core.config import Settings
from musicbuddy.providers.plex import PlexProviderError

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PATH_LENGTH = 512
_IMAGE_PATH_RE = re.compile(
    r"^/library/metadata/\d{1,12}/(?:thumb|art)(?:/\d{1,15})?$"
)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_DEFAULT_PORTS = {"http": 80, "https": 443}
_ALLOWED_TYPES = frozenset(
    {"image/jpeg", "image/png", "image/webp", "image/gif"}
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PlexImage:
    data: bytes
    content_type: str


@runtime_checkable
class PlexImageProvider(Protocol):
    async def fetch_image(self, path: str) -> PlexImage: ...


def _origin(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url.strip())
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        if scheme not in _DEFAULT_PORTS or not host:
            return None
        port = parts.port
    except ValueError:
        return None
    if port is None:
        port = _DEFAULT_PORTS[scheme]
    return scheme, host, port


def _has_rejected_chars(value: str) -> bool:
    return (
        "%" in value
        or "\\" in value
        or bool(_CONTROL_RE.search(value))
    )


def plex_image_path(raw: str, plex_url: str) -> str | None:
    """Return a validated Plex metadata image path for ``raw``, or ``None``."""
    if not isinstance(raw, str):
        return None
    if _has_rejected_chars(raw):
        return None
    value = raw.strip()
    if not value:
        return None
    if value.startswith("/"):
        if _IMAGE_PATH_RE.fullmatch(value) is None:
            return None
        return value
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if (
        parts.username is not None
        or parts.password is not None
        or "@" in parts.netloc
    ):
        return None
    if "#" in value:
        return None
    if parts.scheme.lower() not in _DEFAULT_PORTS:
        return None
    base = _origin(plex_url)
    origin = _origin(value)
    if base is None or origin is None or origin != base:
        return None
    path = parts.path
    if _IMAGE_PATH_RE.fullmatch(path) is None:
        return None
    return path


def _matches_magic(data: bytes, content_type: str) -> bool:
    if content_type == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if content_type == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if content_type == "image/webp":
        return (
            len(data) >= 12
            and data[:4] == b"RIFF"
            and data[8:12] == b"WEBP"
        )
    if content_type == "image/gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    return False


class PlexHttpImageProvider:
    """Fetch Plex artwork through the configured server with httpx."""

    def __init__(
        self,
        *,
        url: str,
        token: str,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._url = url.strip().rstrip("/")
        self._token = token.strip()
        self._client = client

    async def _fetch(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
    ) -> PlexImage:
        timeout = httpx.Timeout(connect=5.0, read=15.0, write=15.0, pool=5.0)
        async with client.stream(
            "GET",
            url,
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
        ) as response:
            if response.status_code < 200 or response.status_code >= 300:
                raise PlexProviderError(
                    f"Plex image request failed with status {response.status_code}"
                )
            encoding = response.headers.get("content-encoding")
            if encoding is not None and encoding.strip().lower() != "identity":
                raise PlexProviderError(
                    "Plex returned an unsupported content encoding"
                )
            raw_length = response.headers.get("content-length")
            if raw_length is not None:
                text = raw_length.strip()
                if text.isdigit() and int(text) > MAX_IMAGE_BYTES:
                    raise PlexProviderError("Plex image is too large")
            content_type = (
                response.headers.get("content-type", "")
                .split(";", 1)[0]
                .strip()
                .lower()
            )
            if content_type not in _ALLOWED_TYPES:
                raise PlexProviderError("Plex returned an invalid image type")
            data = bytearray()
            async for chunk in response.aiter_raw():
                if not chunk:
                    continue
                if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                    raise PlexProviderError("Plex image is too large")
                data.extend(chunk)
            payload = bytes(data)
            if not _matches_magic(payload, content_type):
                raise PlexProviderError(
                    "Plex image content does not match its type"
                )
            return PlexImage(data=payload, content_type=content_type)

    async def fetch_image(self, path: str) -> PlexImage:
        validated = plex_image_path(path, self._url)
        if validated is None:
            logger.warning("Plex image path rejected")
            raise PlexProviderError("Invalid Plex image path")
        url = f"{self._url}{validated}"
        headers = {
            "Accept": "image/*",
            "Accept-Encoding": "identity",
            "X-Plex-Token": self._token,
        }
        try:
            if self._client is not None:
                return await self._fetch(self._client, url, headers)
            async with httpx.AsyncClient() as client:
                return await self._fetch(client, url, headers)
        except PlexProviderError as exc:
            logger.warning("Plex image fetch failed for %s: %s", validated, exc)
            raise
        except httpx.HTTPError:
            logger.warning(
                "Plex image fetch failed for %s: Plex request error",
                validated,
            )
            raise PlexProviderError("Plex image request failed") from None


def image_provider_for(settings: Settings) -> PlexImageProvider | None:
    """Return a Plex image provider when PLEX_URL is configured."""
    url = settings.plex_url.strip()
    if not url:
        return None
    return PlexHttpImageProvider(url=url, token=settings.plex_token)


__all__ = [
    "MAX_IMAGE_BYTES",
    "PlexHttpImageProvider",
    "PlexImage",
    "PlexImageProvider",
    "image_provider_for",
    "plex_image_path",
]
