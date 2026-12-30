"""Concrete discovery providers and provider factory (INT-16, INT-17, DIS-02/06)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from musicbuddy.core import settings_store
from musicbuddy.core.config import Settings
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.core.settings_store import AppSettings
from musicbuddy.db.discovery import SimilarCache
from musicbuddy.discovery.fake import (
    FakeCatalog,
    FakeEnricher,
    FakeFavorites,
    FakeSimilarSource,
)
from musicbuddy.discovery.sources import (
    ArtistInfo,
    CatalogSource,
    DiscoveryProviders,
    SeedArtist,
    SimilarArtist,
    SimilarSource,
)
from musicbuddy.providers.lastfm import LastfmClient
from musicbuddy.providers.listenbrainz import (
    LISTENBRAINZ_LABS_URL,
    LISTENBRAINZ_SIMILAR_ALGORITHM,
    ListenBrainzSimilarClient,
)
from musicbuddy.providers.musicbrainz import MusicBrainzClient
from musicbuddy.providers.tidal import (
    SourceProvider,
    TidalFavoritesSource,
    TidalNotLinkedError,
    source_for,
)
from musicbuddy.providers.tidal.matching import ArtistNameMatch

logger = logging.getLogger(__name__)


class LastfmSimilarSource:
    """Last.fm ``artist.getSimilar`` adapter as a discovery SimilarSource."""

    name: str = "lastfm"
    requires_mbid: bool = False

    def __init__(self, client: Any) -> None:
        self._client = client

    def similar(self, seed: SeedArtist, limit: int = 50) -> list[SimilarArtist]:
        if limit <= 0:
            return []
        rows = self._client.similar_artists(
            name=seed.name, mbid=seed.mbid, limit=limit
        )
        results: list[SimilarArtist] = []
        for row in list(rows or []):
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            if not name:
                continue
            raw_match = row.get("match")
            if isinstance(raw_match, bool) or raw_match is None:
                similarity = 0.0
            else:
                try:
                    similarity = float(raw_match)
                except (TypeError, ValueError):
                    similarity = 0.0
            similarity = max(0.0, min(1.0, similarity))
            raw_mbid = row.get("mbid")
            mbid = str(raw_mbid).strip() if raw_mbid is not None else ""
            results.append(
                SimilarArtist(
                    name=name,
                    mbid=mbid or None,
                    tidal_id=None,
                    similarity=similarity,
                    source="lastfm",
                )
            )
            if len(results) >= limit:
                break
        return results


class TidalSimilarSource:
    """TIDAL similar-artist adapter as a discovery SimilarSource."""

    name: str = "tidal"
    requires_mbid: bool = False

    def __init__(self, provider: SourceProvider) -> None:
        self._provider = provider

    def similar(self, seed: SeedArtist, limit: int = 50) -> list[SimilarArtist]:
        if limit <= 0:
            return []
        tidal_id = (seed.tidal_id or "").strip()
        if not tidal_id:
            tidal_id = self._provider.resolve_artist(seed.name, seed.mbid) or ""
        if not tidal_id:
            return []
        rows = self._provider.similar_artists(tidal_id, limit)
        results: list[SimilarArtist] = []
        for row in list(rows or []):
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            row_tidal_id = str(row.get("tidal_id") or "").strip()
            if not name and not row_tidal_id:
                continue
            raw_similarity = row.get("similarity", 0.0)
            try:
                similarity = float(raw_similarity)
            except (TypeError, ValueError):
                similarity = 0.0
            similarity = max(0.0, min(1.0, similarity))
            raw_mbid = row.get("mbid")
            mbid = str(raw_mbid).strip() if raw_mbid is not None else ""
            results.append(
                SimilarArtist(
                    name=name,
                    mbid=mbid or None,
                    tidal_id=row_tidal_id or None,
                    similarity=similarity,
                    source="tidal",
                )
            )
            if len(results) >= limit:
                break
        return results


def _encode_similar_rows(rows: list[SimilarArtist]) -> list[dict[str, Any]]:
    encoded: list[dict[str, Any]] = []
    for row in rows:
        encoded.append(
            {
                "name": row.name,
                "mbid": row.mbid,
                "tidal_id": row.tidal_id,
                "similarity": float(row.similarity),
                "source": row.source,
            }
        )
    return encoded


def _decode_similar_rows(
    payload: Any, *, default_source: str
) -> list[SimilarArtist] | None:
    if not isinstance(payload, dict):
        return None
    raw_items = payload.get("items")
    if raw_items is None:
        raw_items = payload.get("rows")
    if not isinstance(raw_items, list):
        return None
    rows: list[SimilarArtist] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        raw_mbid = item.get("mbid")
        mbid = str(raw_mbid).strip() if raw_mbid is not None else ""
        raw_tidal_id = item.get("tidal_id")
        tidal_id = (
            str(raw_tidal_id).strip() if raw_tidal_id is not None else ""
        )
        raw_similarity = item.get("similarity", 0.0)
        try:
            similarity = float(raw_similarity)
        except (TypeError, ValueError):
            similarity = 0.0
        raw_source = str(item.get("source") or default_source).strip()
        source_value: Literal["listenbrainz", "lastfm", "tidal"]
        if raw_source == "listenbrainz":
            source_value = "listenbrainz"
        elif raw_source == "lastfm":
            source_value = "lastfm"
        elif raw_source == "tidal":
            source_value = "tidal"
        elif default_source == "listenbrainz":
            source_value = "listenbrainz"
        elif default_source == "lastfm":
            source_value = "lastfm"
        else:
            source_value = "tidal"
        rows.append(
            SimilarArtist(
                name=name,
                mbid=mbid or None,
                tidal_id=tidal_id or None,
                similarity=max(0.0, min(1.0, similarity)),
                source=source_value,
            )
        )
    return rows


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class CachedSimilarSource:
    """Cache a SimilarSource in ``similar_cache`` for the configured TTL."""

    def __init__(
        self,
        db: Session,
        source: SimilarSource,
        app_settings: AppSettings | None = None,
        *,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self._db = db
        self._source = source
        self._app_settings = app_settings
        self._now = now
        self.name: str = str(getattr(source, "name", "") or "")
        self.requires_mbid: bool = bool(
            getattr(source, "requires_mbid", False)
        )

    @property
    def source(self) -> SimilarSource:
        return self._source

    def _ttl_days(self) -> int:
        settings = self._app_settings
        if settings is None:
            settings = settings_store.load(self._db)
        return int(settings.discovery.cache_days)

    def _seed_key(self, seed: SeedArtist) -> str:
        if seed.key:
            return seed.key
        if seed.mbid:
            return f"mbid:{seed.mbid}"
        if seed.tidal_id:
            return f"tidal:{seed.tidal_id}"
        return f"name:{seed.name.strip().lower()}"

    def _fresh(self, row: SimilarCache, ttl_days: int, now: datetime) -> bool:
        if ttl_days <= 0:
            return False
        fetched_at = row.fetched_at
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=UTC)
        age = now - _as_utc(fetched_at)
        return age <= timedelta(days=ttl_days)

    def similar(self, seed: SeedArtist, limit: int = 50) -> list[SimilarArtist]:
        source_name = self.name
        if source_name not in ("listenbrainz", "lastfm", "tidal"):
            return list(self._source.similar(seed, limit))
        seed_key = self._seed_key(seed)
        now = self._now()
        ttl_days = self._ttl_days()
        row = self._db.scalar(
            select(SimilarCache).where(
                SimilarCache.source == source_name,
                SimilarCache.seed_key == seed_key,
            )
        )
        if row is not None and self._fresh(row, ttl_days, now):
            cached = _decode_similar_rows(
                row.payload, default_source=source_name
            )
            if cached is not None:
                return cached[: max(0, limit)]
        rows = list(self._source.similar(seed, limit))
        payload = {"items": _encode_similar_rows(rows)}
        statement = (
            pg_insert(SimilarCache)
            .values(
                source=source_name,
                seed_key=seed_key,
                payload=payload,
                fetched_at=now,
            )
            .on_conflict_do_update(
                index_elements=[SimilarCache.source, SimilarCache.seed_key],
                set_={"payload": payload, "fetched_at": now},
            )
        )
        with self._db.begin_nested():
            self._db.execute(statement)
        if row is not None:
            self._db.expire(row)
        return rows


def similar_cache(
    db: Session,
    source: SimilarSource,
    app_settings: AppSettings | None = None,
    *,
    now: Callable[[], datetime] = utcnow,
) -> CachedSimilarSource:
    """Wrap a SimilarSource with database-backed caching."""

    return CachedSimilarSource(db, source, app_settings, now=now)


def _normalize_genres(values: Any) -> list[str]:
    result: list[str] = []
    if not isinstance(values, list):
        return result
    for raw in values:
        if not isinstance(raw, str):
            continue
        value = raw.strip().lower()
        if not value or value in result:
            continue
        result.append(value)
        if len(result) >= 5:
            break
    return result


class CombinedArtistEnricher:
    """Combine TIDAL, Last.fm and MusicBrainz metadata for feed cards (DIS-06)."""

    def __init__(
        self,
        *,
        tidal: SourceProvider | None = None,
        lastfm: Any | None = None,
        musicbrainz: Any | None = None,
    ) -> None:
        self._tidal = tidal
        self._lastfm = lastfm
        self._musicbrainz = musicbrainz

    def _tidal_details(
        self, name: str, mbid: str | None, tidal_id: str | None
    ) -> tuple[str, str | None, str | None, dict[str, Any] | None]:
        if self._tidal is None:
            return name, mbid, tidal_id, None
        resolved = (tidal_id or "").strip()
        if not resolved:
            try:
                resolved = (
                    self._tidal.resolve_artist(name, mbid) or ""
                ).strip()
            except ProviderBlocked:
                raise
            except Exception as exc:
                logger.warning(
                    "TIDAL artist resolution failed for %s (%s)",
                    name,
                    _error_label(exc),
                )
                return name, mbid, tidal_id, None
        if not resolved:
            return name, mbid, tidal_id, None
        try:
            details = self._tidal.artist_details(resolved)
        except ProviderBlocked:
            raise
        except Exception as exc:
            logger.warning(
                "TIDAL artist details failed for %s (%s)",
                resolved,
                _error_label(exc),
            )
            return name, mbid, resolved, None
        if not isinstance(details, dict):
            return name, mbid, resolved, None
        return name, mbid, resolved, details

    def _lastfm_genres(self, name: str) -> list[str]:
        if self._lastfm is None or not name.strip():
            return []
        try:
            tags = self._lastfm.top_tags(name, limit=5, min_count=10)
        except ProviderBlocked:
            raise
        except Exception as exc:
            logger.warning(
                "Last.fm top tags failed for %s (%s)", name, _error_label(exc)
            )
            return []
        return _normalize_genres(tags)

    def _lastfm_listeners(self, name: str, mbid: str | None) -> int | None:
        if self._lastfm is None:
            return None
        if not name.strip() and not (mbid or "").strip():
            return None
        try:
            listeners = self._lastfm.artist_listeners(name=name, mbid=mbid)
        except ProviderBlocked:
            raise
        except Exception as exc:
            logger.warning(
                "Last.fm artist info failed for %s (%s)", name, _error_label(exc)
            )
            return None
        if isinstance(listeners, bool) or not isinstance(listeners, int):
            return None
        if listeners < 0:
            return None
        return listeners

    def _musicbrainz_genres(self, mbid: str | None) -> list[str]:
        if self._musicbrainz is None or not (mbid or "").strip():
            return []
        try:
            values = self._musicbrainz.artist_genres((mbid or "").strip())
        except ProviderBlocked:
            raise
        except Exception as exc:
            logger.warning(
                "MusicBrainz artist genres failed for %s (%s)",
                mbid,
                _error_label(exc),
            )
            return []
        return _normalize_genres(values)

    def enrich(
        self, name: str, mbid: str | None, tidal_id: str | None
    ) -> ArtistInfo | None:
        base_name = name.strip()
        base_mbid = (mbid or "").strip() or None
        base_tidal_id = (tidal_id or "").strip() or None
        if not base_name and not base_mbid and not base_tidal_id:
            return None

        info_name, info_mbid, info_tidal_id, details = self._tidal_details(
            base_name, base_mbid, base_tidal_id
        )
        image: str | None = None
        top_tracks: list[dict[str, Any]] = []
        tidal_url: str | None = None
        if details is not None:
            raw_name = str(details.get("name") or "").strip()
            if raw_name:
                info_name = raw_name
            raw_mbid = str(details.get("mbid") or "").strip()
            if raw_mbid:
                info_mbid = raw_mbid
            raw_tidal_id = str(details.get("tidal_id") or "").strip()
            if raw_tidal_id:
                info_tidal_id = raw_tidal_id
            raw_image = details.get("image")
            if isinstance(raw_image, str) and raw_image.strip():
                image = raw_image.strip()
            raw_tidal_url = details.get("tidal_url")
            if isinstance(raw_tidal_url, str) and raw_tidal_url.strip():
                tidal_url = raw_tidal_url.strip()
            raw_tracks = details.get("top_tracks")
            if isinstance(raw_tracks, list):
                for item in raw_tracks:
                    if isinstance(item, dict):
                        top_tracks.append(dict(item))

        genres = self._lastfm_genres(info_name or base_name)
        listeners = self._lastfm_listeners(
            info_name or base_name, info_mbid
        )
        if not genres:
            genres = self._musicbrainz_genres(info_mbid)

        return ArtistInfo(
            name=info_name or base_name,
            mbid=info_mbid,
            tidal_id=info_tidal_id,
            image=image,
            genres=genres,
            top_tracks=top_tracks,
            listeners=listeners,
            tidal_url=tidal_url,
        )


def _error_label(exc: BaseException) -> str:
    label = type(exc).__name__
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return f"{label} status={status_code}"
    return label


class _DeferredTidalProvider:
    """Lazily construct a TIDAL provider when its construction was blocked."""

    def __init__(self, db: Session, settings: Settings) -> None:
        self._db = db
        self._settings = settings
        self._provider: SourceProvider | None = None

    def _get(self) -> SourceProvider:
        if self._provider is None:
            self._provider = source_for(self._db, self._settings)
        return self._provider

    def search(self, q: str) -> dict[str, Any]:
        return self._get().search(q)

    def discography(
        self,
        artist_id: str,
        *,
        on_page: Callable[[], None] | None = None,
    ) -> list[dict[str, Any]]:
        return self._get().discography(artist_id, on_page=on_page)

    def album(self, album_id: str) -> dict[str, Any]:
        return self._get().album(album_id)

    def download(
        self,
        track_id: str,
        target: Path,
        *,
        on_bytes: Callable[[int], None] | None = None,
    ) -> None:
        self._get().download(track_id, target, on_bytes=on_bytes)

    def resolve_artist(self, name: str, mbid: str | None = None) -> str | None:
        return self._get().resolve_artist(name, mbid)

    def match_artist_name(
        self, name: str, mbid: str | None = None
    ) -> ArtistNameMatch:
        return self._get().match_artist_name(name, mbid)

    def similar_artists(
        self, artist_tidal_id: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        return self._get().similar_artists(artist_tidal_id, limit)

    def artist_details(
        self,
        artist_tidal_id: str,
        *,
        top_tracks_limit: int = 5,
        include_bio: bool = False,
    ) -> dict[str, Any] | None:
        return self._get().artist_details(
            artist_tidal_id,
            top_tracks_limit=top_tracks_limit,
            include_bio=include_bio,
        )

    def top_album(
        self,
        artist_tidal_id: str,
        on_page: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        return self._get().top_album(artist_tidal_id, on_page=on_page)


def _demo_providers() -> DiscoveryProviders:
    similar_artists = [
        SimilarArtist(
            name="Demo Similar Artist",
            mbid="00000000-0000-0000-0000-000000000001",
            tidal_id=None,
            similarity=0.8,
            source="listenbrainz",
        )
    ]
    mappings = {
        "mbid:demo-seed": similar_artists,
        "name:demo seed": similar_artists,
        "tidal:demo-seed": [
            SimilarArtist(
                name="Demo Similar Artist",
                mbid=None,
                tidal_id="9001",
                similarity=0.8,
                source="tidal",
            )
        ],
    }
    enricher = FakeEnricher(
        {
            "demo similar artist": ArtistInfo(
                name="Demo Similar Artist",
                mbid="00000000-0000-0000-0000-000000000001",
                tidal_id="9001",
                image=None,
                genres=["indie"],
                top_tracks=[
                    {
                        "title": "Demo Track",
                        "url": "https://tidal.com/browse/track/1",
                    }
                ],
                listeners=1000,
                tidal_url="https://tidal.com/browse/artist/9001",
            )
        }
    )
    return DiscoveryProviders(
        similar=[
            FakeSimilarSource("listenbrainz", mappings, requires_mbid=True),
            FakeSimilarSource("lastfm", mappings),
            FakeSimilarSource("tidal", mappings),
        ],
        enricher=enricher,
        favorites=FakeFavorites(),
        catalog=FakeCatalog(
            artists={"demo similar artist": "9001"},
            albums={
                "9001": {
                    "tidal_id": "8001",
                    "title": "Demo Album",
                    "popularity": 50,
                }
            },
        ),
    )


def providers_for(db: Session, settings: Settings) -> DiscoveryProviders:
    """Build the configured discovery providers (fakes in DEMO_MODE)."""
    if settings.demo_mode:
        return _demo_providers()

    similar: list[SimilarSource] = []
    listenbrainz_labs_url = settings.listenbrainz_labs_url or LISTENBRAINZ_LABS_URL
    listenbrainz_algorithm = (
        settings.listenbrainz_similar_algorithm
        or LISTENBRAINZ_SIMILAR_ALGORITHM
    )
    if listenbrainz_labs_url and listenbrainz_algorithm:
        listenbrainz_client = ListenBrainzSimilarClient(
            base_url=listenbrainz_labs_url,
            algorithm=listenbrainz_algorithm,
            token=settings.listenbrainz_app_token,
            db=db,
        )
        similar.append(similar_cache(db, listenbrainz_client))

    lastfm_client: LastfmClient | None = None
    if settings.lastfm_api_key.strip():
        lastfm_client = LastfmClient(
            api_key=settings.lastfm_api_key,
            api_secret=settings.lastfm_api_secret,
            db=db,
        )
        similar.append(similar_cache(db, LastfmSimilarSource(lastfm_client)))

    tidal_provider: SourceProvider | None = None
    catalog: CatalogSource | None = None
    tidal_configured = bool(
        settings.tidal_client_id.strip()
        and settings.tidal_client_secret.strip()
    )
    if tidal_configured:
        try:
            tidal_provider = source_for(db, settings)
        except TidalNotLinkedError:
            tidal_provider = None
        except ProviderBlocked:
            tidal_provider = _DeferredTidalProvider(db, settings)
        except Exception as exc:
            logger.warning(
                "TIDAL source provider could not be created (%s)",
                _error_label(exc),
            )
            tidal_provider = None
        if tidal_provider is not None:
            similar.append(similar_cache(db, TidalSimilarSource(tidal_provider)))
            catalog = tidal_provider

    favorites: TidalFavoritesSource | None = None
    if tidal_configured:
        favorites = TidalFavoritesSource(db, settings)

    musicbrainz = MusicBrainzClient(db, settings)
    enricher = CombinedArtistEnricher(
        tidal=tidal_provider,
        lastfm=lastfm_client,
        musicbrainz=musicbrainz,
    )
    return DiscoveryProviders(
        similar=similar,
        enricher=enricher,
        favorites=favorites,
        catalog=catalog,
    )


__all__ = [
    "CachedSimilarSource",
    "CombinedArtistEnricher",
    "LastfmSimilarSource",
    "TidalSimilarSource",
    "providers_for",
    "similar_cache",
]
