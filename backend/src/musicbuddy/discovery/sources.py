"""Discovery provider interfaces and value objects (INT-16, INT-17, DIS-02)."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

SourceName = Literal["listenbrainz", "lastfm", "tidal"]


@dataclass(frozen=True)
class SeedArtist:
    """A seed artist weighted from listens or favorites.

    ``weight`` is normalized to (0, 1] and ``plays`` is the raw play count in
    the discovery window.
    """

    key: str
    name: str
    mbid: str | None
    tidal_id: str | None
    weight: float
    plays: int
    favorite: bool = False
    tidal_ids_seen: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SimilarArtist:
    """One similar-artist result from a provider, before merging."""

    name: str
    mbid: str | None
    tidal_id: str | None
    similarity: float
    source: SourceName


@dataclass
class ArtistInfo:
    """Enriched artist metadata for feed cards (DIS-06)."""

    name: str
    mbid: str | None
    tidal_id: str | None
    image: str | None
    genres: list[str]
    top_tracks: list[dict[str, Any]]
    listeners: int | None
    tidal_url: str | None


class SimilarSource(Protocol):
    """A provider of similar artists for a seed.

    Implementations should raise ``musicbuddy.core.limiter.ProviderBlocked``
    when the provider is backed off or paused.
    """

    name: str
    requires_mbid: bool

    def similar(self, seed: SeedArtist, limit: int = 50) -> list[SimilarArtist]: ...


class ArtistEnricher(Protocol):
    """Enrich an artist with image, genres, top tracks and popularity."""

    def enrich(
        self, name: str, mbid: str | None, tidal_id: str | None
    ) -> ArtistInfo | None: ...


class FavoritesSource(Protocol):
    """Return a person's TIDAL favorites as (name, mbid, tidal_id) rows."""

    def favorites(
        self,
        user_id: int,
        on_page: Callable[[], None] | None = None,
    ) -> list[tuple[str, str | None, str | None]]: ...


class CatalogSource(Protocol):
    """Resolve TIDAL artist ids and pick an artist's most popular album."""

    def resolve_artist(self, name: str, mbid: str | None) -> str | None: ...

    def top_album(
        self,
        artist_tidal_id: str,
        on_page: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None: ...


def call_with_on_page(
    method: Callable[..., Any],
    *args: Any,
    on_page: Callable[[], None] | None = None,
) -> Any:
    """Call a provider paginator with ``on_page`` when its signature supports it."""
    try:
        signature = inspect.signature(method)
    except (TypeError, ValueError):
        return method(*args)
    params = signature.parameters
    accepts = "on_page" in params or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )
    if accepts:
        return method(*args, on_page=on_page)
    return method(*args)


@dataclass
class DiscoveryProviders:
    """Providers used by the discovery refresh, feed actions and auto-add."""

    similar: list[SimilarSource] = field(default_factory=list)
    enricher: ArtistEnricher | None = None
    favorites: FavoritesSource | None = None
    catalog: CatalogSource | None = None


__all__ = [
    "ArtistEnricher",
    "ArtistInfo",
    "CatalogSource",
    "DiscoveryProviders",
    "FavoritesSource",
    "SeedArtist",
    "SimilarArtist",
    "SimilarSource",
    "SourceName",
    "call_with_on_page",
]
