"""In-memory TIDAL source provider fake for tests and DEMO_MODE."""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from musicbuddy.providers.tidal.matching import (
    ArtistNameMatch,
    artist_name_key,
    artist_search_query,
    match_artist_rows,
)

_DEFAULT_ARTISTS: list[dict[str, str]] = [
    {"id": "1001", "name": "The Echoes"},
    {"id": "1002", "name": "Lumen Field"},
]

_DEFAULT_ALBUMS: list[dict[str, Any]] = [
    {
        "id": "2001",
        "title": "Northern Lights",
        "artist": "The Echoes",
        "artist_id": "1001",
        "cover": "https://resources.tidal.com/images/11111111-1111-1111-1111-111111111111/640x640.jpg",
        "date": "2024-03-15",
        "kind": "album",
        "popularity": 85,
        "year": 2024,
        "barcode": "0123456789012",
        "explicit": True,
        "quality": "HI_RES_LOSSLESS",
        "immersive": False,
        "deluxe": False,
        "tracks": [
            {
                "id": "3001",
                "title": "First Light",
                "artist": "The Echoes",
                "artists": ["The Echoes"],
                "disc": 1,
                "discs": 1,
                "track": 1,
                "isrc": "USAAA2400001",
            },
            {
                "id": "3002",
                "title": "Second Light",
                "artist": "The Echoes",
                "artists": ["The Echoes"],
                "disc": 1,
                "discs": 1,
                "track": 2,
                "isrc": "USAAA2400002",
            },
        ],
    },
    {
        "id": "2002",
        "title": "Open Skies",
        "artist": "Lumen Field",
        "artist_id": "1002",
        "cover": None,
        "date": "2022-09-02",
        "kind": "ep",
        "popularity": 60,
        "year": 2022,
        "barcode": None,
        "explicit": False,
        "quality": "LOSSLESS",
        "immersive": False,
        "deluxe": False,
        "tracks": [
            {
                "id": "3003",
                "title": "Daybreak",
                "artist": "Lumen Field",
                "artists": ["Lumen Field"],
                "disc": 1,
                "discs": 1,
                "track": 1,
                "isrc": "USBBB2200001",
            }
        ],
    },
]


def _summary(album: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": album["id"],
        "title": album["title"],
        "artist": album["artist"],
        "artist_id": album["artist_id"],
        "cover": album["cover"],
        "date": album["date"],
        "kind": album["kind"],
    }


def _detail(album: Mapping[str, Any]) -> dict[str, Any]:
    detail = _summary(album)
    detail.update(
        {
            "year": album["year"],
            "barcode": album["barcode"],
            "explicit": album["explicit"],
            "quality": album["quality"],
            "immersive": album["immersive"],
            "deluxe": album["deluxe"],
            "track_count": len(album["tracks"]),
            "tracks": copy.deepcopy(album["tracks"]),
        }
    )
    return detail


class FakeSourceProvider:
    """Deterministic in-memory implementation of the SourceProvider protocol."""

    def __init__(
        self,
        *,
        artists: list[dict[str, Any]] | None = None,
        albums: list[dict[str, Any]] | None = None,
        similars: Mapping[str, list[dict[str, Any]]] | None = None,
        artist_details: Mapping[str, dict[str, Any]] | None = None,
        favorites_by_user: Mapping[int, list[tuple[str, str | None, str | None]]]
        | None = None,
    ) -> None:
        self._artists = copy.deepcopy(artists if artists is not None else _DEFAULT_ARTISTS)
        self._albums = copy.deepcopy(albums if albums is not None else _DEFAULT_ALBUMS)
        self._similars = {
            str(key): copy.deepcopy(value) for key, value in (similars or {}).items()
        }
        self._artist_details = {
            str(key): copy.deepcopy(value)
            for key, value in (artist_details or {}).items()
        }
        self._favorites = {
            int(key): copy.deepcopy(value)
            for key, value in (favorites_by_user or {}).items()
        }
        self.downloads: list[tuple[str, Path]] = []

    def search(self, q: str) -> dict[str, Any]:
        query = q.strip().lower()
        if not query:
            return {"artists": [], "albums": []}
        artists = [
            {"id": artist["id"], "name": artist["name"]}
            for artist in self._artists
            if query in artist["name"].lower()
        ]
        albums = [
            _summary(album)
            for album in self._albums
            if query in album["title"].lower()
            or query in album["artist"].lower()
            or query in album.get("kind", "").lower()
        ]
        return {"artists": artists, "albums": albums}

    def _matching_artist_rows(self, name: str) -> list[dict[str, Any]]:
        key = artist_name_key(name)
        if not key:
            return []
        return [
            artist
            for artist in self._artists
            if isinstance(artist, Mapping)
            and isinstance(artist.get("name"), str)
            and artist_name_key(artist["name"]) == key
        ]

    def match_artist_name(
        self, name: str, mbid: str | None = None
    ) -> ArtistNameMatch:
        if not artist_search_query(name):
            return ArtistNameMatch(None, "no_match")
        return match_artist_rows(self._matching_artist_rows(name), name, mbid)

    def resolve_artist(self, name: str, mbid: str | None = None) -> str | None:
        wanted_mbid = (mbid or "").strip().lower()
        if wanted_mbid:
            for artist in self._artists:
                raw_mbid = artist.get("mbid") or artist.get("artist_mbid") or ""
                if str(raw_mbid).strip().lower() == wanted_mbid:
                    return str(artist["id"])
        if not artist_search_query(name):
            return None
        match = match_artist_rows(
            self._matching_artist_rows(name),
            name,
            mbid,
            strict_ids=False,
        )
        return match.tidal_id if match.reason == "matched" else None

    def similar_artists(
        self, artist_tidal_id: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        rows = self._similars.get(str(artist_tidal_id), [])
        return copy.deepcopy(rows[: max(0, limit)])

    def artist_details(
        self,
        artist_tidal_id: str,
        *,
        top_tracks_limit: int = 5,
        include_bio: bool = False,
    ) -> dict[str, Any] | None:
        key = str(artist_tidal_id)
        limit = max(0, top_tracks_limit)
        configured = self._artist_details.get(key)
        if configured is not None:
            result = copy.deepcopy(configured)
            raw_tracks = result.get("top_tracks")
            if isinstance(raw_tracks, list):
                result["top_tracks"] = raw_tracks[:limit]
            if include_bio:
                result.setdefault("bio", None)
            else:
                result["bio"] = None
            return result
        for artist in self._artists:
            if str(artist.get("id")) == key:
                return {
                    "name": str(artist.get("name") or ""),
                    "mbid": artist.get("mbid"),
                    "tidal_id": key,
                    "image": None,
                    "bio": None,
                    "top_tracks": [],
                    "tidal_url": f"https://tidal.com/browse/artist/{key}",
                }
        return None

    def top_album(
        self,
        artist_tidal_id: str,
        on_page: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        key = str(artist_tidal_id)
        best: Mapping[str, Any] | None = None
        best_popularity: float | None = None
        best_date = ""
        for album in self._albums:
            if str(album.get("artist_id")) != key:
                continue
            raw_popularity = album.get("popularity")
            if raw_popularity is None or isinstance(raw_popularity, bool):
                continue
            try:
                popularity = float(raw_popularity)
            except (TypeError, ValueError):
                continue
            if popularity == -1:
                continue
            release_date = str(album.get("date") or "")
            if (
                best is None
                or best_popularity is None
                or popularity > best_popularity
                or (popularity == best_popularity and release_date > best_date)
            ):
                best = album
                best_popularity = popularity
                best_date = release_date
        if on_page is not None:
            on_page()
        if best is None or best_popularity is None:
            return None
        popularity_value: int | float
        if best_popularity.is_integer():
            popularity_value = int(best_popularity)
        else:
            popularity_value = best_popularity
        return {
            "tidal_id": str(best["id"]),
            "title": str(best.get("title") or ""),
            "popularity": popularity_value,
        }

    def favorites(
        self, user_id: int, on_page: Callable[[], None] | None = None
    ) -> list[tuple[str, str | None, str | None]]:
        if on_page is not None:
            on_page()
        return copy.deepcopy(self._favorites.get(int(user_id), []))

    def discography(
        self,
        artist_id: str,
        *,
        on_page: Callable[[], None] | None = None,
    ) -> list[dict[str, Any]]:
        rows = [
            _summary(album)
            for album in self._albums
            if album["artist_id"] == artist_id
        ]
        if on_page is not None:
            on_page()
        return rows

    def album(self, album_id: str) -> dict[str, Any]:
        for album in self._albums:
            if album["id"] == album_id:
                return _detail(album)
        from musicbuddy.providers.tidal import TidalProviderError

        raise TidalProviderError(f"Unknown TIDAL album: {album_id}")

    def download(
        self,
        track_id: str,
        target: Path,
        *,
        on_bytes: Callable[[int], None] | None = None,
    ) -> None:
        destination = Path(target)
        destination.parent.mkdir(parents=True, exist_ok=True)
        payload = b"fLaC" + f":{track_id}\n".encode("ascii")
        with destination.open("wb") as handle:
            if on_bytes is not None:
                on_bytes(len(payload))
            handle.write(payload)
            handle.flush()
        self.downloads.append((str(track_id), destination))
