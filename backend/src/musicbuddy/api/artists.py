"""Paged artist listing, artist detail and TIDAL artist extras API routes."""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from threading import Lock
from typing import Any, cast
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, distinct, func, or_, select, text
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from musicbuddy.api import access, import_review, tidal
from musicbuddy.api.auth import verify_mutation
from musicbuddy.api.library import (
    MAX_TIDAL_ID_LENGTH,
    AlbumOut,
    _contains,
    _search_term,
    album_out,
)
from musicbuddy.api.monitor import _release_cover
from musicbuddy.core import approvals, settings_store
from musicbuddy.core.artwork import album_cover_url
from musicbuddy.core.config import Settings
from musicbuddy.core.security import utcnow
from musicbuddy.db.models import User
from musicbuddy.db.music import (
    REVIEW_THRESHOLD,
    Album,
    Artist,
    Job,
    Link,
    Release,
    Track,
)
from musicbuddy.jobs import monitor, resync
from musicbuddy.jobs.dispatch import enqueue
from musicbuddy.jobs.registry import PRIORITY
from musicbuddy.providers.tidal import DOWNLOAD_LINK_KEY

router = APIRouter()

MAX_ARTIST_LIMIT = 100
MISSING_STATUSES = ("wanted", "queued", "downloading", "failed")
TIDAL_CACHE_TTL_SECONDS = 60 * 60
TIDAL_CACHE_MAX_ENTRIES = 256
TIDAL_TOP_TRACKS_LIMIT = 10
TIDAL_CACHE_CONTROL = "private, max-age=300"
TIDAL_UNLINKED_CACHE_CONTROL = "no-store"
TIDAL_KEY_LOCK_TIMEOUT_SECONDS = 10.0
TIDAL_BUSY_RETRY_AFTER_SECONDS = 5
TIDAL_LINK_LOCK_TIMEOUT_SECONDS = 5.0
ARTIST_TIDAL_DIFFERENT_DETAIL = (
    "This library artist is already linked to a different TIDAL artist."
)
ARTIST_TIDAL_HOLDER_DETAIL = (
    "This TIDAL artist is already linked to another library artist."
)


class _KeyLockTimeout(RuntimeError):
    """Raised when a per-artist TIDAL fetch lock is not acquired in time."""


class ArtistSummary(BaseModel):
    id: int
    name: str
    tidal_id: str | None
    mbid: str | None
    monitored: bool
    policy: str
    release_types: list[str]
    albums: int
    cover: str | None


class ArtistListOut(BaseModel):
    items: list[ArtistSummary]
    total: int


class UpcomingOut(BaseModel):
    id: int
    title: str
    kind: str
    release_date: str | None
    status: str
    tidal_id: str | None
    cover: str | None


class ArtistDetailOut(BaseModel):
    artist: ArtistSummary
    owned: list[AlbumOut]
    missing: list[AlbumOut]
    upcoming: list[UpcomingOut]


class ArtistTidalTrackOut(BaseModel):
    id: str
    title: str
    url: str
    album: str | None
    duration: int | None


class ArtistTidalOut(BaseModel):
    linked: bool
    image: str | None
    bio: str | None
    top_tracks: list[ArtistTidalTrackOut]
    tidal_url: str | None


class ArtistTidalLinkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tidal_id: str = Field(
        min_length=1,
        max_length=MAX_TIDAL_ID_LENGTH,
        pattern=r"^[1-9][0-9]*$",
    )


class ArtistTidalLinkOut(BaseModel):
    id: int
    tidal_id: str


class ArtistResyncDownloadOut(BaseModel):
    tidal_id: str
    title: str
    kind: str
    release_date: str | None


class ArtistResyncNotReturningOut(BaseModel):
    id: int
    title: str


class ArtistResyncPreviewOut(BaseModel):
    albums: int
    tracks: int
    bytes: int | None
    paths: list[str]
    will_download: list[ArtistResyncDownloadOut]
    not_returning: list[ArtistResyncNotReturningOut]
    blockers: list[str]
    policy: str | None
    release_types: list[str]
    version: str


class ArtistResyncIn(BaseModel):
    version: str = Field(min_length=1, max_length=256)


class ArtistResyncOut(BaseModel):
    id: int


class SummaryArtistsOut(BaseModel):
    total: int
    monitored: int
    in_library: int


class SummaryAlbumsOut(BaseModel):
    owned: int
    tracks: int
    artists: int
    by_kind: dict[str, int]


class SummaryWantedOut(BaseModel):
    total: int
    wanted: int
    queued: int
    downloading: int
    failed: int
    artists: int


class SummaryUpcomingOut(BaseModel):
    total: int


class SummaryReviewOut(BaseModel):
    open: int


class LibrarySummaryOut(BaseModel):
    artists: SummaryArtistsOut
    albums: SummaryAlbumsOut
    wanted: SummaryWantedOut
    upcoming: SummaryUpcomingOut
    review: SummaryReviewOut


_CACHE_MISS = object()


class _TidalArtistCache:
    """Bounded, thread-safe in-process TTL cache for TIDAL extras."""

    def __init__(self) -> None:
        self._entries: OrderedDict[str, tuple[float, ArtistTidalOut]] = OrderedDict()
        self._lock = Lock()
        self._key_locks: dict[str, tuple[Lock, int]] = {}

    @contextmanager
    def key_lock(self, key: str) -> Iterator[None]:
        with self._lock:
            entry = self._key_locks.get(key)
            if entry is None:
                lock = Lock()
                users = 0
            else:
                lock, users = entry
            self._key_locks[key] = (lock, users + 1)
        acquired = lock.acquire(timeout=TIDAL_KEY_LOCK_TIMEOUT_SECONDS)
        try:
            if not acquired:
                raise _KeyLockTimeout(key)
            yield
        finally:
            if acquired:
                lock.release()
            with self._lock:
                current = self._key_locks.get(key)
                if current is not None and current[0] is lock:
                    remaining = current[1] - 1
                    if remaining <= 0:
                        del self._key_locks[key]
                    else:
                        self._key_locks[key] = (lock, remaining)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def get(self, key: str) -> object:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return _CACHE_MISS
            expires_at, value = entry
            if now >= expires_at:
                del self._entries[key]
                return _CACHE_MISS
            self._entries.move_to_end(key)
            return value

    def set(self, key: str, value: ArtistTidalOut) -> None:
        expires_at = time.monotonic() + TIDAL_CACHE_TTL_SECONDS
        with self._lock:
            self._entries.pop(key, None)
            self._entries[key] = (expires_at, value)
            while len(self._entries) > TIDAL_CACHE_MAX_ENTRIES:
                self._entries.popitem(last=False)


def _tidal_cache(request: Request) -> _TidalArtistCache:
    cache: _TidalArtistCache | None = getattr(
        request.app.state, "artist_tidal_cache", None
    )
    if cache is None:
        cache = _TidalArtistCache()
        request.app.state.artist_tidal_cache = cache
    return cache


def clear_artist_tidal_cache(request: Request) -> None:
    cache: _TidalArtistCache | None = getattr(
        request.app.state, "artist_tidal_cache", None
    )
    if cache is not None:
        cache.clear()


def _string(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _duration(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float, str)):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if parsed < 0:
        return None
    return parsed


def _date_text(value: object) -> str | None:
    if value is None:
        return None
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return str(isoformat())
    return str(value)


def _artist_summaries(db: Session, artists: list[Artist]) -> list[ArtistSummary]:
    if not artists:
        return []
    artist_ids = [int(artist.id) for artist in artists]
    count_rows = db.execute(
        select(Album.artist_id, func.count(Album.id))
        .where(Album.artist_id.in_(artist_ids), Album.status == "owned")
        .group_by(Album.artist_id)
    ).all()
    counts = {int(artist_id): int(count) for artist_id, count in count_rows}

    local_art_json = func.jsonb_extract_path(Album.extra, "local_art")
    has_local_art = and_(
        func.jsonb_typeof(local_art_json) == "object",
        func.jsonb_extract_path_text(Album.extra, "local_art") != "{}",
    )
    has_remote_cover = and_(Album.cover.is_not(None), Album.cover != "")
    cover_rows = db.scalars(
        select(Album)
        .where(
            Album.artist_id.in_(artist_ids),
            Album.status == "owned",
            or_(has_local_art, has_remote_cover),
        )
        .order_by(
            Album.artist_id,
            Album.release_date.desc().nulls_last(),
            Album.id.desc(),
        )
        .ext(distinct_on(Album.artist_id))
    ).all()
    covers = {
        int(album.artist_id): album_cover_url(album) for album in cover_rows
    }

    return [
        ArtistSummary(
            id=int(artist.id),
            name=artist.name,
            tidal_id=artist.tidal_id,
            mbid=artist.mbid,
            monitored=bool(artist.monitored),
            policy=artist.policy,
            release_types=list(artist.release_types or []),
            albums=counts.get(int(artist.id), 0),
            cover=covers.get(int(artist.id)),
        )
        for artist in artists
    ]


def _album_rows(db: Session, *conditions: Any) -> list[Album]:
    return list(
        db.scalars(
            select(Album)
            .where(*conditions)
            .order_by(Album.release_date.desc().nulls_last(), Album.id.desc())
        ).all()
    )


def _album_outputs(
    db: Session, artist_name: str, albums: list[Album]
) -> list[AlbumOut]:
    if not albums:
        return []
    album_ids = [int(album.id) for album in albums]
    track_rows = db.execute(
        select(Track.album_id, func.count(Track.id))
        .where(Track.album_id.in_(album_ids))
        .group_by(Track.album_id)
    ).all()
    track_counts = {
        int(album_id): int(count) for album_id, count in track_rows
    }
    return [
        album_out(album, artist_name, track_counts.get(int(album.id), 0))
        for album in albums
    ]


@router.get("/api/library/artists", response_model=ArtistListOut)
def list_artists(
    q: str | None = None,
    offset: int = Query(default=0, ge=0),
    limit: int | None = Query(default=None, ge=1, le=MAX_ARTIST_LIMIT),
    db: Session = Depends(access.database),
    _current: User = Depends(access.user),
) -> ArtistListOut:
    term = _search_term(q)
    conditions = []
    if term is not None:
        conditions.append(_contains(Artist.name, term))

    total_raw = db.scalar(select(func.count(Artist.id)).where(*conditions))
    total = int(total_raw or 0)
    artist_stmt = (
        select(Artist)
        .where(*conditions)
        .order_by(func.lower(Artist.name), Artist.id)
        .offset(offset)
    )
    if limit is not None:
        artist_stmt = artist_stmt.limit(limit)
    artists = list(db.scalars(artist_stmt).all())
    return ArtistListOut(items=_artist_summaries(db, artists), total=total)


@router.get("/api/library/summary", response_model=LibrarySummaryOut)
def get_library_summary(
    request: Request,
    response: Response,
    db: Session = Depends(access.database),
    _current: User = Depends(access.user),
) -> LibrarySummaryOut:
    response.headers["Cache-Control"] = "private, max-age=30"

    artist_total, artist_monitored = db.execute(
        select(
            func.count(Artist.id),
            func.count(Artist.id).filter(Artist.monitored.is_(True)),
        )
    ).one()

    kind_rows = db.execute(
        select(Album.kind, func.count(Album.id))
        .where(Album.status == "owned")
        .group_by(Album.kind)
    ).all()
    by_kind = {str(kind): int(count) for kind, count in kind_rows}

    owned_albums, owned_tracks, owned_artists = db.execute(
        select(
            func.count(distinct(Album.id)),
            func.count(Track.id),
            func.count(distinct(Album.artist_id)),
        )
        .select_from(Album)
        .outerjoin(Track, Track.album_id == Album.id)
        .where(Album.status == "owned")
    ).one()

    pending_download = (
        select(Job.id)
        .where(
            Job.kind == "download",
            Job.status == "pending_approval",
            Album.tidal_id.is_not(None),
            func.jsonb_extract_path_text(Job.payload, "tidal_id") == Album.tidal_id,
        )
        .exists()
    )
    wanted_visible = or_(
        and_(
            Album.status.in_(MISSING_STATUSES),
            Artist.monitored.is_(True),
        ),
        pending_download,
    )
    wanted_row = db.execute(
        select(
            func.count(Album.id),
            func.count(Album.id).filter(
                and_(Artist.monitored.is_(True), Album.status == "wanted")
            ),
            func.count(Album.id).filter(
                and_(Artist.monitored.is_(True), Album.status == "queued")
            ),
            func.count(Album.id).filter(
                and_(Artist.monitored.is_(True), Album.status == "downloading")
            ),
            func.count(Album.id).filter(
                and_(Artist.monitored.is_(True), Album.status == "failed")
            ),
            func.count(distinct(Album.artist_id)).filter(
                and_(
                    Artist.monitored.is_(True),
                    Album.status.in_(MISSING_STATUSES),
                )
            ),
        )
        .select_from(Album)
        .join(Artist, Album.artist_id == Artist.id)
        .where(wanted_visible)
    ).one()
    wanted_total, wanted, queued, downloading, failed, wanted_artists = wanted_row

    app_settings = settings_store.load(
        db, getattr(request.app.state.settings, "app_key", None)
    )
    today = utcnow().astimezone(ZoneInfo(app_settings.timezone)).date()
    upcoming_total = db.scalar(
        select(func.count(Release.id)).where(
            or_(
                and_(
                    Release.release_date.is_not(None),
                    Release.release_date >= today,
                ),
                and_(
                    Release.release_date.is_(None),
                    Release.status == "announced",
                ),
            )
        )
    )
    review_open = db.scalar(
        select(func.count(Track.id)).where(
            Track.confidence < REVIEW_THRESHOLD,
            import_review.visible_review_condition(),
        )
    )

    return LibrarySummaryOut(
        artists=SummaryArtistsOut(
            total=int(artist_total or 0),
            monitored=int(artist_monitored or 0),
            in_library=int(owned_artists or 0),
        ),
        albums=SummaryAlbumsOut(
            owned=int(owned_albums or 0),
            tracks=int(owned_tracks or 0),
            artists=int(owned_artists or 0),
            by_kind=by_kind,
        ),
        wanted=SummaryWantedOut(
            total=int(wanted_total or 0),
            wanted=int(wanted or 0),
            queued=int(queued or 0),
            downloading=int(downloading or 0),
            failed=int(failed or 0),
            artists=int(wanted_artists or 0),
        ),
        upcoming=SummaryUpcomingOut(total=int(upcoming_total or 0)),
        review=SummaryReviewOut(open=int(review_open or 0)),
    )


@router.get("/api/artists/{artist_id}", response_model=ArtistDetailOut)
def get_artist(
    artist_id: int,
    request: Request,
    db: Session = Depends(access.database),
    _current: User = Depends(access.user),
) -> ArtistDetailOut:
    artist = db.get(Artist, artist_id)
    if artist is None:
        raise HTTPException(status_code=404, detail="Artist not found")

    summary = _artist_summaries(db, [artist])[0]
    owned_albums = _album_rows(
        db, Album.artist_id == artist_id, Album.status == "owned"
    )
    missing_albums = _album_rows(
        db, Album.artist_id == artist_id, Album.status.in_(MISSING_STATUSES)
    )

    app_settings = settings_store.load(
        db, getattr(request.app.state.settings, "app_key", None)
    )

    today = utcnow().astimezone(ZoneInfo(app_settings.timezone)).date()
    releases = db.scalars(
        select(Release)
        .where(
            Release.artist_id == artist_id,
            or_(
                and_(
                    Release.release_date.is_not(None),
                    Release.release_date >= today,
                ),
                and_(
                    Release.release_date.is_(None),
                    Release.status == "announced",
                ),
            ),
        )
        .order_by(Release.release_date.asc().nulls_last(), Release.id.asc())
    ).all()

    return ArtistDetailOut(
        artist=summary,
        owned=_album_outputs(db, artist.name, owned_albums),
        missing=_album_outputs(db, artist.name, missing_albums),
        upcoming=[
            UpcomingOut(
                id=int(release.id),
                title=release.title,
                kind=release.kind,
                release_date=_date_text(release.release_date),
                status=release.status,
                tidal_id=release.tidal_id,
                cover=_release_cover(release, None),
            )
            for release in releases
        ],
    )


def _tidal_artist_out(details: Mapping[str, Any] | None) -> ArtistTidalOut:
    image = _string(details.get("image")) if details is not None else None
    bio = _string(details.get("bio")) if details is not None else None
    tidal_url = _string(details.get("tidal_url")) if details is not None else None
    top_tracks: list[ArtistTidalTrackOut] = []
    raw_tracks = details.get("top_tracks") if details is not None else None
    if isinstance(raw_tracks, list):
        for item in raw_tracks:
            if not isinstance(item, Mapping):
                continue
            track_id = _string(item.get("id"))
            title = _string(item.get("title") or item.get("name"))
            if not track_id or not title:
                continue
            url = _string(item.get("url")) or (
                f"https://tidal.com/browse/track/{track_id}"
            )
            raw_album = item.get("album")
            if isinstance(raw_album, Mapping):
                album = _string(raw_album.get("title") or raw_album.get("name"))
            else:
                album = _string(raw_album)
            top_tracks.append(
                ArtistTidalTrackOut(
                    id=track_id,
                    title=title,
                    url=url,
                    album=album,
                    duration=_duration(item.get("duration")),
                )
            )
    return ArtistTidalOut(
        linked=True,
        image=image,
        bio=bio,
        top_tracks=top_tracks,
        tidal_url=tidal_url,
    )


def _tidal_busy_http() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="TIDAL is busy, try again shortly",
        headers={"Retry-After": str(TIDAL_BUSY_RETRY_AFTER_SECONDS)},
    )


def _is_lock_timeout_error(exc: DBAPIError) -> bool:
    original = getattr(exc, "orig", None)
    return any(
        getattr(original, attribute, None) in ("55P03", "57014")
        for attribute in ("sqlstate", "pgcode")
    )


def _is_artist_tidal_unique_violation(exc: IntegrityError) -> bool:
    original = getattr(exc, "orig", None)
    sqlstate = getattr(original, "sqlstate", None)
    if sqlstate is None:
        sqlstate = getattr(original, "pgcode", None)
    if sqlstate != "23505":
        return False
    diag = getattr(original, "diag", None)
    return getattr(diag, "constraint_name", None) == "uq_artists_tidal_id"


def _check_artist_tidal_link(
    db: Session,
    artist: Artist | None,
    artist_id: int,
    tidal_id: str,
) -> bool:
    if artist is None:
        raise HTTPException(status_code=404, detail="Artist not found")
    current_tidal_id = _string(artist.tidal_id)
    if current_tidal_id == tidal_id:
        return True
    if current_tidal_id is not None:
        raise HTTPException(
            status_code=409, detail=ARTIST_TIDAL_DIFFERENT_DETAIL
        )
    holder = db.scalar(
        select(Artist.id)
        .where(Artist.tidal_id == tidal_id, Artist.id != artist_id)
        .limit(1)
    )
    if holder is not None:
        raise HTTPException(status_code=409, detail=ARTIST_TIDAL_HOLDER_DETAIL)
    return False


def _fetch_tidal_artist_name(
    request: Request,
    db: Session,
    settings: Settings,
    tidal_id: str,
) -> str:
    provider = tidal._source_provider(
        request,
        db,
        settings,
        max_wait=tidal.WEB_SOURCE_MAX_WAIT_SECONDS,
    )
    # source_for() may query links through this session; release it before the
    # actual provider fetch.
    db.commit()
    try:
        details = tidal._provider_operation(
            lambda: provider.artist_details(
                tidal_id, top_tracks_limit=0, include_bio=False
            )
        )
    finally:
        close = getattr(provider, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    if details is None:
        raise HTTPException(status_code=404, detail="TIDAL artist not found")
    if not isinstance(details, Mapping):
        raise HTTPException(status_code=502, detail="TIDAL is unavailable")
    raw_name = details.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise HTTPException(status_code=502, detail="TIDAL is unavailable")
    if "tidal_id" in details and details.get("tidal_id") != tidal_id:
        raise HTTPException(status_code=502, detail="TIDAL is unavailable")
    return raw_name.strip()


@router.get("/api/artists/{artist_id}/tidal", response_model=ArtistTidalOut)
def get_artist_tidal(
    artist_id: int,
    request: Request,
    response: Response,
    db: Session = Depends(access.database),
    _current: User = Depends(access.user),
) -> ArtistTidalOut:
    artist = db.get(Artist, artist_id)
    if artist is None:
        raise HTTPException(status_code=404, detail="Artist not found")

    key = _string(artist.tidal_id)
    if key is None:
        response.headers["Cache-Control"] = TIDAL_UNLINKED_CACHE_CONTROL
        return ArtistTidalOut(
            linked=False,
            image=None,
            bio=None,
            top_tracks=[],
            tidal_url=None,
        )
    response.headers["Cache-Control"] = TIDAL_CACHE_CONTROL

    link = db.scalar(select(Link.id).where(Link.key == DOWNLOAD_LINK_KEY))
    if link is None:
        raise HTTPException(
            status_code=400, detail="TIDAL download account is not linked"
        )
    # Do not hold the request's pooled DB connection while waiting for the
    # per-artist lock or while TIDAL is being called.
    db.commit()

    cache = _tidal_cache(request)
    try:
        with cache.key_lock(key):
            cached = cache.get(key)
            if cached is not _CACHE_MISS:
                return cast(ArtistTidalOut, cached)

            settings: Settings = request.app.state.settings
            provider = tidal._source_provider(
                request,
                db,
                settings,
                max_wait=tidal.WEB_SOURCE_MAX_WAIT_SECONDS,
            )
            # source_for() may query the link through this session; release it
            # before the actual provider fetch.
            db.commit()
            details = tidal._provider_operation(
                lambda: provider.artist_details(
                    key,
                    top_tracks_limit=TIDAL_TOP_TRACKS_LIMIT,
                    include_bio=True,
                )
            )
            if details is not None and not isinstance(details, Mapping):
                raise HTTPException(status_code=502, detail="TIDAL is unavailable")
            result = _tidal_artist_out(
                details if isinstance(details, Mapping) else None
            )
            cache.set(key, result)
            return result
    except _KeyLockTimeout:
        raise _tidal_busy_http() from None


@router.post(
    "/api/artists/{artist_id}/tidal",
    response_model=ArtistTidalLinkOut,
    dependencies=[Depends(verify_mutation)],
)
def post_artist_tidal(
    artist_id: int,
    payload: ArtistTidalLinkIn,
    request: Request,
    db: Session = Depends(access.database),
    _current: User = Depends(access.admin),
) -> ArtistTidalLinkOut:
    tidal_id = payload.tidal_id
    if _check_artist_tidal_link(
        db, db.get(Artist, artist_id), artist_id, tidal_id
    ):
        return ArtistTidalLinkOut(id=artist_id, tidal_id=tidal_id)
    link = db.scalar(select(Link.id).where(Link.key == DOWNLOAD_LINK_KEY))
    if link is None:
        raise HTTPException(
            status_code=400, detail="TIDAL download account is not linked"
        )
    # Do not hold the pooled DB connection while TIDAL is being called.
    db.commit()

    settings: Settings = request.app.state.settings
    canonical_name = _fetch_tidal_artist_name(request, db, settings, tidal_id)

    timeout_ms = max(1, int(TIDAL_LINK_LOCK_TIMEOUT_SECONDS * 1000))
    try:
        db.execute(
            text("SELECT set_config('lock_timeout', :timeout, true)"),
            {"timeout": f"{timeout_ms}ms"},
        )
        monitor.lock_artist(db, artist_id)
        approvals.lock_artist_identity(db, canonical_name, tidal_id)
        fresh = db.execute(
            select(Artist)
            .where(Artist.id == artist_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if _check_artist_tidal_link(db, fresh, artist_id, tidal_id):
            return ArtistTidalLinkOut(id=artist_id, tidal_id=tidal_id)
        assert fresh is not None
        fresh.tidal_id = tidal_id
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            if _is_artist_tidal_unique_violation(exc):
                raise HTTPException(
                    status_code=409, detail=ARTIST_TIDAL_HOLDER_DETAIL
                ) from None
            raise
    except DBAPIError as exc:
        if not _is_lock_timeout_error(exc):
            raise
        db.rollback()
        raise _tidal_busy_http() from None
    return ArtistTidalLinkOut(id=artist_id, tidal_id=tidal_id)


def _resync_preview(
    request: Request,
    db: Session,
    artist: Artist,
    settings: Settings,
) -> resync.ResyncPreview:
    discography: list[dict[str, Any]] = []
    tidal_id = _string(artist.tidal_id)
    if tidal_id is not None:
        # Do not hold a pooled DB connection while waiting on TIDAL.
        db.commit()
        try:
            provider = tidal._source_provider(
                request,
                db,
                settings,
                max_wait=tidal.WEB_SOURCE_MAX_WAIT_SECONDS,
            )
        except HTTPException as exc:
            # An unlinked download account is reported as a preview blocker.
            if exc.status_code != 400:
                raise
            provider = None
        if provider is not None:
            # source_for() may query links through this session; release it
            # before the actual provider fetch.
            db.commit()
            try:
                rows = tidal._provider_operation(
                    lambda: provider.discography(tidal_id)
                )
            finally:
                close = getattr(provider, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
            if not isinstance(rows, list):
                raise HTTPException(
                    status_code=502, detail="TIDAL is unavailable"
                )
            discography = [
                {str(key): value for key, value in row.items()}
                for row in rows
                if isinstance(row, Mapping)
            ]
    return resync.build_preview(
        db, artist, settings, discography=discography
    )


def _resync_preview_out(
    preview: resync.ResyncPreview,
) -> ArtistResyncPreviewOut:
    return ArtistResyncPreviewOut(
        albums=preview.albums,
        tracks=preview.tracks,
        bytes=preview.bytes,
        paths=preview.paths,
        will_download=[
            ArtistResyncDownloadOut(
                tidal_id=str(item["tidal_id"]),
                title=str(item["title"]),
                kind=str(item["kind"]),
                release_date=item.get("release_date"),
            )
            for item in preview.will_download
        ],
        not_returning=[
            ArtistResyncNotReturningOut(
                id=int(item["id"]),
                title=str(item["title"]),
            )
            for item in preview.not_returning
        ],
        blockers=preview.blockers,
        policy=preview.policy,
        release_types=preview.release_types,
        version=preview.version,
    )


@router.get("/api/artists/{artist_id}/resync", response_model=ArtistResyncPreviewOut)
def get_artist_resync(
    artist_id: int,
    request: Request,
    db: Session = Depends(access.database),
    _current: User = Depends(access.admin),
) -> ArtistResyncPreviewOut:
    artist = db.get(Artist, artist_id)
    if artist is None:
        raise HTTPException(status_code=404, detail="Artist not found")
    settings: Settings = request.app.state.settings
    preview = _resync_preview(request, db, artist, settings)
    return _resync_preview_out(preview)


@router.post(
    "/api/artists/{artist_id}/resync",
    response_model=ArtistResyncOut,
    status_code=202,
    dependencies=[Depends(verify_mutation)],
)
def post_artist_resync(
    artist_id: int,
    payload: ArtistResyncIn,
    request: Request,
    db: Session = Depends(access.database),
    current: User = Depends(access.admin),
) -> ArtistResyncOut:
    artist = db.get(Artist, artist_id)
    if artist is None:
        raise HTTPException(status_code=404, detail="Artist not found")
    settings: Settings = request.app.state.settings
    monitor.lock_artist(db, int(artist.id))
    if resync.active_resync_exists(db, int(artist.id)):
        raise HTTPException(
            status_code=409,
            detail=f"A sync for {artist.name} is already in progress. Wait for it to finish.",
        )
    preview = _resync_preview(request, db, artist, settings)
    # _resync_preview commits while waiting on TIDAL; re-lock and re-check so
    # concurrent confirmations cannot both enqueue.
    monitor.lock_artist(db, int(artist.id))
    fresh_artist = db.get(Artist, artist_id, populate_existing=True)
    if fresh_artist is None:
        raise HTTPException(status_code=404, detail="Artist not found")
    artist = fresh_artist
    if resync.active_resync_exists(db, int(artist.id)):
        raise HTTPException(
            status_code=409,
            detail=f"A sync for {artist.name} is already in progress. Wait for it to finish.",
        )
    if payload.version != preview.version:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{artist.name} changed since you opened this. "
                "Check what will happen again."
            ),
        )
    if preview.blockers:
        raise HTTPException(status_code=409, detail=preview.blockers[0])
    if not bool(artist.monitored):
        approvals.request_activation(
            db, current, artist, queue_sync=False
        )
    job = enqueue(
        db,
        "artist_resync",
        None,
        {"artist_id": int(artist.id), "version": str(payload.version)},
        priority=PRIORITY["manual"],
    )
    extra = dict(job.extra) if isinstance(job.extra, dict) else {}
    extra["stage"] = "cleanup"
    extra["done_album_ids"] = []
    extra["manifest"] = preview.manifest
    extra["expected_version"] = payload.version
    job.extra = extra
    db.flush()
    return ArtistResyncOut(id=int(job.id))
