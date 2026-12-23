"""Listening stats, recent history, now playing and history import API routes."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header
from sqlalchemy.orm import Session

from musicbuddy.api import access
from musicbuddy.api.auth import verify_mutation
from musicbuddy.core.config import Settings
from musicbuddy.core.settings_store import load as load_app_settings
from musicbuddy.db.listening import NowPlaying
from musicbuddy.db.models import User
from musicbuddy.jobs.dispatch import enqueue
from musicbuddy.listening import stats as listening_stats
from musicbuddy.providers.plex import (
    PlexImage,
    PlexImageProvider,
    PlexProviderError,
    plex_image_path,
)

router = APIRouter()

IMPORT_MAX_BYTES = 200 * 1024 * 1024
COVER_CACHE_LIMIT = 64
COVER_CACHE_MAX_BYTES = 32 * 1024 * 1024
COVER_CACHE_TTL_SECONDS = 600.0
_CACHE_INIT_LOCK = threading.Lock()
IMPORT_CHUNK_BYTES = 1024 * 1024
IMPORT_MULTIPART_OVERHEAD = 1024 * 1024
IMPORT_ALLOWED_FORMATS = ("listenbrainz_zip", "lastfm_csv")
IMPORT_FORMAT_FIELD_LIMIT = 1024
IMPORT_MAX_PARTS = 4
IMPORT_MAX_PART_HEADER_BYTES = 16 * 1024


class _UploadTooLarge(Exception):
    pass


class _BadForm(Exception):
    pass


class TopArtistOut(BaseModel):
    name: str
    artist_id: int | None
    plays: int


class TopAlbumOut(BaseModel):
    title: str
    artist: str
    plays: int
    cover: str | None


class TopTrackOut(BaseModel):
    title: str
    artist: str
    plays: int


class NewArtistOut(BaseModel):
    name: str
    first_played: datetime


class StatsOut(BaseModel):
    top_artists: list[TopArtistOut]
    top_albums: list[TopAlbumOut]
    top_tracks: list[TopTrackOut]
    by_hour: list[int]
    by_weekday: list[int]
    new_artists: list[NewArtistOut]
    total_plays: int
    total_ms: int


class UserRefOut(BaseModel):
    id: int
    name: str


class RecentListenOut(BaseModel):
    id: int
    user: UserRefOut | None
    artist: str
    track: str
    release: str | None
    listened_at: datetime
    source: str
    client: str
    matched: bool


class RecentListensOut(BaseModel):
    items: list[RecentListenOut]


class NowPlayingOut(BaseModel):
    user: UserRefOut | None
    artist: str
    track: str
    release: str | None
    cover: str | None
    state: Literal["playing", "paused"]
    position_ms: int
    duration_ms: int | None
    client: str
    player: str | None
    updated_at: datetime


class NowPlayingListOut(BaseModel):
    items: list[NowPlayingOut]


class ImportOut(BaseModel):
    id: int


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _resolve_scope(
    db: Session,
    current: User,
    scope: str,
    user_id: int | None,
) -> tuple[int | None, bool]:
    if scope == "household":
        return None, True
    if scope == "me":
        return int(current.id), False
    if scope == "user":
        if current.role != "admin":
            raise HTTPException(status_code=403, detail="Admins only")
        if user_id is None or user_id <= 0:
            raise HTTPException(
                status_code=422, detail="user_id is required with scope=user"
            )
        target = db.get(User, user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="User not found")
        return int(target.id), False
    raise HTTPException(
        status_code=422, detail="scope must be me, household or user"
    )


def _resolve_stats_timezone(tz: str | None, default: str) -> str:
    if tz is None:
        return default
    if len(tz) > 64:
        raise HTTPException(status_code=422, detail="Unknown time zone.")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(status_code=422, detail="Unknown time zone.") from None
    return tz


@router.get("/api/stats", response_model=StatsOut)
def get_stats(
    request: Request,
    scope: Literal["me", "household", "user"] = "me",
    user_id: int | None = None,
    range_: Literal["week", "month", "year", "all"] = Query(
        "month", alias="range"
    ),
    tz: str | None = None,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> StatsOut:
    settings = _settings(request)
    scoped_user_id, household = _resolve_scope(db, current, scope, user_id)
    app_settings = load_app_settings(db, settings.app_key)
    timezone = _resolve_stats_timezone(tz, app_settings.timezone)
    result = listening_stats.compute_stats(
        db,
        user_id=scoped_user_id,
        household=household,
        range_=range_,
        timezone=timezone,
    )
    return StatsOut.model_validate(result)


@router.get("/api/listens/recent", response_model=RecentListensOut)
def get_recent_listens(
    scope: Literal["me", "household", "user"] = "me",
    user_id: int | None = None,
    limit: int = 50,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> RecentListensOut:
    scoped_user_id, household = _resolve_scope(db, current, scope, user_id)
    clamped = max(1, min(100, limit))
    items = listening_stats.recent_listens(
        db,
        user_id=scoped_user_id,
        household=household,
        limit=clamped,
    )
    return RecentListensOut.model_validate({"items": items})


@router.get("/api/now-playing", response_model=NowPlayingListOut)
def get_now_playing(
    request: Request,
    db: Session = Depends(access.database),
    _current: User = Depends(access.user),
) -> NowPlayingListOut:
    settings = _settings(request)
    items = listening_stats.now_playing_items(db, plex_url=settings.plex_url)
    return NowPlayingListOut.model_validate({"items": items})


class _CoverCache:
    def __init__(self) -> None:
        self._items: OrderedDict[str, tuple[float, PlexImage]] = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()
        self._inflight: dict[str, asyncio.Future[PlexImage]] = {}

    def _drop(self, key: str) -> None:
        entry = self._items.pop(key, None)
        if entry is not None:
            self._bytes -= len(entry[1].data)

    def get(self, key: str) -> PlexImage | None:
        now = time.monotonic()
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                return None
            expires, image = entry
            if expires <= now:
                self._drop(key)
                return None
            self._items.move_to_end(key)
            return image

    def set(self, key: str, image: PlexImage) -> None:
        expires = time.monotonic() + COVER_CACHE_TTL_SECONDS
        with self._lock:
            existing = self._items.get(key)
            if existing is not None:
                self._bytes -= len(existing[1].data)
            self._items[key] = (expires, image)
            self._bytes += len(image.data)
            self._items.move_to_end(key)
            while self._items and (
                len(self._items) > COVER_CACHE_LIMIT
                or self._bytes > COVER_CACHE_MAX_BYTES
            ):
                self._drop(next(iter(self._items)))

    def begin_fetch(self, key: str) -> tuple[asyncio.Future[PlexImage], bool]:
        with self._lock:
            future = self._inflight.get(key)
            if future is not None:
                return future, False
            future = asyncio.get_running_loop().create_future()
            self._inflight[key] = future
            return future, True

    def finish_fetch(self, key: str, future: asyncio.Future[PlexImage]) -> None:
        with self._lock:
            if self._inflight.get(key) is future:
                del self._inflight[key]


def _cover_cache(request: Request) -> _CoverCache:
    cache: _CoverCache | None = getattr(
        request.app.state, "now_playing_cover_cache", None
    )
    if cache is None:
        with _CACHE_INIT_LOCK:
            cache = getattr(request.app.state, "now_playing_cover_cache", None)
            if cache is None:
                cache = _CoverCache()
                request.app.state.now_playing_cover_cache = cache
    return cache


@router.get("/api/now-playing/{now_playing_id}/cover")
async def get_now_playing_cover(
    now_playing_id: int,
    request: Request,
    db: Session = Depends(access.database),
    _current: User = Depends(access.user),
) -> Response:
    settings = _settings(request)
    provider: PlexImageProvider | None = getattr(
        request.app.state, "plex_image_provider", None
    )
    if not settings.plex_url.strip() or provider is None:
        raise HTTPException(status_code=404, detail="Artwork not available")
    def load_cover() -> str:
        factory = request.app.state.session_factory
        if factory is None:
            raise RuntimeError("Database is not configured")
        with factory() as session:
            row = session.get(NowPlaying, now_playing_id)
            if row is None:
                raise HTTPException(status_code=404, detail="Now playing not found")
            return row.cover or ""

    cover = await anyio.to_thread.run_sync(load_cover)
    path = plex_image_path(cover, settings.plex_url)
    if path is None:
        raise HTTPException(status_code=404, detail="Artwork not available")
    cache = _cover_cache(request)
    image = cache.get(path)
    if image is None:
        future, leader = cache.begin_fetch(path)
        if not leader:
            image = await asyncio.shield(future)
        else:
            try:
                image = await provider.fetch_image(path)
            except PlexProviderError:
                error = HTTPException(
                    status_code=502,
                    detail="Couldn't load artwork from Plex.",
                )
                future.set_exception(error)
                future.exception()
                raise error from None
            except BaseException as exc:
                future.set_exception(exc)
                future.exception()
                raise
            else:
                cache.set(path, image)
                future.set_result(image)
            finally:
                cache.finish_fetch(path, future)
    return Response(
        content=image.data,
        media_type=image.content_type,
        headers={
            "Cache-Control": "private, max-age=300",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _declared_length(request: Request) -> int | None:
    raw = request.headers.get("content-length")
    if raw is None:
        return None
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    return value if value >= 0 else None


async def _stream_import_upload(
    request: Request, directory: Path
) -> tuple[Path, str, str, int]:
    content_type = request.headers.get("content-type", "")
    parsed_type, params = parse_options_header(content_type)
    if parsed_type != b"multipart/form-data":
        raise HTTPException(status_code=422, detail="Expected multipart form data")
    boundary = params.get(b"boundary")
    if not boundary:
        raise HTTPException(status_code=422, detail="Invalid multipart form")

    part_path: Path | None = None
    handle: Any = None
    filename = ""
    format_buffer = bytearray()
    total = 0
    seen_file = False
    part_count = 0
    part_header_bytes = 0

    headers: dict[bytes, bytes] = {}
    header_field = bytearray()
    header_value = bytearray()
    current_kind: str | None = None

    def on_part_begin() -> None:
        nonlocal current_kind, part_count, part_header_bytes
        part_count += 1
        if part_count > IMPORT_MAX_PARTS:
            raise _BadForm("Invalid multipart form")
        part_header_bytes = 0
        headers.clear()
        header_field.clear()
        header_value.clear()
        current_kind = None

    def _add_header_bytes(size: int) -> None:
        nonlocal part_header_bytes
        part_header_bytes += size
        if part_header_bytes > IMPORT_MAX_PART_HEADER_BYTES:
            raise _BadForm("Invalid multipart form")

    def on_header_field(data: bytes, start: int, end: int) -> None:
        _add_header_bytes(end - start)
        header_field.extend(data[start:end])

    def on_header_value(data: bytes, start: int, end: int) -> None:
        _add_header_bytes(end - start)
        header_value.extend(data[start:end])

    def on_header_end() -> None:
        _add_header_bytes(4)
        headers[bytes(header_field).strip().lower()] = bytes(header_value).strip()
        header_field.clear()
        header_value.clear()

    def on_headers_finished() -> None:
        nonlocal current_kind, filename, part_path, handle, seen_file
        disposition = headers.get(b"content-disposition", b"")
        _, options = parse_options_header(disposition)
        name = options.get(b"name", b"")
        if name == b"file":
            if seen_file:
                raise _BadForm("Invalid multipart form")
            seen_file = True
            raw_filename = options.get(b"filename")
            filename = (
                raw_filename.decode("utf-8", errors="replace")
                if raw_filename is not None
                else ""
            )
            part_path = directory / f"{uuid4().hex}.part"
            handle = part_path.open("wb")
            current_kind = "file"
        elif name == b"format":
            current_kind = "format"
        else:
            current_kind = None

    def on_part_data(data: bytes, start: int, end: int) -> None:
        nonlocal total
        chunk = data[start:end]
        if current_kind == "file" and handle is not None:
            total += len(chunk)
            if total > IMPORT_MAX_BYTES:
                raise _UploadTooLarge
            handle.write(chunk)
        elif current_kind == "format":
            if len(format_buffer) + len(chunk) > IMPORT_FORMAT_FIELD_LIMIT:
                raise _BadForm("Invalid multipart form")
            format_buffer.extend(chunk)

    def on_part_end() -> None:
        nonlocal current_kind, handle
        if current_kind == "file" and handle is not None:
            handle.flush()
            handle.close()
            handle = None
        current_kind = None

    callbacks = {
        "on_part_begin": on_part_begin,
        "on_header_field": on_header_field,
        "on_header_value": on_header_value,
        "on_header_end": on_header_end,
        "on_headers_finished": on_headers_finished,
        "on_part_data": on_part_data,
        "on_part_end": on_part_end,
    }
    request_bytes = 0
    max_request_bytes = IMPORT_MAX_BYTES + IMPORT_MULTIPART_OVERHEAD
    ok = False

    def cleanup() -> None:
        nonlocal handle
        if handle is not None and not handle.closed:
            handle.close()
        if not ok and part_path is not None:
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass

    try:
        try:
            parser = MultipartParser(boundary, cast(Any, callbacks))
            async for chunk in request.stream():
                if chunk:
                    request_bytes += len(chunk)
                    if request_bytes > max_request_bytes:
                        raise _UploadTooLarge
                    await anyio.to_thread.run_sync(parser.write, chunk)
            await anyio.to_thread.run_sync(parser.finalize)
        except _UploadTooLarge as exc:
            raise HTTPException(
                status_code=413, detail="That file is over 200 MiB"
            ) from exc
        except _BadForm as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except MultipartParseError as exc:
            raise HTTPException(
                status_code=422, detail="Invalid multipart form"
            ) from exc
        ok = True
    finally:
        await anyio.to_thread.run_sync(cleanup)
    if part_path is None:
        raise HTTPException(status_code=422, detail="file is required")
    return (
        part_path,
        filename,
        format_buffer.decode("utf-8", errors="replace").strip(),
        total,
    )


@router.post(
    "/api/listens/import",
    response_model=ImportOut,
    status_code=202,
    dependencies=[Depends(verify_mutation)],
)
async def import_listens(
    request: Request,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> ImportOut:
    settings = _settings(request)
    declared = _declared_length(request)
    if (
        declared is not None
        and declared > IMPORT_MAX_BYTES + IMPORT_MULTIPART_OVERHEAD
    ):
        raise HTTPException(status_code=413, detail="That file is over 200 MiB")
    directory = Path(settings.staging_path) / "imports"
    await anyio.to_thread.run_sync(
        lambda: directory.mkdir(parents=True, exist_ok=True)
    )
    part_path, filename, import_format, total = await _stream_import_upload(
        request, directory
    )

    def remove_part() -> None:
        part_path.unlink(missing_ok=True)

    if import_format not in IMPORT_ALLOWED_FORMATS:
        await anyio.to_thread.run_sync(remove_part)
        raise HTTPException(
            status_code=422,
            detail="format must be listenbrainz_zip or lastfm_csv",
        )
    if total == 0:
        await anyio.to_thread.run_sync(remove_part)
        raise HTTPException(status_code=422, detail="That file is empty")
    suffix = Path(filename).suffix.lower()
    if suffix not in (".zip", ".json", ".jsonl", ".csv"):
        suffix = ".zip" if import_format == "listenbrainz_zip" else ".csv"
    destination = part_path.with_suffix(suffix)
    await anyio.to_thread.run_sync(
        lambda: part_path.replace(destination)
    )

    user_id = int(current.id)
    payload: dict[str, Any] = {
        "path": str(destination),
        "user_id": user_id,
        "format": import_format,
    }

    def create_job() -> int:
        factory = request.app.state.session_factory
        if factory is None:
            raise RuntimeError("Database is not configured")
        with factory() as session:
            job = enqueue(
                session, "listen_import", user_id, payload
            )
            job_id = int(job.id)
            session.commit()
            return job_id

    try:
        job_id = await anyio.to_thread.run_sync(create_job)
    except Exception:
        await anyio.to_thread.run_sync(
            lambda: destination.unlink(missing_ok=True)
        )
        raise
    return ImportOut(id=job_id)


__all__ = ["IMPORT_MAX_BYTES", "router"]
