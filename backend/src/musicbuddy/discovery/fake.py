"""Deterministic fakes for discovery providers and tests."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from musicbuddy.discovery.scoring import artist_key
from musicbuddy.discovery.sources import (
    ArtistInfo,
    SeedArtist,
    SimilarArtist,
)
from musicbuddy.listening.rules import normalize_text


class FakeSimilarSource:
    """In-memory similar-artist source keyed by seed key, id or normalized name."""

    def __init__(
        self,
        name: str,
        mapping: dict[str, list[SimilarArtist]] | None = None,
        *,
        requires_mbid: bool = False,
    ) -> None:
        self.name = name
        self.requires_mbid = requires_mbid
        self._mapping = mapping or {}

    def _lookup_keys(self, seed: SeedArtist) -> list[str]:
        keys = [seed.key]
        if seed.mbid:
            keys.append(seed.mbid)
            keys.append(f"mbid:{seed.mbid}")
        if seed.tidal_id:
            keys.append(seed.tidal_id)
            keys.append(f"tidal:{seed.tidal_id}")
        normalized = normalize_text(seed.name)
        if normalized:
            keys.append(f"name:{normalized}")
            keys.append(normalized)
        return keys

    def similar(self, seed: SeedArtist, limit: int = 50) -> list[SimilarArtist]:
        for key in self._lookup_keys(seed):
            found = self._mapping.get(key)
            if found is not None:
                return list(found[:limit])
        return []


class FakeEnricher:
    """In-memory enricher keyed by MBID, TIDAL id, key or normalized name."""

    def __init__(self, artists: dict[str, ArtistInfo] | None = None) -> None:
        self._artists = artists or {}

    def enrich(
        self, name: str, mbid: str | None, tidal_id: str | None
    ) -> ArtistInfo | None:
        keys: list[str] = []
        if mbid:
            keys.extend([mbid, f"mbid:{mbid}"])
        if tidal_id:
            keys.extend([tidal_id, f"tidal:{tidal_id}"])
        keys.append(artist_key(mbid, tidal_id, name))
        normalized = normalize_text(name)
        if normalized:
            keys.extend([normalized, f"name:{normalized}"])
        keys.append(name)
        for key in keys:
            if key in self._artists:
                return self._artists[key]
        return None


class FakeFavorites:
    """In-memory TIDAL favorites keyed by user id."""

    def __init__(
        self,
        favorites: dict[int, list[tuple[str, str | None, str | None]]] | None = None,
    ) -> None:
        self._favorites = favorites or {}

    def favorites(
        self,
        user_id: int,
        on_page: Callable[[], None] | None = None,
    ) -> list[tuple[str, str | None, str | None]]:
        if on_page is not None:
            on_page()
        return list(self._favorites.get(user_id, []))


class FakeCatalog:
    """In-memory TIDAL catalog keyed by artist name/MBID and TIDAL artist id."""

    def __init__(
        self,
        artists: dict[str, str] | None = None,
        albums: dict[str, list[dict[str, Any]] | dict[str, Any]] | None = None,
    ) -> None:
        self._artists = artists or {}
        self._albums = albums or {}

    def resolve_artist(self, name: str, mbid: str | None) -> str | None:
        keys: list[str] = []
        if mbid:
            keys.extend([mbid, f"mbid:{mbid}"])
        normalized = normalize_text(name)
        if normalized:
            keys.extend([normalized, f"name:{normalized}"])
        keys.append(name)
        for key in keys:
            if key in self._artists:
                return self._artists[key]
        return None

    def top_album(
        self,
        artist_tidal_id: str,
        on_page: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        if on_page is not None:
            on_page()
        raw = self._albums.get(artist_tidal_id)
        if raw is None:
            return None
        if isinstance(raw, dict):
            return dict(raw)
        if not raw:
            return None
        best = max(raw, key=lambda album: float(album.get("popularity") or 0))
        return dict(best)


__all__ = ["FakeCatalog", "FakeEnricher", "FakeFavorites", "FakeSimilarSource"]
