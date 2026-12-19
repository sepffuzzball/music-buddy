"""Shared safe HTTP fetch helpers.

These helpers only fetch over HTTPS from allowlisted hosts that resolve
exclusively to public IP addresses, follow redirects manually while validating
every hop, and cap the number of bytes read.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from sqlalchemy.orm import Session

from musicbuddy.core.limiter import (
    ProviderBlocked,
    Throttle,
    blocked_until,
    record_response,
)

ARTWORK_HOSTS = ("resources.tidal.com", "coverartarchive.org", "archive.org")

_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)


class FetchRejected(ValueError):
    """Raised when a URL or response is rejected by the safe fetch rules."""


def _check_blocked(engine: Any | None, provider: str) -> None:
    if engine is None:
        return
    db_engine = getattr(engine, "engine", engine)
    with Session(db_engine) as db:
        until = blocked_until(db, provider)
    if until is not None:
        raise ProviderBlocked(provider, until)


def _parse_retry_after(headers: Any) -> float | None:
    raw = headers.get("retry-after")
    if raw is None:
        raw = headers.get("Retry-After")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime

        parsed = parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return max(0.0, (parsed - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError):
        return None


def _record_response(
    engine: Any | None,
    provider: str,
    status: int,
    retry_after: float | None,
    started_at: datetime,
) -> datetime | None:
    if engine is None:
        return None
    return record_response(
        engine,
        provider,
        status,
        retry_after=retry_after,
        request_started_at=started_at,
    )


def resolve_host(host: str, port: int) -> tuple[str, ...]:
    """Resolve a hostname to its IP address strings.

    Tests can monkeypatch this function to avoid live DNS lookups.
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise FetchRejected(f"Unable to resolve host {host}") from exc
    addresses: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        address = str(sockaddr[0])
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise FetchRejected(f"Unable to resolve host {host}")
    return tuple(addresses)


def _parse_url(url: str) -> tuple[str, int]:
    if not isinstance(url, str):
        raise FetchRejected("Only HTTPS URLs are allowed")
    text = url.strip()
    if not text:
        raise FetchRejected("Only HTTPS URLs are allowed")
    parts = urlsplit(text)
    if parts.scheme.lower() != "https":
        raise FetchRejected("Only HTTPS URLs are allowed")
    if not parts.netloc:
        raise FetchRejected("URL is missing a host")
    try:
        host = parts.hostname
        port = parts.port or 443
    except ValueError as exc:
        raise FetchRejected("URL has an invalid host or port") from exc
    if not host:
        raise FetchRejected("URL is missing a host")
    host = host.lower().rstrip(".")
    if not host:
        raise FetchRejected("URL is missing a host")
    return host, port


def _host_allowed(host: str, allowed_hosts: tuple[str, ...]) -> bool:
    for allowed in allowed_hosts:
        candidate = str(allowed).strip().lower().rstrip(".")
        if not candidate:
            continue
        if host == candidate or host.endswith("." + candidate):
            return True
    return False


def _validate_url(url: str, allowed_hosts: tuple[str, ...]) -> str:
    host, port = _parse_url(url)
    if not _host_allowed(host, allowed_hosts):
        raise FetchRejected(f"Host is not allowed: {host}")
    addresses = resolve_host(host, port)
    if not addresses:
        raise FetchRejected(f"Unable to resolve host {host}")
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError as exc:
            raise FetchRejected(f"Host resolved to an invalid address: {host}") from exc
        if not ip.is_global:
            raise FetchRejected(f"Host resolves to a non-public address: {host}")
    return host


@contextmanager
def _open_checked_stream(
    client: httpx.Client,
    url: str,
    allowed_hosts: tuple[str, ...],
    *,
    headers: dict[str, str],
    timeout: float,
    engine: Any | None = None,
    provider: str = "tidal",
    admit: Callable[[], None] | None = None,
) -> Iterator[tuple[httpx.Response, str]]:
    current = url
    for redirect_count in range(_MAX_REDIRECTS + 1):
        _check_blocked(engine, provider)
        if admit is not None:
            admit()
        host = _validate_url(current, allowed_hosts)
        started_at = datetime.now(UTC)
        with client.stream(
            "GET",
            current,
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
        ) as response:
            retry_after = _parse_retry_after(response.headers)
            until = _record_response(
                engine,
                provider,
                response.status_code,
                retry_after,
                started_at,
            )
            if response.status_code == 429 or (
                500 <= response.status_code < 600 and retry_after is not None
            ):
                if until is None and engine is not None:
                    db_engine = getattr(engine, "engine", engine)
                    with Session(db_engine) as db:
                        until = blocked_until(db, provider)
                if until is not None:
                    raise ProviderBlocked(provider, until)
            if response.status_code in _REDIRECT_STATUSES:
                if redirect_count >= _MAX_REDIRECTS:
                    raise FetchRejected("Too many redirects")
                location = response.headers.get("location")
                if not location or not location.strip():
                    raise FetchRejected("Redirect is missing a Location header")
                current = urljoin(current, location.strip())
                continue
            yield response, host
            return
    raise FetchRejected("Too many redirects")


def _resource_identity(response: httpx.Response) -> str:
    etag = (response.headers.get("etag") or "").strip()
    if etag:
        return etag
    last_modified = (response.headers.get("last-modified") or "").strip()
    content_length = (response.headers.get("content-length") or "").strip()
    if last_modified and content_length:
        return f"{last_modified}|{content_length}"
    return ""


def _content_length(response: httpx.Response) -> int | None:
    raw = (response.headers.get("content-length") or "").strip()
    if not raw or not raw.isdigit():
        return None
    return int(raw)


def _require_success(response: httpx.Response, host: str) -> None:
    if response.status_code < 200 or response.status_code >= 300:
        raise FetchRejected(f"{host} returned HTTP {response.status_code}")


def _validate_resume(
    response: httpx.Response,
    *,
    host: str,
    offset: int,
    expected_identity: str | None,
) -> str:
    if response.status_code != 206:
        raise FetchRejected(f"{host} did not honor the range request")
    content_range = (response.headers.get("content-range") or "").strip()
    match = _CONTENT_RANGE_RE.match(content_range)
    if match is None or int(match.group(1)) != offset:
        raise FetchRejected(f"{host} returned an invalid Content-Range")
    identity = _resource_identity(response)
    if not expected_identity or not identity or identity != expected_identity:
        raise FetchRejected(f"{host} resource identity changed during resume")
    return identity


def _check_length(content_length: int | None, *, offset: int, max_bytes: int, host: str) -> None:
    if max_bytes < 0:
        raise FetchRejected("max_bytes must not be negative")
    if content_length is not None and offset + content_length > max_bytes:
        raise FetchRejected(f"{host} response exceeds the size limit")


def fetch_bytes(
    url: str,
    *,
    allowed_hosts: tuple[str, ...],
    max_bytes: int,
    timeout: float = 30.0,
    client: httpx.Client | None = None,
    throttle: Throttle | None = None,
    engine: Any | None = None,
    provider: str = "tidal",
    admit: Callable[[], None] | None = None,
    on_bytes: Callable[[int], None] | None = None,
) -> bytes:
    """Fetch a small URL body into memory after validating every hop."""
    owns_client = client is None
    http = client or httpx.Client(timeout=timeout, follow_redirects=False)
    try:
        try:
            with _open_checked_stream(
                http,
                url,
                allowed_hosts,
                headers={},
                timeout=timeout,
                engine=engine,
                provider=provider,
                admit=admit,
            ) as (response, host):
                _require_success(response, host)
                _check_length(
                    _content_length(response), offset=0, max_bytes=max_bytes, host=host
                )
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    if chunk:
                        if on_bytes is not None:
                            on_bytes(len(chunk))
                        if throttle is not None:
                            throttle.consume(len(chunk))
                        total += len(chunk)
                        if total > max_bytes:
                            raise FetchRejected(f"{host} response exceeds the size limit")
                        chunks.append(chunk)
                return b"".join(chunks)
        except httpx.HTTPError:
            raise FetchRejected("HTTP request failed") from None
    finally:
        if owns_client:
            http.close()


def stream_to_file(
    url: str,
    target: Path,
    *,
    allowed_hosts: tuple[str, ...],
    max_bytes: int,
    offset: int = 0,
    expected_identity: str | None = None,
    timeout: float = 60.0,
    client: httpx.Client | None = None,
    on_identity: Callable[[str], None] | None = None,
    throttle: Throttle | None = None,
    engine: Any | None = None,
    provider: str = "tidal",
    admit: Callable[[], None] | None = None,
    on_bytes: Callable[[int], None] | None = None,
) -> str:
    """Stream a URL body into ``target`` and return its resource identity.

    With ``offset > 0`` the existing file must already contain exactly
    ``offset`` bytes, a Range request is sent, and the response must be a 206
    with a matching Content-Range start and an identity equal to
    ``expected_identity``.
    """
    if offset < 0:
        raise FetchRejected("offset must not be negative")
    destination = Path(target)
    if offset > 0:
        try:
            current_size = destination.stat().st_size
        except OSError as exc:
            raise FetchRejected("Resume target is missing") from exc
        if current_size != offset:
            raise FetchRejected("Resume target size does not match offset")

    headers: dict[str, str] = {}
    if offset > 0:
        headers["Range"] = f"bytes={offset}-"

    owns_client = client is None
    http = client or httpx.Client(timeout=timeout, follow_redirects=False)
    try:
        try:
            with _open_checked_stream(
                http,
                url,
                allowed_hosts,
                headers=headers,
                timeout=timeout,
                engine=engine,
                provider=provider,
                admit=admit,
            ) as (response, host):
                if offset > 0:
                    identity = _validate_resume(
                        response,
                        host=host,
                        offset=offset,
                        expected_identity=expected_identity,
                    )
                else:
                    _require_success(response, host)
                    identity = _resource_identity(response)
                _check_length(
                    _content_length(response),
                    offset=offset,
                    max_bytes=max_bytes,
                    host=host,
                )
                if on_identity is not None:
                    on_identity(identity)
                mode = "ab" if offset > 0 else "wb"
                total = offset
                try:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    handle = destination.open(mode)
                except OSError as exc:
                    raise FetchRejected("Unable to write download file") from exc
                with handle:
                    for chunk in response.iter_bytes():
                        if not chunk:
                            continue
                        if on_bytes is not None:
                            on_bytes(len(chunk))
                        if throttle is not None:
                            throttle.consume(len(chunk))
                        total += len(chunk)
                        if total > max_bytes:
                            raise FetchRejected(
                                f"{host} response exceeds the size limit"
                            )
                        try:
                            handle.write(chunk)
                        except OSError as exc:
                            raise FetchRejected("Unable to write download file") from exc
                    try:
                        handle.flush()
                        os.fsync(handle.fileno())
                    except OSError as exc:
                        raise FetchRejected("Unable to write download file") from exc
                return identity
        except httpx.HTTPError:
            raise FetchRejected("HTTP request failed") from None
    finally:
        if owns_client:
            http.close()


__all__ = [
    "ARTWORK_HOSTS",
    "FetchRejected",
    "fetch_bytes",
    "resolve_host",
    "stream_to_file",
]
