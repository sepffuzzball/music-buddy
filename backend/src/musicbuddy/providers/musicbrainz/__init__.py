"""MusicBrainz metadata provider with shared Postgres cache and rate limit.

The provider uses ISRC and name/duration lookups to resolve recording MBIDs and
barcode lookups to resolve release MBIDs (INT-13, INT-15). Responses are cached
in PostgreSQL so the web and worker processes share the cache. Outbound
requests are spaced across processes with the shared per-host token bucket.
Transient MusicBrainz failures (429/502/503/504 and timeouts/connect errors)
are retried with backoff before raising.
"""

from __future__ import annotations

import json
import math
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

import httpx
from sqlalchemy import Engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from musicbuddy.core import limiter, settings_store
from musicbuddy.core.config import Settings

MUSICBRAINZ_DURATION_TOLERANCE_SECONDS = 5.0
PROJECT_URL = "https://github.com/sepffuzzball/music-buddy"
_RETRY_STATUS_CODES = frozenset({429, 502, 503, 504})
_MAX_ATTEMPTS = 5
_RETRY_BACKOFF_SECONDS = (2.0, 4.0, 8.0, 16.0)
_MAX_RETRY_AFTER_SECONDS = 60.0
_MAX_RETRY_JITTER_SECONDS = 0.5


class MusicBrainzProviderError(RuntimeError):
    """Raised when MusicBrainz cannot complete a provider operation."""


@dataclass(frozen=True)
class RecordingMatch:
    """Result of a MusicBrainz recording lookup."""

    mbid: str | None
    matched_by: str | None = None
    title: str = ""
    artist: str = ""
    duration: float | None = None


@runtime_checkable
class MusicBrainzProvider(Protocol):
    def match_recording(
        self,
        *,
        isrc: str | None,
        title: str,
        artist: str,
        duration: float | None,
    ) -> RecordingMatch: ...

    def lookup_release_by_barcode(self, barcode: str) -> str | None: ...

    def release_groups(self, artist_mbid: str) -> list[dict[str, Any]]: ...

    def release(self, mbid: str) -> dict[str, Any] | None: ...

    def artist_genres(self, artist_mbid: str) -> list[str]: ...

    def ping(self) -> None: ...


def user_agent(version: str) -> str:
    """Descriptive User-Agent required by MusicBrainz (INT-15)."""
    return f"MusicBuddy/{version} ( {PROJECT_URL} )"


def _retry_after_seconds(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return min(max(value, 0.0), _MAX_RETRY_AFTER_SECONDS)


def _parse_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _recording_artists(recording: dict[str, Any]) -> list[str]:
    names: list[str] = []
    credits = recording.get("artist-credit")
    if isinstance(credits, list):
        for credit in credits:
            if not isinstance(credit, dict):
                continue
            name = credit.get("name")
            artist = credit.get("artist")
            if not name and isinstance(artist, dict):
                name = artist.get("name")
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
    return names


def _recording_artist_text(recording: dict[str, Any]) -> str:
    return " ".join(_recording_artists(recording)) or "\u0000"


def _pick_recording(
    recordings: list[Any],
    *,
    title: str,
    artist: str,
    duration: float | None,
) -> dict[str, Any] | None:
    wanted_title = title.strip().casefold()
    wanted_artist = artist.strip().casefold()
    best: dict[str, Any] | None = None
    best_score: tuple[int, int, int] | None = None
    for raw in recordings:
        if not isinstance(raw, dict):
            continue
        mbid = raw.get("id")
        if not isinstance(mbid, str) or not mbid:
            continue
        candidate_title = str(raw.get("title") or "").strip().casefold()
        candidate_artists = [name.casefold() for name in _recording_artists(raw)]
        candidate_duration = _parse_float(raw.get("length"))
        if candidate_duration is not None:
            candidate_duration = candidate_duration / 1000.0

        if duration is not None and candidate_duration is not None:
            if (
                abs(candidate_duration - duration)
                > max(MUSICBRAINZ_DURATION_TOLERANCE_SECONDS, duration * 0.03)
            ):
                continue

        title_score = 2 if candidate_title == wanted_title else 0
        artist_score = 0
        if wanted_artist:
            if wanted_artist in candidate_artists:
                artist_score = 2
            elif any(wanted_artist in name for name in candidate_artists):
                artist_score = 1
        duration_score = 0
        if duration is not None and candidate_duration is not None:
            difference = abs(candidate_duration - duration)
            if difference <= 1.0:
                duration_score = 2
            elif difference <= 3.0:
                duration_score = 1
        score = (title_score + artist_score, title_score, duration_score)
        if best_score is None or score > best_score:
            best = raw
            best_score = score
    return best


class MusicBrainzClient:
    """Synchronous MusicBrainz client backed by httpx and shared Postgres state."""

    def __init__(
        self,
        session: Session,
        settings: Settings,
        *,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 10.0,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._session = session
        self._settings = settings
        self._base_url = settings.musicbrainz_url.rstrip("/")
        self._headers = {
            "Accept": "application/json",
            "User-Agent": user_agent(settings.version),
        }
        self._owns_client = client is None
        if client is None:
            self._client = httpx.Client(
                timeout=timeout,
                headers=self._headers,
                transport=transport,
            )
        else:
            self._client = client
        self._sleep = sleep
        self._now = now
        self._schema_ready = False

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> MusicBrainzClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _engine(self) -> Engine:
        bind = self._session.get_bind()
        if isinstance(bind, Engine):
            return bind
        if isinstance(bind, Connection):
            return bind.engine
        raise MusicBrainzProviderError("Database session is not bound to an engine")

    def _ensure_schema(self) -> None:
        if self._schema_ready:
            return
        engine = self._engine()
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS musicbrainz_cache (
                        cache_key TEXT PRIMARY KEY,
                        payload JSONB NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                    """
                )
            )
        self._schema_ready = True

    def _cache_get(self, key: str) -> Any | None:
        self._ensure_schema()
        engine = self._engine()
        with engine.connect() as conn:
            raw = conn.execute(
                text("SELECT payload::text FROM musicbrainz_cache WHERE cache_key = :key"),
                {"key": key},
            ).scalar_one_or_none()
        if raw is None:
            return None
        try:
            return json.loads(str(raw))
        except ValueError:
            return None

    def _cache_set(self, key: str, payload: Any) -> None:
        self._ensure_schema()
        engine = self._engine()
        encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO musicbrainz_cache (cache_key, payload)
                    VALUES (:key, CAST(:payload AS jsonb))
                    ON CONFLICT (cache_key) DO UPDATE
                    SET payload = EXCLUDED.payload, created_at = now()
                    """
                ),
                {"key": key, "payload": encoded},
            )

    def _acquire_rate_slot(self) -> None:
        """Reserve a request slot through the shared per-host limiter (INT-15)."""

        def clock() -> datetime:
            return datetime.fromtimestamp(float(self._now()), UTC)

        app_settings = settings_store.load(self._session)
        limiter.acquire(
            self._engine(),
            "musicbrainz.org",
            rate=float(app_settings.musicbrainz_rps),
            burst=1,
            sleep=self._sleep,
            now=clock,
        )

    def _sleep_before_retry(self, attempt: int, response: httpx.Response | None) -> None:
        retry_after = _retry_after_seconds(response) if response is not None else None
        if retry_after is not None:
            delay = retry_after
        else:
            delay = _RETRY_BACKOFF_SECONDS[attempt - 1]
        self._sleep(delay + random.uniform(0.0, _MAX_RETRY_JITTER_SECONDS))

    def _get_json(self, cache_key: str, path: str, params: dict[str, str]) -> Any:
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        url = f"{self._base_url}{path}"
        last_failure = "request failed"
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            self._acquire_rate_slot()
            try:
                response = self._client.get(url, params=params, headers=self._headers)
            except (httpx.TimeoutException, httpx.ConnectError):
                last_failure = "timeout or connect error"
                if attempt < _MAX_ATTEMPTS:
                    self._sleep_before_retry(attempt, None)
                    continue
                break
            except httpx.HTTPError:
                raise MusicBrainzProviderError("MusicBrainz request failed") from None
            if response.status_code in _RETRY_STATUS_CODES:
                last_failure = f"status {response.status_code}"
                if attempt < _MAX_ATTEMPTS:
                    self._sleep_before_retry(attempt, response)
                    continue
                break
            if response.status_code == 404:
                payload: Any = {}
            elif response.status_code < 200 or response.status_code >= 300:
                raise MusicBrainzProviderError(
                    f"MusicBrainz request failed with status {response.status_code}"
                )
            else:
                try:
                    payload = response.json()
                except ValueError:
                    raise MusicBrainzProviderError("Invalid MusicBrainz response") from None
            self._cache_set(cache_key, payload)
            return payload
        raise MusicBrainzProviderError(
            f"MusicBrainz request failed with {last_failure} after {_MAX_ATTEMPTS} attempts"
        )

    @staticmethod
    def _escape(query_term: str) -> str:
        return query_term.replace("\\", "\\\\").replace('"', '\\"')

    def match_recording(
        self,
        *,
        isrc: str | None,
        title: str,
        artist: str,
        duration: float | None,
    ) -> RecordingMatch:
        normalized_isrc = (isrc or "").strip().upper()
        if normalized_isrc:
            payload = self._get_json(
                f"recording:isrc:{normalized_isrc}",
                "/ws/2/recording",
                {"query": f"isrc:{self._escape(normalized_isrc)}", "fmt": "json", "limit": "10"},
            )
            recordings = payload.get("recordings") if isinstance(payload, dict) else None
            if isinstance(recordings, list):
                chosen = _pick_recording(
                    recordings, title=title, artist=artist, duration=duration
                )
                if chosen is None:
                    for raw in recordings:
                        if isinstance(raw, dict):
                            mbid = raw.get("id")
                            if isinstance(mbid, str) and mbid:
                                chosen = raw
                                break
                if chosen is not None:
                    length = _parse_float(chosen.get("length"))
                    return RecordingMatch(
                        mbid=str(chosen["id"]),
                        matched_by="isrc",
                        title=str(chosen.get("title") or ""),
                        artist=_recording_artist_text(chosen).replace("\u0000", ""),
                        duration=length / 1000.0 if length is not None else None,
                    )

        terms: list[str] = []
        normalized_title = title.strip()
        if normalized_title:
            terms.append(f'recording:"{self._escape(normalized_title)}"')
        normalized_artist = artist.strip()
        if normalized_artist:
            terms.append(f'artist:"{self._escape(normalized_artist)}"')
        if not terms:
            return RecordingMatch(mbid=None)
        cache_key = (
            f"recording:search:{normalized_title.casefold()}|"
            f"{normalized_artist.casefold()}|{duration if duration is not None else ''}"
        )
        payload = self._get_json(
            cache_key,
            "/ws/2/recording",
            {"query": " AND ".join(terms), "fmt": "json", "limit": "10"},
        )
        recordings = payload.get("recordings") if isinstance(payload, dict) else None
        if not isinstance(recordings, list):
            return RecordingMatch(mbid=None)
        chosen = _pick_recording(recordings, title=title, artist=artist, duration=duration)
        if chosen is None:
            return RecordingMatch(mbid=None)
        length = _parse_float(chosen.get("length"))
        return RecordingMatch(
            mbid=str(chosen["id"]),
            matched_by="name_duration",
            title=str(chosen.get("title") or ""),
            artist=_recording_artist_text(chosen).replace("\u0000", ""),
            duration=length / 1000.0 if length is not None else None,
        )

    def lookup_release_by_barcode(self, barcode: str) -> str | None:
        normalized = (barcode or "").strip()
        if not normalized:
            return None
        payload = self._get_json(
            f"release:barcode:{normalized}",
            "/ws/2/release",
            {"query": f"barcode:{self._escape(normalized)}", "fmt": "json", "limit": "5"},
        )
        releases = payload.get("releases") if isinstance(payload, dict) else None
        if isinstance(releases, list):
            for raw in releases:
                if isinstance(raw, dict):
                    mbid = raw.get("id")
                    if isinstance(mbid, str) and mbid:
                        return mbid
        return None

    def release_groups(self, artist_mbid: str) -> list[dict[str, Any]]:
        normalized = (artist_mbid or "").strip()
        if not normalized:
            return []
        payload = self._get_json(
            f"release-group:artist:{normalized}",
            "/ws/2/release-group",
            {"artist": normalized, "fmt": "json", "limit": "100"},
        )
        groups = payload.get("release-groups") if isinstance(payload, dict) else None
        if not isinstance(groups, list):
            return []
        result: list[dict[str, Any]] = []
        for raw in groups:
            if not isinstance(raw, dict):
                continue
            group_id = raw.get("id")
            if not isinstance(group_id, str) or not group_id:
                continue
            secondary_raw = raw.get("secondary-types")
            secondary = (
                [str(item) for item in secondary_raw]
                if isinstance(secondary_raw, list)
                else []
            )
            primary = raw.get("primary-type")
            first_date = raw.get("first-release-date")
            result.append(
                {
                    "id": group_id,
                    "title": str(raw.get("title") or ""),
                    "primary-type": str(primary) if primary is not None else None,
                    "secondary-types": secondary,
                    "first-release-date": str(first_date) if first_date is not None else None,
                }
            )
        return result

    def release(self, mbid: str) -> dict[str, Any] | None:
        """Return normalized release media and recordings for a release MBID."""
        normalized = (mbid or "").strip()
        if not normalized:
            return None
        payload = self._get_json(
            f"release:{normalized}",
            f"/ws/2/release/{normalized}",
            {"inc": "recordings+artist-credits+isrcs", "fmt": "json"},
        )
        return _normalize_release(payload)

    def artist_genres(self, artist_mbid: str) -> list[str]:
        """Return artist genre names by MBID, falling back to top tags (DIS-06)."""
        normalized = (artist_mbid or "").strip()
        if not normalized:
            return []
        payload = self._get_json(
            f"artist:genres:{normalized}",
            f"/ws/2/artist/{normalized}",
            {"inc": "genres+tags", "fmt": "json"},
        )
        if not isinstance(payload, dict):
            return []
        genres = payload.get("genres")
        names: list[str] = []
        if isinstance(genres, list):
            for raw in genres:
                if not isinstance(raw, dict):
                    continue
                name = raw.get("name")
                if isinstance(name, str) and name.strip():
                    value = name.strip()
                    if value not in names:
                        names.append(value)
        if names:
            return names
        tags = payload.get("tags")
        if not isinstance(tags, list):
            return []
        scored: list[tuple[float, int, str]] = []
        for index, raw in enumerate(tags):
            if not isinstance(raw, dict):
                continue
            name = raw.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            count = _parse_float(raw.get("count"))
            scored.append((-(count if count is not None else 0.0), index, name.strip()))
        scored.sort()
        result: list[str] = []
        for _, _, tag_name in scored:
            if tag_name in result:
                continue
            result.append(tag_name)
            if len(result) >= 5:
                break
        return result

    def ping(self) -> None:
        self._acquire_rate_slot()
        url = f"{self._base_url}/ws/2/"
        try:
            response = self._client.get(url, params={"fmt": "json"}, headers=self._headers)
        except httpx.HTTPError:
            raise MusicBrainzProviderError("MusicBrainz request failed") from None
        if response.status_code < 200 or response.status_code >= 300:
            raise MusicBrainzProviderError(
                f"MusicBrainz request failed with status {response.status_code}"
            )


def _normalize_release(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    release_id = payload.get("id")
    media_raw = payload.get("media")
    media: list[dict[str, Any]] = []
    if isinstance(media_raw, list):
        for medium_index, medium_raw_value in enumerate(media_raw, start=1):
            if not isinstance(medium_raw_value, dict):
                continue
            position_raw = medium_raw_value.get("position")
            position = position_raw if isinstance(position_raw, int) else medium_index
            tracks: list[dict[str, Any]] = []
            tracks_raw = medium_raw_value.get("tracks")
            if isinstance(tracks_raw, list):
                for track_index, track_raw in enumerate(tracks_raw, start=1):
                    if not isinstance(track_raw, dict):
                        continue
                    recording = track_raw.get("recording")
                    recording_dict = recording if isinstance(recording, dict) else {}
                    title = track_raw.get("title") or recording_dict.get("title") or ""
                    recording_id = recording_dict.get("id")
                    if not isinstance(recording_id, str) or not recording_id:
                        raw_id = track_raw.get("id")
                        recording_id = raw_id if isinstance(raw_id, str) else None
                    track_position_raw = track_raw.get("position")
                    track_position = (
                        track_position_raw
                        if isinstance(track_position_raw, int)
                        else track_index
                    )
                    number = track_raw.get("number")
                    length_raw = _parse_float(recording_dict.get("length"))
                    if length_raw is None:
                        length_raw = _parse_float(track_raw.get("length"))
                    isrcs: list[str] = []
                    for container in (recording_dict, track_raw):
                        raw_isrcs = container.get("isrcs")
                        if raw_isrcs is None:
                            raw_isrcs = container.get("isrc")
                        if isinstance(raw_isrcs, str):
                            raw_isrcs = [raw_isrcs]
                        if isinstance(raw_isrcs, list):
                            for raw_isrc in raw_isrcs:
                                if isinstance(raw_isrc, str) and raw_isrc.strip():
                                    value = raw_isrc.strip()
                                    if value not in isrcs:
                                        isrcs.append(value)
                    tracks.append(
                        {
                            "position": track_position,
                            "number": str(number) if number is not None else str(track_position),
                            "title": str(title),
                            "mbid": recording_id,
                            "isrcs": isrcs,
                            "length": length_raw / 1000.0 if length_raw is not None else None,
                        }
                    )
            media.append({"position": position, "tracks": tracks})
    result: dict[str, Any] = {
        "media": media,
        "title": str(payload.get("title") or ""),
    }
    if isinstance(release_id, str) and release_id:
        result["id"] = release_id
    return result


def _copy_fake_track(track: dict[str, Any]) -> dict[str, Any]:
    copied = dict(track)
    if isinstance(track.get("isrcs"), list):
        copied["isrcs"] = [str(item) for item in track["isrcs"]]
    elif isinstance(track.get("isrcs"), str):
        copied["isrcs"] = [track["isrcs"]]
    recording = track.get("recording")
    if isinstance(recording, dict):
        recording_copy = dict(recording)
        if isinstance(recording.get("isrcs"), list):
            recording_copy["isrcs"] = [str(item) for item in recording["isrcs"]]
        elif isinstance(recording.get("isrcs"), str):
            recording_copy["isrcs"] = [recording["isrcs"]]
        copied["recording"] = recording_copy
    return copied


class FakeMusicBrainzProvider:
    """Offline MusicBrainz fake for tests and DEMO_MODE."""

    def __init__(
        self,
        *,
        recordings_by_isrc: dict[str, str] | None = None,
        recordings_by_name: dict[tuple[str, str], str] | None = None,
        releases_by_barcode: dict[str, str] | None = None,
        release_groups_by_artist: dict[str, list[dict[str, Any]]] | None = None,
        releases_by_mbid: dict[str, dict[str, Any]] | None = None,
        genres_by_artist: dict[str, list[str]] | None = None,
        ping_error: Exception | None = None,
    ) -> None:
        self.recordings_by_isrc = {
            key.upper(): value for key, value in (recordings_by_isrc or {}).items()
        }
        self.recordings_by_name = {
            (title.casefold(), artist.casefold()): value
            for (title, artist), value in (recordings_by_name or {}).items()
        }
        self.releases_by_barcode = dict(releases_by_barcode or {})
        self.release_groups_by_artist = {
            str(key).strip().lower(): [dict(item) for item in rows]
            for key, rows in (release_groups_by_artist or {}).items()
        }
        self.releases_by_mbid = dict(releases_by_mbid or {})
        self.genres_by_artist = {
            str(key).strip().lower(): [str(item) for item in rows]
            for key, rows in (genres_by_artist or {}).items()
        }
        self.ping_error = ping_error
        self.recording_calls: list[dict[str, Any]] = []
        self.release_calls: list[str] = []
        self.release_lookup_calls: list[str] = []
        self.release_group_calls: list[str] = []
        self.artist_genre_calls: list[str] = []
        self.ping_calls = 0

    def match_recording(
        self,
        *,
        isrc: str | None,
        title: str,
        artist: str,
        duration: float | None,
    ) -> RecordingMatch:
        self.recording_calls.append(
            {"isrc": isrc, "title": title, "artist": artist, "duration": duration}
        )
        normalized_isrc = (isrc or "").strip().upper()
        if normalized_isrc and normalized_isrc in self.recordings_by_isrc:
            return RecordingMatch(
                mbid=self.recordings_by_isrc[normalized_isrc],
                matched_by="isrc",
                title=title,
                artist=artist,
                duration=duration,
            )
        key = (title.strip().casefold(), artist.strip().casefold())
        if key in self.recordings_by_name:
            return RecordingMatch(
                mbid=self.recordings_by_name[key],
                matched_by="name_duration",
                title=title,
                artist=artist,
                duration=duration,
            )
        return RecordingMatch(mbid=None)

    def lookup_release_by_barcode(self, barcode: str) -> str | None:
        self.release_calls.append(barcode)
        return self.releases_by_barcode.get(barcode.strip())

    def release_groups(self, artist_mbid: str) -> list[dict[str, Any]]:
        key = (artist_mbid or "").strip().lower()
        self.release_group_calls.append(key)
        return [dict(item) for item in self.release_groups_by_artist.get(key, [])]

    def release(self, mbid: str) -> dict[str, Any] | None:
        normalized = (mbid or "").strip()
        self.release_lookup_calls.append(normalized)
        payload = self.releases_by_mbid.get(normalized)
        if payload is None:
            return None
        return {
            "media": [
                {
                    "position": medium.get("position"),
                    "tracks": [
                        _copy_fake_track(track)
                        for track in medium.get("tracks", [])
                    ],
                }
                for medium in payload.get("media", [])
            ],
            "title": payload.get("title", ""),
        }

    def artist_genres(self, artist_mbid: str) -> list[str]:
        key = (artist_mbid or "").strip().lower()
        self.artist_genre_calls.append(key)
        return list(self.genres_by_artist.get(key, []))

    def ping(self) -> None:
        self.ping_calls += 1
        if self.ping_error is not None:
            raise self.ping_error


def provider_for(session: Session, settings: Settings) -> MusicBrainzProvider:
    """Return the MusicBrainz provider for the current runtime settings."""
    if settings.demo_mode:
        return FakeMusicBrainzProvider()
    return MusicBrainzClient(session, settings)


__all__ = [
    "FakeMusicBrainzProvider",
    "MusicBrainzClient",
    "MusicBrainzProvider",
    "MusicBrainzProviderError",
    "RecordingMatch",
    "provider_for",
    "user_agent",
]
