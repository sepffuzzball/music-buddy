"""In-memory ListenBrainz fake for tests and DEMO_MODE."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any

from musicbuddy.discovery.sources import SeedArtist, SimilarArtist

_ARTIST_KEYS = ("artist_mbids", "artist_mbid", "artist_mbid_list")


class FakeListenBrainzSimilarSource:
    """In-memory ListenBrainz Labs similar-artist fake keyed by seed MBID."""

    name: str = "listenbrainz"
    requires_mbid: bool = True

    def __init__(
        self, mapping: Mapping[str, list[SimilarArtist]] | None = None
    ) -> None:
        self._mapping: dict[str, list[SimilarArtist]] = {
            str(key).strip().lower(): list(rows)
            for key, rows in (mapping or {}).items()
        }

    def similar(self, seed: SeedArtist, limit: int = 50) -> list[SimilarArtist]:
        mbid = (seed.mbid or "").strip().lower()
        if not mbid:
            return []
        return [
            SimilarArtist(
                name=row.name,
                mbid=row.mbid,
                tidal_id=row.tidal_id,
                similarity=row.similarity,
                source="listenbrainz",
            )
            for row in self._mapping.get(mbid, [])[: max(0, limit)]
        ]


class FakeListenBrainzProvider:
    """Deterministic fresh releases, token validation and listen submission fake."""

    def __init__(
        self,
        releases_by_artist: dict[str, list[dict[str, Any]]] | None = None,
        *,
        tokens: Mapping[str, str] | None = None,
        submit_error: Exception | None = None,
        fail_after: int | None = None,
    ) -> None:
        source = releases_by_artist or {}
        self._releases: dict[str, list[dict[str, Any]]] = {
            str(key).strip().lower(): copy.deepcopy(list(rows))
            for key, rows in source.items()
        }
        self.tokens: dict[str, str] = dict(tokens) if tokens is not None else {}
        self.submit_error = submit_error
        self.fail_after = fail_after
        self.submitted: list[dict[str, Any]] = []
        self.validated: list[str] = []

    def fresh_releases(self, artist_mbid: str | None = None) -> list[dict[str, Any]]:
        if artist_mbid is None:
            combined: list[dict[str, Any]] = []
            for key, rows in self._releases.items():
                for row in rows:
                    item = copy.deepcopy(row)
                    if not any(item.get(name) for name in _ARTIST_KEYS):
                        item["artist_mbids"] = [key]
                    combined.append(item)
            return combined
        key = artist_mbid.strip().lower()
        if not key:
            return []
        return copy.deepcopy(self._releases.get(key, []))

    def validate_token(self, token: str) -> str | None:
        stripped = token.strip()
        self.validated.append(stripped)
        return self.tokens.get(stripped)

    def submit_listens(
        self,
        token: str,
        listens: Sequence[Mapping[str, Any]],
        listen_type: str = "single",
    ) -> None:
        items = [copy.deepcopy(dict(item)) for item in listens]
        if self.fail_after is not None and len(self.submitted) >= self.fail_after:
            if self.submit_error is not None:
                raise self.submit_error
            raise RuntimeError("submit failed")
        self.submitted.append(
            {
                "token": token.strip(),
                "listen_type": listen_type,
                "listens": items,
            }
        )
        if self.submit_error is not None:
            raise self.submit_error


__all__ = ["FakeListenBrainzProvider", "FakeListenBrainzSimilarSource"]
