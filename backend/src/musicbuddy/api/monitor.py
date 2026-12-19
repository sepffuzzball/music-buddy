"""Monitoring, wanted list, release calendar and notification API routes."""

from __future__ import annotations

import hmac
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.orm import Session

from musicbuddy.api import access
from musicbuddy.api.auth import enforce_rate_limit, verify_mutation
from musicbuddy.api.schemas import OkOut
from musicbuddy.calendar import ical
from musicbuddy.core import approvals, quota
from musicbuddy.core.artwork import album_cover_url
from musicbuddy.core.config import Settings
from musicbuddy.core.security import generate_token, hash_token, utcnow
from musicbuddy.db.models import User
from musicbuddy.db.music import Album, Artist, Job, Link, Notification, Release

router = APIRouter()

MAX_WANTED_LIMIT = 200
MAX_CALENDAR_RANGE_DAYS = 400
ICAL_LOOKBACK_DAYS = 30
ADMIN_ONLY_NOTIFICATION_KINDS = ("provider_paused", "link_failed", "tidal_unlinked")

MonitorPolicy = Literal["all", "albums", "albums_eps", "future"]
ReleaseType = Literal["album", "ep", "single", "live", "compilation", "remix"]


class ArtistPatchIn(BaseModel):
    monitored: bool | None = None
    policy: MonitorPolicy | None = None
    release_types: list[ReleaseType] | None = None


class ArtistMonitoringOut(BaseModel):
    id: int
    name: str
    tidal_id: str | None
    monitored: bool
    policy: str
    release_types: list[str]


class PendingApprovalOut(BaseModel):
    id: int
    status: Literal["pending_approval"]


class WantedOut(BaseModel):
    id: int
    title: str
    artist: str
    artist_id: int
    kind: str
    date: str | None
    cover: str | None
    status: str
    tidal_id: str | None


class WantedListOut(BaseModel):
    items: list[WantedOut]
    total: int


class CalendarReleaseOut(BaseModel):
    id: int
    title: str
    artist: str
    artist_id: int
    kind: str
    date: str
    status: str
    source: str
    cover: str | None


class CalendarOut(BaseModel):
    items: list[CalendarReleaseOut]


class CalendarFeedOut(BaseModel):
    url: str


class CalendarFeedExistsOut(BaseModel):
    exists: bool


class NotificationOut(BaseModel):
    id: int
    kind: str
    title: str
    body: str
    created_at: datetime
    read: bool


class NotificationsOut(BaseModel):
    items: list[NotificationOut]
    unread: int


class NotificationsReadIn(BaseModel):
    ids: list[int] | None = None


def _date_text(value: date | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


def _release_cover(release: Release, album_cover: str | None) -> str | None:
    extra = release.extra if isinstance(release.extra, dict) else {}
    raw = extra.get("cover")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return album_cover


def _feed_url(request: Request, token: str) -> str:
    settings: Settings = request.app.state.settings
    return f"{settings.public_base_url}/calendar.ics?token={token}"


def _parse_timestamp(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _notifications_watermark(db: Session, user_id: int) -> datetime | None:
    row = db.scalar(select(Link).where(Link.key == f"notif:{user_id}"))
    if row is None or not isinstance(row.extra, dict):
        return None
    return _parse_timestamp(row.extra.get("notifications_read_before"))


def _notification_is_read(
    notification: Notification, user_id: int, watermark: datetime | None
) -> bool:
    if notification.user_id is None:
        if watermark is None:
            return False
        return notification.created_at <= watermark
    return notification.read_at is not None


@router.patch(
    "/api/artists/{artist_id}",
    response_model=ArtistMonitoringOut | PendingApprovalOut,
    dependencies=[Depends(verify_mutation)],
)
def update_artist(
    artist_id: int,
    payload: ArtistPatchIn,
    response: Response,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> ArtistMonitoringOut | PendingApprovalOut:
    artist = db.get(Artist, artist_id)
    if artist is None:
        raise HTTPException(status_code=404, detail="Artist not found")

    fields = payload.model_fields_set
    activation: tuple[str, int] | None = None
    if "monitored" in fields and payload.monitored is not None:
        if payload.monitored:
            try:
                activation = approvals.request_activation(db, current, artist)
            except quota.QuotaExceeded as exc:
                raise HTTPException(
                    status_code=429, detail="Weekly artist quota reached"
                ) from exc
        else:
            artist.monitored = False
    if "policy" in fields and payload.policy is not None:
        artist.policy = payload.policy
    if "release_types" in fields and payload.release_types is not None:
        deduped: list[str] = []
        for item in payload.release_types:
            if item not in deduped:
                deduped.append(item)
        artist.release_types = deduped

    if activation is not None and activation[0] == "pending_approval":
        db.flush()
        response.status_code = 202
        return PendingApprovalOut(id=activation[1], status="pending_approval")

    db.flush()
    return ArtistMonitoringOut(
        id=artist.id,
        name=artist.name,
        tidal_id=artist.tidal_id,
        monitored=bool(artist.monitored),
        policy=artist.policy,
        release_types=list(artist.release_types or []),
    )


@router.get("/api/wanted", response_model=WantedListOut)
def get_wanted(
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1),
    db: Session = Depends(access.database),
    _current: User = Depends(access.user),
) -> WantedListOut:
    page_limit = min(limit, MAX_WANTED_LIMIT)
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
    visible = or_(
        and_(
            Album.status.in_(("wanted", "queued", "downloading", "failed")),
            Artist.monitored.is_(True),
        ),
        pending_download,
    )

    total_raw = db.scalar(
        select(func.count(Album.id))
        .join(Artist, Album.artist_id == Artist.id)
        .where(visible)
    )
    total = int(total_raw or 0)

    rows = db.execute(
        select(Album, Artist.name)
        .join(Artist, Album.artist_id == Artist.id)
        .where(visible)
        .order_by(func.lower(Artist.name), func.lower(Album.title), Album.id)
        .offset(offset)
        .limit(page_limit)
    ).all()

    return WantedListOut(
        items=[
            WantedOut(
                id=album.id,
                title=album.title,
                artist=artist_name,
                artist_id=album.artist_id,
                kind=album.kind,
                date=_date_text(album.release_date),
                cover=album_cover_url(album),
                status=album.status,
                tidal_id=album.tidal_id,
            )
            for album, artist_name in rows
        ],
        total=total,
    )


@router.get("/api/calendar", response_model=CalendarOut)
def get_calendar(
    start: date = Query(...),
    end: date = Query(...),
    artist_id: int | None = None,
    kind: str | None = None,
    user_id: int | None = None,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> CalendarOut:
    if end < start:
        raise HTTPException(status_code=422, detail="Invalid date range")
    if (end - start).days > MAX_CALENDAR_RANGE_DAYS:
        raise HTTPException(status_code=422, detail="Date range exceeds 400 days")
    if current.role != "admin" and user_id is not None and user_id != current.id:
        raise HTTPException(status_code=403, detail="Forbidden")

    conditions: list[Any] = [
        Release.release_date.is_not(None),
        Release.release_date >= start,
        Release.release_date <= end,
    ]
    if artist_id is not None:
        conditions.append(Release.artist_id == artist_id)
    if kind is not None and kind.strip():
        conditions.append(Release.kind == kind.strip().lower())
    if user_id is not None:
        conditions.append(Artist.owner_id == user_id)

    rows = db.execute(
        select(Release, Artist.name, Album.cover)
        .join(Artist, Release.artist_id == Artist.id)
        .outerjoin(Album, Release.album_id == Album.id)
        .where(*conditions)
        .order_by(Release.release_date, Release.id)
    ).all()

    return CalendarOut(
        items=[
            CalendarReleaseOut(
                id=release.id,
                title=release.title,
                artist=artist_name,
                artist_id=release.artist_id,
                kind=release.kind,
                date=_date_text(release.release_date) or "",
                status=release.status,
                source=release.source,
                cover=_release_cover(release, album_cover),
            )
            for release, artist_name, album_cover in rows
        ]
    )


@router.get(
    "/api/calendar/feed",
    response_model=CalendarFeedExistsOut,
)
def get_calendar_feed(
    response: Response,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> CalendarFeedExistsOut:
    response.headers["Cache-Control"] = "no-store"
    key = f"ical:{current.id}"
    existing = db.scalar(select(Link).where(Link.key == key))
    return CalendarFeedExistsOut(exists=existing is not None)


@router.post(
    "/api/calendar/feed",
    response_model=CalendarFeedOut,
    dependencies=[Depends(verify_mutation)],
)
def create_calendar_feed(
    request: Request,
    response: Response,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> CalendarFeedOut:
    response.headers["Cache-Control"] = "no-store"
    key = f"ical:{current.id}"
    existing = db.scalar(select(Link).where(Link.key == key))
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail="A calendar link already exists",
            headers={"Cache-Control": "no-store"},
        )
    token = generate_token(32)
    db.add(Link(key=key, user_id=current.id, secret=hash_token(token), extra={}))
    db.flush()
    return CalendarFeedOut(url=_feed_url(request, token))


@router.post(
    "/api/calendar/feed/rotate",
    response_model=CalendarFeedOut,
    dependencies=[Depends(verify_mutation)],
)
def rotate_calendar_feed(
    request: Request,
    response: Response,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> CalendarFeedOut:
    response.headers["Cache-Control"] = "no-store"
    key = f"ical:{current.id}"
    token = generate_token(32)
    row = db.scalar(select(Link).where(Link.key == key))
    if row is None:
        row = Link(key=key, user_id=current.id, secret=hash_token(token), extra={})
        db.add(row)
    else:
        row.secret = hash_token(token)
        row.user_id = current.id
    db.flush()
    return CalendarFeedOut(url=_feed_url(request, token))


@router.get("/calendar.ics")
def calendar_ics(
    request: Request,
    token: str | None = None,
    mine: bool = False,
    db: Session = Depends(access.database),
) -> Response:
    try:
        enforce_rate_limit(request, "calendar_ics")
    except HTTPException as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.detail,
            headers={"Cache-Control": "no-store"},
        ) from exc
    if not token:
        raise HTTPException(
            status_code=404,
            detail="Not found",
            headers={"Cache-Control": "no-store"},
        )

    digest = hash_token(token)
    link_rows = db.scalars(select(Link).where(Link.key.like("ical:%"))).all()
    matched: Link | None = None
    for link_row in link_rows:
        if hmac.compare_digest(link_row.secret, digest):
            matched = link_row
    if matched is None:
        raise HTTPException(
            status_code=404,
            detail="Not found",
            headers={"Cache-Control": "no-store"},
        )

    cutoff = utcnow().date() - timedelta(days=ICAL_LOOKBACK_DAYS)
    conditions: list[Any] = [
        Artist.monitored.is_(True),
        Release.release_date.is_not(None),
        Release.release_date >= cutoff,
    ]
    if mine:
        if matched.user_id is None:
            conditions.append(false())
        else:
            conditions.append(Artist.owner_id == matched.user_id)

    release_rows = db.execute(
        select(Release, Artist.name)
        .join(Artist, Release.artist_id == Artist.id)
        .where(*conditions)
        .order_by(Release.release_date, Release.id)
    ).all()

    events = [
        {
            "id": release.id,
            "title": release.title,
            "artist": artist_name,
            "kind": release.kind,
            "date": _date_text(release.release_date) or "",
        }
        for release, artist_name in release_rows
    ]
    body = ical.render(events, calendar_name="MusicBuddy")
    return Response(
        content=body,
        media_type="text/calendar",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/notifications", response_model=NotificationsOut)
def list_notifications(
    unread: bool = False,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> NotificationsOut:
    conditions: list[Any] = [
        or_(Notification.user_id == current.id, Notification.user_id.is_(None))
    ]
    if current.role != "admin":
        conditions.append(~Notification.kind.in_(ADMIN_ONLY_NOTIFICATION_KINDS))

    rows = db.scalars(
        select(Notification)
        .where(*conditions)
        .order_by(Notification.created_at.desc(), Notification.id.desc())
    ).all()
    watermark = _notifications_watermark(db, current.id)

    items: list[NotificationOut] = []
    unread_count = 0
    for notification in rows:
        read = _notification_is_read(notification, current.id, watermark)
        if not read:
            unread_count += 1
        if unread and read:
            continue
        items.append(
            NotificationOut(
                id=notification.id,
                kind=notification.kind,
                title=notification.title,
                body=notification.body,
                created_at=notification.created_at,
                read=read,
            )
        )
    return NotificationsOut(items=items, unread=unread_count)


@router.post(
    "/api/notifications/read",
    response_model=OkOut,
    dependencies=[Depends(verify_mutation)],
)
def mark_notifications_read(
    payload: NotificationsReadIn | None = None,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> OkOut:
    conditions: list[Any] = [
        or_(Notification.user_id == current.id, Notification.user_id.is_(None))
    ]
    if current.role != "admin":
        conditions.append(~Notification.kind.in_(ADMIN_ONLY_NOTIFICATION_KINDS))

    if payload is not None and payload.ids is not None:
        if payload.ids:
            conditions.append(Notification.id.in_(payload.ids))
        else:
            conditions.append(false())

    rows = db.scalars(select(Notification).where(*conditions)).all()
    now = utcnow()
    for notification in rows:
        if notification.user_id == current.id and notification.read_at is None:
            notification.read_at = now

    shared_rows = [row for row in rows if row.user_id is None]
    if shared_rows:
        target = max(row.created_at for row in shared_rows)
        existing = _notifications_watermark(db, current.id)
        if existing is not None and existing > target:
            target = existing
        key = f"notif:{current.id}"
        link = db.scalar(select(Link).where(Link.key == key))
        if link is None:
            db.add(
                Link(
                    key=key,
                    user_id=current.id,
                    secret="",
                    extra={"notifications_read_before": target.isoformat()},
                )
            )
        else:
            extra = dict(link.extra) if isinstance(link.extra, dict) else {}
            extra["notifications_read_before"] = target.isoformat()
            link.extra = extra

    db.flush()
    return OkOut(ok=True)
