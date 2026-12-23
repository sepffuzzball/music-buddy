"""Plex avatar fetching, validation, caching and the user avatar route."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import socket
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import anyio
import httpx
from fastapi import APIRouter, HTTPException, Request, Response

from musicbuddy.core.config import Settings
from musicbuddy.db.models import User

AVATAR_TIMEOUT_SECONDS = 5.0
AVATAR_DNS_TIMEOUT_SECONDS = 3.0
AVATAR_MAX_BYTES = 1024 * 1024
AVATAR_MAX_REDIRECTS = 3
AVATAR_CACHE_TTL_SECONDS = 24 * 60 * 60
AVATAR_CACHE_MAX_ENTRIES = 512
AVATAR_CACHE_MAX_BYTES = 32 * 1024 * 1024
AVATAR_BROWSER_CACHE_CONTROL = "private, max-age=3600"
ALLOWED_CONTENT_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp"}
)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CGNAT_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")

AddressResolver = Callable[[str, int], Awaitable[Iterable[str]]]

router = APIRouter()


class AvatarError(RuntimeError):
    """Raised when an avatar cannot be fetched or validated."""


@dataclass(frozen=True)
class AvatarImage:
    data: bytes
    content_type: str


def thumb_hash(thumb: str) -> str:
    return hashlib.sha256(thumb.encode("utf-8")).hexdigest()


def avatar_path(user_id: int, thumb: str | None) -> str | None:
    if not thumb:
        return None
    return f"/api/users/{user_id}/avatar?v={thumb_hash(thumb)[:12]}"


def is_allowed_avatar_url(url: object) -> bool:
    """Return True for https URLs on port 443 for plex.tv or its subdomains."""
    if not isinstance(url, str) or not url:
        return False
    if "\\" in url or any(ord(char) < 0x20 or char == " " for char in url):
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return False
    if parts.scheme.lower() != "https":
        return False
    if port is not None and port != 443:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if not host:
        return False
    return host == "plex.tv" or host.endswith(".plex.tv")


async def _default_resolver(host: str, port: int) -> list[str]:
    """Resolve a hostname to its IP address strings using getaddrinfo."""
    loop = asyncio.get_running_loop()
    infos = await asyncio.wait_for(
        loop.getaddrinfo(host, port, type=socket.SOCK_STREAM),
        timeout=AVATAR_DNS_TIMEOUT_SECONDS,
    )
    addresses: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        address = str(sockaddr[0]).strip()
        if address:
            addresses.append(address)
    return addresses


def _is_public_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """Return True when an IP is globally routable public unicast space."""
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is not None:
            return _is_public_address(mapped)
        six_to_four = address.sixtofour
        if six_to_four is not None:
            return _is_public_address(six_to_four)
    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ):
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return address not in _CGNAT_NETWORK
    return True


class AvatarFetcher:
    """Fetch avatars server-side with an allowlist and a small in-process cache."""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        resolver: AddressResolver = _default_resolver,
        clock: Callable[[], float] = time.monotonic,
        cache_ttl: float = AVATAR_CACHE_TTL_SECONDS,
        cache_max: int = AVATAR_CACHE_MAX_ENTRIES,
        cache_max_bytes: int = AVATAR_CACHE_MAX_BYTES,
    ) -> None:
        self._client = client
        self._resolver = resolver
        self._clock = clock
        self._cache_ttl = cache_ttl
        self._cache_max = cache_max
        self._cache_max_bytes = cache_max_bytes
        self._cache_bytes = 0
        self._cache: OrderedDict[tuple[int, str], tuple[float, AvatarImage]] = (
            OrderedDict()
        )

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    @property
    def cache_bytes(self) -> int:
        return self._cache_bytes

    def clear_cache(self) -> None:
        self._cache.clear()
        self._cache_bytes = 0

    def _drop(self, key: tuple[int, str]) -> None:
        entry = self._cache.pop(key, None)
        if entry is not None:
            self._cache_bytes -= len(entry[1].data)

    async def get(self, user_id: int, thumb: str) -> AvatarImage:
        key = (user_id, thumb_hash(thumb))
        now = self._clock()
        cached = self._cache.get(key)
        if cached is not None:
            expires_at, image = cached
            if expires_at > now:
                self._cache.move_to_end(key)
                return image
            self._drop(key)

        image = await self._fetch(thumb)
        existing = self._cache.get(key)
        if existing is not None:
            self._cache_bytes -= len(existing[1].data)
        self._cache[key] = (self._clock() + self._cache_ttl, image)
        self._cache_bytes += len(image.data)
        self._cache.move_to_end(key)
        while self._cache and (
            len(self._cache) > self._cache_max
            or self._cache_bytes > self._cache_max_bytes
        ):
            oldest = next(iter(self._cache))
            self._drop(oldest)
        return image

    async def _resolve_public_address(self, host: str, port: int) -> str:
        try:
            resolved = await asyncio.wait_for(
                self._resolver(host, port),
                timeout=AVATAR_DNS_TIMEOUT_SECONDS,
            )
            raw_addresses = list(resolved)
        except (OSError, UnicodeError, TimeoutError):
            raise AvatarError("Unable to resolve avatar host") from None
        if not raw_addresses:
            raise AvatarError("Unable to resolve avatar host")
        validated: list[str] = []
        for raw in raw_addresses:
            try:
                address = ipaddress.ip_address(str(raw).strip())
            except ValueError:
                raise AvatarError("Invalid avatar address") from None
            if not _is_public_address(address):
                raise AvatarError("Avatar destination is not public")
            validated.append(str(address))
        return validated[0]

    async def _fetch(self, url: str) -> AvatarImage:
        client = self._client
        try:
            if client is not None:
                return await self._fetch_with_client(client, url)
            async with httpx.AsyncClient(trust_env=False) as owned:
                return await self._fetch_with_client(owned, url)
        except httpx.HTTPError:
            raise AvatarError("Avatar request failed") from None

    async def _fetch_with_client(
        self, client: httpx.AsyncClient, url: str
    ) -> AvatarImage:
        current = url
        redirects = 0
        timeout = httpx.Timeout(AVATAR_TIMEOUT_SECONDS)
        while True:
            if not is_allowed_avatar_url(current):
                raise AvatarError("Invalid avatar URL")
            host = (urlsplit(current).hostname or "").lower()
            address = await self._resolve_public_address(host, 443)
            try:
                pinned_url = httpx.URL(current).copy_with(host=address)
            except (ValueError, httpx.InvalidURL):
                raise AvatarError("Invalid avatar URL") from None
            async with client.stream(
                "GET",
                pinned_url,
                headers={
                    "Accept": "image/*",
                    "Accept-Encoding": "identity",
                    "Host": host,
                },
                timeout=timeout,
                follow_redirects=False,
                extensions={"sni_hostname": host},
            ) as response:
                if response.status_code in _REDIRECT_STATUSES:
                    location = (response.headers.get("location") or "").strip()
                    if redirects >= AVATAR_MAX_REDIRECTS or not location:
                        raise AvatarError("Invalid avatar redirect")
                    redirects += 1
                    try:
                        next_url = urljoin(current, location)
                    except ValueError:
                        raise AvatarError("Invalid avatar redirect") from None
                    if not is_allowed_avatar_url(next_url):
                        raise AvatarError("Invalid avatar redirect")
                    current = next_url
                    continue
                if response.status_code < 200 or response.status_code >= 300:
                    raise AvatarError("Avatar request failed")
                encoding = response.headers.get("content-encoding")
                if encoding is not None and encoding.strip().lower() != "identity":
                    raise AvatarError("Unsupported avatar encoding")
                content_type = (
                    response.headers.get("content-type", "")
                    .split(";", 1)[0]
                    .strip()
                    .lower()
                )
                if content_type not in ALLOWED_CONTENT_TYPES:
                    raise AvatarError("Invalid avatar content type")
                raw_length = response.headers.get("content-length")
                if raw_length is not None:
                    length = raw_length.strip()
                    if length.isdigit() and int(length) > AVATAR_MAX_BYTES:
                        raise AvatarError("Avatar is too large")
                if response.is_stream_consumed:
                    payload = response.content
                    if len(payload) > AVATAR_MAX_BYTES:
                        raise AvatarError("Avatar is too large")
                else:
                    data = bytearray()
                    async for chunk in response.aiter_raw():
                        if not chunk:
                            continue
                        if len(data) + len(chunk) > AVATAR_MAX_BYTES:
                            raise AvatarError("Avatar is too large")
                        data.extend(chunk)
                    payload = bytes(data)
                return AvatarImage(data=payload, content_type=content_type)


@router.get("/api/users/{user_id}/avatar")
async def get_user_avatar(user_id: int, request: Request) -> Response:
    settings: Settings = request.app.state.settings
    if settings.demo_mode:
        raise HTTPException(status_code=404, detail="Avatar not found")

    from musicbuddy.api.auth import _require_user, db_session

    def load_user_thumb() -> tuple[int, str]:
        with db_session(request) as db:
            _require_user(request, db)
            user = db.get(User, user_id)
            if user is None or user.disabled or not user.plex_thumb:
                raise HTTPException(status_code=404, detail="Avatar not found")
            return int(user.id), user.plex_thumb

    cache_user_id, thumb = await anyio.to_thread.run_sync(load_user_thumb)

    fetcher: AvatarFetcher = request.app.state.avatar_fetcher
    try:
        image = await fetcher.get(cache_user_id, thumb)
    except AvatarError:
        raise HTTPException(status_code=404, detail="Avatar not found") from None

    etag = '"' + hashlib.sha256(image.data).hexdigest() + '"'
    return Response(
        content=image.data,
        media_type=image.content_type,
        headers={
            "Cache-Control": AVATAR_BROWSER_CACHE_CONTROL,
            "X-Content-Type-Options": "nosniff",
            "ETag": etag,
        },
    )


__all__ = [
    "ALLOWED_CONTENT_TYPES",
    "AVATAR_CACHE_MAX_BYTES",
    "AVATAR_CACHE_MAX_ENTRIES",
    "AVATAR_CACHE_TTL_SECONDS",
    "AVATAR_BROWSER_CACHE_CONTROL",
    "AVATAR_DNS_TIMEOUT_SECONDS",
    "AVATAR_MAX_BYTES",
    "AVATAR_MAX_REDIRECTS",
    "AVATAR_TIMEOUT_SECONDS",
    "AvatarError",
    "AvatarFetcher",
    "AvatarImage",
    "avatar_path",
    "is_allowed_avatar_url",
    "router",
    "thumb_hash",
]
