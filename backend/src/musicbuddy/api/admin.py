"""Admin settings, limits, schedules, approvals and user API routes."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StrictBool, ValidationError, field_validator
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from musicbuddy.api import access
from musicbuddy.api.auth import AdminUserOut, serialize_admin_user, verify_mutation
from musicbuddy.api.schemas import OkOut
from musicbuddy.core import approvals, limiter, quota, settings_store
from musicbuddy.core.config import Settings
from musicbuddy.core.notify import notify
from musicbuddy.core.security import utcnow
from musicbuddy.core.settings_store import AppSettings
from musicbuddy.db.models import User, UserSession
from musicbuddy.db.music import (
    Album,
    Artist,
    Job,
    ProviderState,
    SchedulerRun,
    UsageDaily,
)

router = APIRouter()


class IdOut(BaseModel):
    id: int


class UserPatchIn(BaseModel):
    needs_approval: bool | None = None
    quota_artists_week: int | None = Field(default=None, ge=0)
    quota_gb_week: int | None = Field(default=None, ge=0)
    plex_login_granted: StrictBool | None = None

    @field_validator("plex_login_granted")
    @classmethod
    def _plex_login_granted_not_null(cls, value: bool | None) -> bool | None:
        if value is None:
            raise ValueError("plex_login_granted cannot be null")
        return value


class UsageTodayOut(BaseModel):
    tracks: int
    bytes: int


class CapsOut(BaseModel):
    tracks: int
    gb: float


class ProviderLimitOut(BaseModel):
    provider: str
    blocked_until: str | None
    consecutive_429: int


class LimitsOut(BaseModel):
    usage_today: UsageTodayOut
    caps: CapsOut
    providers: list[ProviderLimitOut]
    quiet_now: bool
    disk_ok: bool
    queue_depth: int


class ScheduleOut(BaseModel):
    name: str
    cron: str
    last_run: datetime | None
    next_run: datetime | None


class SchedulesOut(BaseModel):
    items: list[ScheduleOut]


class ApprovalUserOut(BaseModel):
    id: int
    name: str


class ApprovalOut(BaseModel):
    id: int
    kind: str
    title: str
    user: ApprovalUserOut | None
    created_at: datetime


class ApprovalsOut(BaseModel):
    items: list[ApprovalOut]


def _validation_errors(exc: ValidationError) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    for err in exc.errors(include_url=False):
        loc: list[Any] = ["body", *err.get("loc", ())]
        errors.append(
            {
                "loc": loc,
                "msg": str(err.get("msg", "Invalid value")),
                "type": str(err.get("type", "value_error")),
            }
        )
    return errors


def _generic_job_title(kind: str) -> str:
    label = kind.replace("_", " ").strip()
    if not label:
        return "Job"
    return label[:1].upper() + label[1:]


def _download_tidal_id(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    raw = payload.get("tidal_id")
    if not isinstance(raw, str) or not raw or len(raw) > 32 or not raw.isdigit():
        return None
    return raw


def _payload_artist_id(payload: object) -> int | None:
    if not isinstance(payload, dict):
        return None
    raw = payload.get("artist_id")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return None


@router.get("/api/settings", response_model=dict[str, Any])
def get_settings(
    request: Request,
    db: Session = Depends(access.database),
    _admin: User = Depends(access.admin),
) -> dict[str, Any]:
    app_key = request.app.state.settings.app_key
    return settings_store.public_view(settings_store.load(db, app_key))


@router.patch(
    "/api/settings",
    response_model=dict[str, Any],
    dependencies=[Depends(verify_mutation)],
)
def patch_settings(
    payload: dict[str, Any],
    request: Request,
    db: Session = Depends(access.database),
    _admin: User = Depends(access.admin),
) -> dict[str, Any]:
    unknown = sorted(set(payload) - set(AppSettings.model_fields))
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=[
                {"loc": ["body", key], "msg": "Unknown setting", "type": "value_error"}
                for key in unknown
            ],
        )

    current = settings_store.load(db, request.app.state.settings.app_key)
    if "quiet_hours_start" in payload or "quiet_hours_end" in payload:
        start = payload.get("quiet_hours_start", current.quiet_hours_start)
        end = payload.get("quiet_hours_end", current.quiet_hours_end)
        if (start is None) != (end is None):
            missing = "quiet_hours_end" if start is not None else "quiet_hours_start"
            raise HTTPException(
                status_code=422,
                detail=[
                    {
                        "loc": ["body", missing],
                        "msg": "Set both start and end, or neither",
                        "type": "value_error",
                    }
                ],
            )

    try:
        updated = settings_store.update(
            db, payload, app_key=request.app.state.settings.app_key
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=_validation_errors(exc)) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=[{"loc": ["body"], "msg": str(exc), "type": "value_error"}],
        ) from exc
    return settings_store.public_view(updated)


@router.post(
    "/api/settings/notifications/test",
    response_model=OkOut,
    dependencies=[Depends(verify_mutation)],
)
def test_notifications(
    db: Session = Depends(access.database),
    current: User = Depends(access.admin),
) -> OkOut:
    app_settings = settings_store.load(db)
    notify(
        db,
        kind="test",
        title="Test notification",
        body="MusicBuddy notifications are working.",
        user_id=current.id,
        settings=app_settings,
    )
    return OkOut(ok=True)


@router.get("/api/limits", response_model=LimitsOut)
def get_limits(
    request: Request,
    db: Session = Depends(access.database),
    _admin: User = Depends(access.admin),
) -> LimitsOut:
    app_settings = settings_store.load(db)
    today = utcnow().astimezone(ZoneInfo(app_settings.timezone)).date()
    usage = db.scalar(
        select(UsageDaily).where(
            UsageDaily.day == today,
            UsageDaily.provider == limiter.TIDAL_PROVIDER,
        )
    )
    tracks = int(usage.tracks) if usage is not None else 0
    used_bytes = int(usage.bytes) if usage is not None else 0

    states = db.scalars(select(ProviderState).order_by(ProviderState.provider)).all()
    providers: list[ProviderLimitOut] = []
    for state in states:
        blocked = limiter.blocked_until(db, state.provider)
        providers.append(
            ProviderLimitOut(
                provider=state.provider,
                blocked_until=blocked.isoformat() if blocked is not None else None,
                consecutive_429=int(state.consecutive_429),
            )
        )

    queue_depth_raw = db.scalar(
        select(func.count(Job.id)).where(Job.status == "queued")
    )
    queue_depth = int(queue_depth_raw or 0)

    settings: Settings = request.app.state.settings
    return LimitsOut(
        usage_today=UsageTodayOut(tracks=tracks, bytes=used_bytes),
        caps=CapsOut(tracks=int(app_settings.daily_tracks), gb=float(app_settings.daily_gb)),
        providers=providers,
        quiet_now=limiter.in_quiet_hours(utcnow(), app_settings),
        disk_ok=limiter.disk_ok(Path(settings.library_path), app_settings),
        queue_depth=queue_depth,
    )


@router.get("/api/schedules", response_model=SchedulesOut)
def get_schedules(
    db: Session = Depends(access.database),
    _admin: User = Depends(access.admin),
) -> SchedulesOut:
    app_settings = settings_store.load(db)
    runs = {
        run.name: run
        for run in db.scalars(select(SchedulerRun)).all()
    }
    items = [
        ScheduleOut(
            name=name,
            cron=cron,
            last_run=runs[name].last_run if name in runs else None,
            next_run=runs[name].next_run if name in runs else None,
        )
        for name, cron in app_settings.schedules.items()
    ]
    return SchedulesOut(items=items)


@router.get("/api/approvals", response_model=ApprovalsOut)
def get_approvals(
    db: Session = Depends(access.database),
    _admin: User = Depends(access.admin),
) -> ApprovalsOut:
    jobs = db.scalars(
        select(Job)
        .where(Job.status == "pending_approval")
        .order_by(Job.created_at.asc(), Job.id.asc())
    ).all()

    tidal_ids: set[str] = set()
    artist_ids: set[int] = set()
    user_ids: set[int] = set()
    for job in jobs:
        if job.user_id is not None:
            user_ids.add(job.user_id)
        kind = str(job.kind or "").strip().lower()
        if kind == "download":
            tidal_id = _download_tidal_id(job.payload)
            if tidal_id is not None:
                tidal_ids.add(tidal_id)
        elif kind == "monitor_artist":
            artist_id = _payload_artist_id(job.payload)
            if artist_id is not None:
                artist_ids.add(artist_id)

    album_titles: dict[str, str] = {}
    if tidal_ids:
        album_rows = db.execute(
            select(Album.tidal_id, Album.title)
            .where(Album.tidal_id.in_(tidal_ids))
            .order_by(Album.id)
        ).all()
        for album_tidal_id, title in album_rows:
            if album_tidal_id is not None:
                album_titles.setdefault(str(album_tidal_id), title)

    artist_names: dict[int, str] = {}
    if artist_ids:
        artist_rows = db.execute(
            select(Artist.id, Artist.name).where(Artist.id.in_(artist_ids))
        ).all()
        artist_names = {int(artist_id): name for artist_id, name in artist_rows}

    users: dict[int, ApprovalUserOut] = {}
    if user_ids:
        user_rows = db.execute(
            select(User.id, User.name).where(User.id.in_(user_ids))
        ).all()
        users = {
            int(approval_user_id): ApprovalUserOut(
                id=int(approval_user_id), name=name
            )
            for approval_user_id, name in user_rows
        }

    items: list[ApprovalOut] = []
    for job in jobs:
        kind = str(job.kind or "").strip().lower()
        if kind == "download":
            tidal_id = _download_tidal_id(job.payload)
            title = album_titles.get(tidal_id, "Download") if tidal_id is not None else "Download"
        elif kind == "monitor_artist":
            artist_id = _payload_artist_id(job.payload)
            title = artist_names.get(artist_id, "Artist") if artist_id is not None else "Artist"
        else:
            title = _generic_job_title(kind)
        items.append(
            ApprovalOut(
                id=job.id,
                kind=job.kind,
                title=title,
                user=users.get(job.user_id) if job.user_id is not None else None,
                created_at=job.created_at,
            )
        )
    return ApprovalsOut(items=items)


@router.post(
    "/api/approvals/{approval_id}/{action}",
    response_model=IdOut,
    dependencies=[Depends(verify_mutation)],
)
def decide_approval(
    approval_id: int,
    action: Literal["approve", "reject"],
    db: Session = Depends(access.database),
    current: User = Depends(access.admin),
) -> IdOut:
    job = db.get(Job, approval_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Approval not found")

    try:
        if action == "reject":
            approvals.reject(db, current, job)
        else:
            approvals.approve(db, current, job)
    except approvals.NotPendingApproval as exc:
        raise HTTPException(status_code=409, detail="Not pending approval") from exc
    except approvals.ArtistConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except quota.QuotaExceeded as exc:
        raise HTTPException(
            status_code=409, detail="Member's weekly quota reached"
        ) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Artist not found") from exc

    db.flush()
    return IdOut(id=job.id)


@router.patch(
    "/api/users/{user_id}",
    response_model=AdminUserOut,
    dependencies=[Depends(verify_mutation)],
)
def patch_user(
    user_id: int,
    payload: UserPatchIn,
    request: Request,
    db: Session = Depends(access.database),
    _admin: User = Depends(access.admin),
) -> AdminUserOut:
    user = db.execute(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")

    settings: Settings = request.app.state.settings
    fields = payload.model_fields_set
    if "plex_login_granted" in fields:
        value = payload.plex_login_granted
        if value is None:
            raise HTTPException(
                status_code=422, detail="plex_login_granted cannot be null"
            )
        account_id = user.plex_account_id
        if (
            user.disabled
            or user.auth_source != "plex"
            or account_id is None
            or isinstance(account_id, bool)
            or account_id <= 0
            or account_id in settings.plex_eligible_ids
        ):
            raise HTTPException(
                status_code=409,
                detail="Plex login grant cannot be changed for this user",
            )
        if value:
            user.plex_login_granted = True
            user.role = "member"
        else:
            user.plex_login_granted = False
            user.plex_token_encrypted = None
            db.execute(delete(UserSession).where(UserSession.user_id == user.id))

    if "needs_approval" in fields and payload.needs_approval is not None:
        user.needs_approval = payload.needs_approval
    if "quota_artists_week" in fields:
        user.quota_artists_week = payload.quota_artists_week
    if "quota_gb_week" in fields:
        user.quota_gb_week = payload.quota_gb_week
    db.flush()
    return serialize_admin_user(user, settings)
