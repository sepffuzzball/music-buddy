"""Plex library scan and confirmation through python-plexapi (INT-09, INT-10)."""

from __future__ import annotations

import posixpath
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from musicbuddy.core.config import Settings
from musicbuddy.providers.plex import PlexProviderError


def _normalize_plex_path(value: str | Path) -> str:
    text = str(value).strip().replace("\\", "/")
    if not text:
        return ""
    return posixpath.normpath(text)


def _path_within(path: str, root: str) -> bool:
    normalized_path = _normalize_plex_path(path)
    normalized_root = _normalize_plex_path(root)
    if not normalized_path or not normalized_root:
        return False
    if normalized_root == "/":
        return normalized_path.startswith("/")
    return normalized_path == normalized_root or normalized_path.startswith(
        normalized_root + "/"
    )


def _join_posix(root: str, relative: str) -> str:
    base = root.replace("\\", "/").rstrip("/")
    rel = relative.replace("\\", "/").lstrip("/")
    if not base:
        return rel
    if base == "/":
        return f"/{rel}"
    return f"{base}/{rel}" if rel else base


@runtime_checkable
class PlexLibraryProvider(Protocol):
    def scan_album(self, path: Path) -> None: ...

    def confirm_album(
        self, path: Path, *, title: str, artist: str | None = None
    ) -> bool: ...

    def list_tracks(self) -> Iterator[dict[str, Any]]: ...


class PlexApiLibraryProvider:
    """Partial scan and confirmation for one Plex music section."""

    def __init__(
        self,
        *,
        url: str,
        token: str,
        section: str,
        timeout: float = 30.0,
        confirm_attempts: int = 10,
        confirm_interval: float = 1.0,
        library_path: str | Path = "",
        plex_library_path: str | Path = "",
    ) -> None:
        self._url = url
        self._token = token
        self._section = section.strip()
        self._timeout = timeout
        self._confirm_attempts = max(1, confirm_attempts)
        self._confirm_interval = max(0.0, confirm_interval)
        self._library_path = str(library_path).strip()
        plex_text = str(plex_library_path).strip()
        self._plex_library_path = plex_text or self._library_path
        self._server: Any | None = None

    def _to_plex_path(self, path: Path) -> Path:
        raw = str(path)
        if not self._plex_library_path:
            return path
        if _path_within(raw, self._plex_library_path):
            return path
        if not self._library_path:
            return path
        try:
            relative = (
                Path(raw)
                .resolve(strict=False)
                .relative_to(Path(self._library_path).resolve(strict=False))
            )
        except (OSError, ValueError):
            return path
        mapped = _join_posix(self._plex_library_path, relative.as_posix())
        return Path(mapped)

    def _get_server(self) -> Any:
        if self._server is None:
            from plexapi.server import PlexServer

            server_factory: Any = PlexServer
            try:
                self._server = server_factory(
                    self._url, self._token, timeout=self._timeout
                )
            except Exception:
                raise PlexProviderError("Unable to connect to Plex server") from None
        return self._server

    def _get_section(self) -> Any:
        server = self._get_server()
        try:
            if self._section.isdigit():
                try:
                    return server.library.sectionByID(int(self._section))
                except Exception:
                    pass
            return server.library.section(self._section)
        except Exception:
            raise PlexProviderError("Plex library section not found") from None

    def scan_album(self, path: Path) -> None:
        section = self._get_section()
        plex_path = self._to_plex_path(Path(path))
        try:
            section.update(path=_normalize_plex_path(plex_path))
        except Exception:
            raise PlexProviderError("Plex partial scan failed") from None

    def confirm_album(
        self, path: Path, *, title: str, artist: str | None = None
    ) -> bool:
        target = _normalize_plex_path(self._to_plex_path(Path(path)))
        for attempt in range(self._confirm_attempts):
            if self._album_present(target, title):
                return True
            if attempt + 1 < self._confirm_attempts and self._confirm_interval > 0:
                time.sleep(self._confirm_interval)
        return False

    def list_tracks(self) -> Iterator[dict[str, Any]]:
        section = self._get_section()
        try:
            tracks = section.all(libtype="track")
        except Exception:
            raise PlexProviderError("Plex library track listing failed") from None
        for track in tracks:
            rating_key = getattr(track, "ratingKey", None)
            if rating_key is None:
                continue
            locations = getattr(track, "locations", None) or []
            for location in locations:
                if isinstance(location, str) and location:
                    yield {"rating_key": str(rating_key), "file": location}

    def _album_present(self, target: str, title: str) -> bool:
        section = self._get_section()
        try:
            albums = section.search(title=title, libtype="album")
        except Exception:
            raise PlexProviderError("Plex library search failed") from None
        for album in albums:
            try:
                tracks = album.tracks()
            except Exception:
                continue
            for track in tracks:
                locations = getattr(track, "locations", None)
                if not locations:
                    continue
                for location in locations:
                    if not isinstance(location, str) or not location:
                        continue
                    if _path_within(location, target):
                        return True
        return False


def list_tracks(settings: Settings) -> Iterator[dict[str, Any]]:
    """Yield Plex music tracks as ``{"rating_key", "file"}`` dictionaries."""
    provider = library_provider_for(settings)
    if provider is None:
        return
    yield from provider.list_tracks()


def library_provider_for(settings: Settings) -> PlexLibraryProvider | None:
    """Return a Plex library provider when Plex is configured."""
    url = settings.plex_url.strip()
    token = settings.plex_token.strip()
    section = settings.plex_section.strip()
    if not (url and token and section):
        return None
    return PlexApiLibraryProvider(
        url=url,
        token=token,
        section=section,
        library_path=settings.library_path,
        plex_library_path=settings.plex_library_path,
    )


__all__ = [
    "PlexApiLibraryProvider",
    "PlexLibraryProvider",
    "library_provider_for",
    "list_tracks",
]
