"""Discovery feed, feedback, refresh and preferences API routes (DIS-06..09, USR-04, USR-08)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from musicbuddy.api import access
from musicbuddy.api.auth import enforce_rate_limit, verify_mutation
from musicbuddy.api.schemas import OkOut
from musicbuddy.core import quota, settings_store
from musicbuddy.core.config import Settings
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.db.discovery import (
    DiscoveryAutoAdd,
    DiscoveryFeedback,
    DiscoveryPrefs,
    Recommendation,
)
from musicbuddy.db.models import User
from musicbuddy.db.music import Job
from musicbuddy.discovery import actions, engine
from musicbuddy.discovery.providers import providers_for
from musicbuddy.jobs.dispatch import enqueue
from musicbuddy.jobs.registry import PRIORITY
from musicbuddy.providers.tidal import TidalNotLinkedError

router = APIRouter()

REFRESH_RATE_LIMIT = 6
REFRESH_RATE_WINDOW_SECONDS = 3600
DEFAULT_MIN_SCORE = 70
DEFAULT_WEEKLY_CAP = 2
AUTO_ADD_WINDOW_DAYS = 7
TIDAL_NOT_CONNECTED = "TIDAL isn't connected, so albums can't be grabbed yet."
ARTIST_IDENTITY_CONFLICT = (
    "This artist matches two different library entries. "
    "An admin needs to fix them before it can be added."
)


class IdOut(BaseModel):
    id: int


class TopTrackOut(BaseModel):
    title: str
    url: str


class DiscoverItemOut(BaseModel):
    id: int
    artist_key: str
    name: str
    image: str | None
    genres: list[str]
    top_tracks: list[TopTrackOut]
    tidal_url: str | None
    score: int
    explanation: str
    sources: list[str]


class RefreshJobOut(BaseModel):
    id: int
    status: str
    progress: int


class DiscoverFeedOut(BaseModel):
    items: list[DiscoverItemOut]
    computed_at: str | None
    refreshing: bool
    empty_reason: Literal["not_computed", "no_history", "all_hidden"] | None
    refresh_job: RefreshJobOut | None


class RefreshIn(BaseModel):
    scope: Literal["me", "household"] = "me"


class AddOut(BaseModel):
    status: Literal["monitoring", "pending_approval"]
    artist_id: int | None


class GrabOut(BaseModel):
    status: Literal["queued", "pending_approval", "no_album"]
    artist_id: int | None
    job_id: int | None


class SnoozeIn(BaseModel):
    days: int | None = Field(default=None, ge=1, le=365)


class SnoozeOut(BaseModel):
    ok: bool
    until: str


class FeedbackItemOut(BaseModel):
    artist_key: str
    name: str
    kind: Literal["dismissed", "snoozed"]
    until: str | None


class FeedbackOut(BaseModel):
    items: list[FeedbackItemOut]


class DiscoveryPrefsOut(BaseModel):
    auto_add: bool
    min_score: int
    weekly_cap: int
    needs_approval: bool
    auto_adds_this_week: int


class DiscoveryPrefsPatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    auto_add: bool | None = None
    min_score: int | None = Field(default=None, ge=0, le=100)
    weekly_cap: int | None = Field(default=None, ge=0, le=20)

    @model_validator(mode="after")
    def _reject_explicit_null(self) -> DiscoveryPrefsPatchIn:
        for name in ("auto_add", "min_score", "weekly_cap"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _conflict(detail: str, code: str) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": detail, "code": code},
    )


def _paused_http(exc: ProviderBlocked) -> HTTPException:
    until = exc.until
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    retry_after = max(0, math.ceil((until - utcnow()).total_seconds()))
    return HTTPException(
        status_code=503,
        detail=f"TIDAL is paused until {until.isoformat()}",
        headers={"Retry-After": str(retry_after)},
    )


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _strings(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str)]


def _top_tracks(value: object) -> list[TopTrackOut]:
    if not isinstance(value, list):
        return []
    tracks: list[TopTrackOut] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        url = item.get("url")
        if isinstance(title, str) and isinstance(url, str):
            tracks.append(TopTrackOut(title=title, url=url))
    return tracks


def _item_out(rec: Recommendation) -> DiscoverItemOut:
    return DiscoverItemOut(
        id=int(rec.id),
        artist_key=rec.artist_key,
        name=rec.name,
        image=rec.image,
        genres=_strings(rec.genres),
        top_tracks=_top_tracks(rec.top_tracks),
        tidal_url=rec.tidal_url,
        score=int(rec.score),
        explanation=rec.explanation or "",
        sources=_strings(rec.sources),
    )


def _payload_user_id(payload: dict[str, Any]) -> int | None:
    raw = payload.get("user_id")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return None


def _refresh_jobs_for_scope(
    db: Session, scope: str, user_id: int | None
) -> list[Job]:
    jobs = db.scalars(
        select(Job).where(Job.kind == "discovery_refresh")
    ).all()
    matched: list[Job] = []
    for job in jobs:
        payload = job.payload if isinstance(job.payload, dict) else {}
        payload_scope = payload.get("scope")
        if payload_scope == "all":
            matched.append(job)
        elif scope == "household" and payload_scope == "household":
            matched.append(job)
        elif (
            scope == "user"
            and payload_scope == "user"
            and _payload_user_id(payload) == user_id
        ):
            matched.append(job)
    return matched


def _active_refresh_job(
    db: Session, scope: str, user_id: int | None
) -> Job | None:
    active = [
        job
        for job in _refresh_jobs_for_scope(db, scope, user_id)
        if str(job.status or "").strip().lower() in ("queued", "running")
    ]
    if not active:
        return None
    return max(active, key=lambda job: int(job.id or 0))


def _last_computed_at(
    db: Session, scope: str, user_id: int | None
) -> datetime | None:
    latest: datetime | None = None
    for job in _refresh_jobs_for_scope(db, scope, user_id):
        if str(job.status or "").strip().lower() not in (
            "done",
            "completed",
            "succeeded",
        ):
            continue
        finished = job.finished_at or job.started_at or job.created_at
        if finished is not None and (latest is None or finished > latest):
            latest = finished
    return latest


def _load_rec(db: Session, current: User, rec_id: int) -> Recommendation:
    rec = db.get(Recommendation, rec_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Recommendation not found")
    if (
        rec.user_id is not None
        and current.role != "admin"
        and int(rec.user_id) != int(current.id)
    ):
        raise HTTPException(status_code=404, detail="Recommendation not found")
    return rec


def _actor_for(db: Session, current: User, rec: Recommendation) -> User:
    """Personal picks act for their owner; household picks act for the caller."""
    if rec.user_id is None:
        return current
    if int(rec.user_id) == int(current.id):
        return current
    owner = db.get(User, int(rec.user_id))
    return owner if owner is not None else current


@router.get("/api/discover", response_model=DiscoverFeedOut)
def get_discover(
    scope: Literal["me", "household", "user"] = Query(default="me"),
    user_id: int | None = Query(default=None, ge=1),
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> DiscoverFeedOut:
    if scope == "user":
        if current.role != "admin":
            raise HTTPException(status_code=403, detail="Admin required")
        if user_id is None:
            raise HTTPException(
                status_code=422, detail="user_id is required with scope=user"
            )
        target = db.get(User, user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="User not found")
        owner_id: int | None = user_id
        feed_scope = "user"
    elif scope == "household":
        owner_id = None
        feed_scope = "household"
    else:
        owner_id = int(current.id)
        feed_scope = "user"

    condition = (
        Recommendation.user_id.is_(None)
        if owner_id is None
        else Recommendation.user_id == owner_id
    )
    rows = list(
        db.scalars(
            select(Recommendation)
            .where(condition)
            .order_by(Recommendation.score.desc(), Recommendation.id.asc())
        ).all()
    )
    feedback_viewer_id = (
        int(current.id) if owner_id is None else int(owner_id)
    )
    visible_rows = engine.visible(db, feedback_viewer_id, rows)
    rec_computed = max((row.computed_at for row in rows), default=None)
    computed_at = rec_computed
    if computed_at is None and not rows:
        computed_at = _last_computed_at(db, feed_scope, owner_id)
    items = [_item_out(rec) for rec in visible_rows]
    empty_reason: Literal["not_computed", "no_history", "all_hidden"] | None = None
    if not items:
        if rows:
            empty_reason = "all_hidden"
        elif computed_at is None:
            empty_reason = "not_computed"
        else:
            empty_reason = "no_history"
    active_job = _active_refresh_job(db, feed_scope, owner_id)
    refresh_job = (
        RefreshJobOut(
            id=int(active_job.id),
            status=str(active_job.status or ""),
            progress=int(active_job.progress or 0),
        )
        if active_job is not None
        else None
    )
    return DiscoverFeedOut(
        items=items,
        computed_at=_iso(computed_at),
        refreshing=refresh_job is not None,
        empty_reason=empty_reason,
        refresh_job=refresh_job,
    )


@router.post(
    "/api/discover/refresh",
    response_model=IdOut,
    status_code=202,
    dependencies=[Depends(verify_mutation)],
)
def refresh_discover(
    payload: RefreshIn,
    request: Request,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> IdOut:
    enforce_rate_limit(
        request,
        f"discover_refresh:{int(current.id)}",
        max_attempts=REFRESH_RATE_LIMIT,
        window_seconds=REFRESH_RATE_WINDOW_SECONDS,
        client_scoped=False,
        db=db,
    )
    if payload.scope == "household":
        job = enqueue(
            db,
            "discovery_refresh",
            None,
            {"scope": "household"},
            priority=PRIORITY["discovery"],
        )
    else:
        job = enqueue(
            db,
            "discovery_refresh",
            int(current.id),
            {"scope": "user", "user_id": int(current.id)},
            priority=PRIORITY["discovery"],
        )
    db.flush()
    return IdOut(id=int(job.id))


@router.post(
    "/api/discover/{rec_id}/add",
    response_model=AddOut,
    dependencies=[Depends(verify_mutation)],
)
def add_recommendation(
    rec_id: int,
    request: Request,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> AddOut | JSONResponse:
    rec = _load_rec(db, current, rec_id)
    actor = _actor_for(db, current, rec)
    settings = _settings(request)
    try:
        providers = providers_for(db, settings)
        result = actions.add_and_monitor(db, settings, actor, rec, providers)
    except ProviderBlocked as exc:
        raise _paused_http(exc) from exc
    except quota.QuotaExceeded as exc:
        raise HTTPException(
            status_code=429, detail="Weekly artist quota reached"
        ) from exc
    except actions.ArtistIdentityConflict:
        return _conflict(ARTIST_IDENTITY_CONFLICT, "artist_identity_conflict")
    db.flush()
    status = str(result.get("status") or "")
    artist_id = result.get("artist_id")
    return AddOut(
        status=cast(Literal["monitoring", "pending_approval"], status),
        artist_id=int(artist_id) if artist_id is not None else None,
    )


@router.post(
    "/api/discover/{rec_id}/grab",
    response_model=GrabOut,
    dependencies=[Depends(verify_mutation)],
)
def grab_recommendation(
    rec_id: int,
    request: Request,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> GrabOut | JSONResponse:
    rec = _load_rec(db, current, rec_id)
    actor = _actor_for(db, current, rec)
    settings = _settings(request)
    try:
        providers = providers_for(db, settings)
    except TidalNotLinkedError:
        return _conflict(TIDAL_NOT_CONNECTED, "tidal_not_connected")
    except ProviderBlocked as exc:
        raise _paused_http(exc) from exc
    if providers.catalog is None:
        return _conflict(TIDAL_NOT_CONNECTED, "tidal_not_connected")
    try:
        result = actions.grab_album(db, settings, actor, rec, providers)
    except TidalNotLinkedError:
        return _conflict(TIDAL_NOT_CONNECTED, "tidal_not_connected")
    except ProviderBlocked as exc:
        raise _paused_http(exc) from exc
    except quota.QuotaExceeded as exc:
        raise HTTPException(
            status_code=429, detail="Weekly download quota reached"
        ) from exc
    except actions.ArtistIdentityConflict:
        return _conflict(ARTIST_IDENTITY_CONFLICT, "artist_identity_conflict")
    db.flush()
    status = str(result.get("status") or "")
    artist_id = result.get("artist_id")
    job_id = result.get("job_id")
    return GrabOut(
        status=cast(
            Literal["queued", "pending_approval", "no_album"], status
        ),
        artist_id=int(artist_id) if artist_id is not None else None,
        job_id=int(job_id) if job_id is not None else None,
    )


@router.post(
    "/api/discover/{rec_id}/dismiss",
    response_model=OkOut,
    dependencies=[Depends(verify_mutation)],
)
def dismiss_recommendation(
    rec_id: int,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> OkOut:
    rec = _load_rec(db, current, rec_id)
    actor = _actor_for(db, current, rec)
    actions.dismiss(db, actor, rec)
    db.flush()
    return OkOut(ok=True)


@router.post(
    "/api/discover/{rec_id}/snooze",
    response_model=SnoozeOut,
    dependencies=[Depends(verify_mutation)],
)
def snooze_recommendation(
    rec_id: int,
    payload: SnoozeIn | None = None,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> SnoozeOut:
    rec = _load_rec(db, current, rec_id)
    actor = _actor_for(db, current, rec)
    days = payload.days if payload is not None else None
    if days is None:
        actions.snooze(db, actor, rec)
    else:
        actions.snooze(db, actor, rec, days=days)
    db.flush()
    feedback = db.scalar(
        select(DiscoveryFeedback).where(
            DiscoveryFeedback.user_id == actor.id,
            DiscoveryFeedback.artist_key == rec.artist_key,
        )
    )
    if feedback is not None and feedback.until is not None:
        until = _iso(feedback.until)
    else:
        default_days = int(settings_store.load(db).discovery.snooze_days)
        until = _iso(utcnow() + timedelta(days=days if days is not None else default_days))
    return SnoozeOut(ok=True, until=until or "")


@router.get("/api/discover/feedback", response_model=FeedbackOut)
def list_feedback(
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> FeedbackOut:
    now = utcnow()
    rows = db.scalars(
        select(DiscoveryFeedback)
        .where(
            DiscoveryFeedback.user_id == int(current.id),
            (DiscoveryFeedback.kind == "dismissed")
            | DiscoveryFeedback.until.is_(None)
            | (DiscoveryFeedback.until > now),
        )
        .order_by(DiscoveryFeedback.created_at.desc(), DiscoveryFeedback.id.desc())
    ).all()
    return FeedbackOut(
        items=[
            FeedbackItemOut(
                artist_key=row.artist_key,
                name=row.name,
                kind=cast(Literal["dismissed", "snoozed"], row.kind),
                until=_iso(row.until),
            )
            for row in rows
        ]
    )


@router.delete(
    "/api/discover/feedback/{artist_key}",
    status_code=204,
    response_class=Response,
    dependencies=[Depends(verify_mutation)],
)
def delete_feedback(
    artist_key: str,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> Response:
    now = utcnow()
    row = db.scalar(
        select(DiscoveryFeedback).where(
            DiscoveryFeedback.user_id == int(current.id),
            DiscoveryFeedback.artist_key == artist_key,
            (DiscoveryFeedback.kind == "dismissed")
            | DiscoveryFeedback.until.is_(None)
            | (DiscoveryFeedback.until > now),
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="That artist isn't hidden")
    actions.undo_feedback(db, current, artist_key)
    db.flush()
    return Response(status_code=204)


def _prefs_out(db: Session, user: User) -> DiscoveryPrefsOut:
    row = db.get(DiscoveryPrefs, int(user.id))
    auto_add = bool(row.auto_add) if row is not None else False
    min_score = int(row.min_score) if row is not None else DEFAULT_MIN_SCORE
    weekly_cap = int(row.weekly_cap) if row is not None else DEFAULT_WEEKLY_CAP
    cutoff = utcnow() - timedelta(days=AUTO_ADD_WINDOW_DAYS)
    count_raw = db.scalar(
        select(func.count(DiscoveryAutoAdd.id)).where(
            DiscoveryAutoAdd.user_id == int(user.id),
            DiscoveryAutoAdd.created_at >= cutoff,
        )
    )
    return DiscoveryPrefsOut(
        auto_add=auto_add,
        min_score=min_score,
        weekly_cap=weekly_cap,
        needs_approval=bool(user.needs_approval),
        auto_adds_this_week=int(count_raw or 0),
    )


def _patch_prefs(
    db: Session, user: User, payload: DiscoveryPrefsPatchIn
) -> DiscoveryPrefsOut:
    fields = payload.model_fields_set
    row = db.get(DiscoveryPrefs, int(user.id))
    if row is None and fields:
        row = DiscoveryPrefs(
            user_id=int(user.id),
            auto_add=False,
            min_score=DEFAULT_MIN_SCORE,
            weekly_cap=DEFAULT_WEEKLY_CAP,
        )
        db.add(row)
    if row is not None:
        if "auto_add" in fields and payload.auto_add is not None:
            row.auto_add = payload.auto_add
        if "min_score" in fields and payload.min_score is not None:
            row.min_score = payload.min_score
        if "weekly_cap" in fields and payload.weekly_cap is not None:
            row.weekly_cap = payload.weekly_cap
        db.flush()
    return _prefs_out(db, user)


@router.get("/api/me/discovery-prefs", response_model=DiscoveryPrefsOut)
def get_my_discovery_prefs(
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> DiscoveryPrefsOut:
    return _prefs_out(db, current)


@router.patch(
    "/api/me/discovery-prefs",
    response_model=DiscoveryPrefsOut,
    dependencies=[Depends(verify_mutation)],
)
def patch_my_discovery_prefs(
    payload: DiscoveryPrefsPatchIn,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> DiscoveryPrefsOut:
    return _patch_prefs(db, current, payload)


@router.get(
    "/api/admin/users/{user_id}/discovery-prefs",
    response_model=DiscoveryPrefsOut,
)
def get_member_discovery_prefs(
    user_id: int,
    db: Session = Depends(access.database),
    _admin: User = Depends(access.admin),
) -> DiscoveryPrefsOut:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return _prefs_out(db, user)


@router.patch(
    "/api/admin/users/{user_id}/discovery-prefs",
    response_model=DiscoveryPrefsOut,
    dependencies=[Depends(verify_mutation)],
)
def patch_member_discovery_prefs(
    user_id: int,
    payload: DiscoveryPrefsPatchIn,
    db: Session = Depends(access.database),
    _admin: User = Depends(access.admin),
) -> DiscoveryPrefsOut:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return _patch_prefs(db, user, payload)
