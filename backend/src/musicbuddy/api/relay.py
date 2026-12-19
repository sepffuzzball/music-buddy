"""Relay links and OAuth-style callbacks for Last.fm and ListenBrainz (INT-18)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from musicbuddy.api import access
from musicbuddy.api.auth import resolve_session, verify_mutation
from musicbuddy.api.schemas import OkOut
from musicbuddy.core.config import Settings
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import encrypt_secret, generate_token, hash_token, utcnow
from musicbuddy.db.models import User
from musicbuddy.db.music import Link
from musicbuddy.providers import lastfm as lastfm_provider
from musicbuddy.providers import listenbrainz as listenbrainz_provider
from musicbuddy.providers.lastfm import LastfmError, build_auth_url
from musicbuddy.providers.listenbrainz import ListenBrainzProviderError

router = APIRouter()

LASTFM_LINK_KEY = "relay:lastfm:{user_id}"
LISTENBRAINZ_LINK_KEY = "relay:listenbrainz:{user_id}"
LASTFM_STATE_KEY = "lastfm_state:{state_hash}"
LASTFM_STATE_TTL_SECONDS = 10 * 60
LASTFM_ERROR_REDIRECT = "/settings?relay_error=lastfm"


class LastfmRelayOut(BaseModel):
    configured: bool
    linked: bool
    username: str | None


class ListenBrainzRelayOut(BaseModel):
    linked: bool
    username: str | None


class RelayStatusOut(BaseModel):
    lastfm: LastfmRelayOut
    listenbrainz: ListenBrainzRelayOut


class LastfmConnectOut(BaseModel):
    url: str


class ListenBrainzLinkIn(BaseModel):
    token: str


class ListenBrainzLinkOut(BaseModel):
    linked: bool
    username: str | None


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _lastfm_configured(settings: Settings) -> bool:
    return bool(settings.lastfm_api_key and settings.lastfm_api_secret)


@contextmanager
def _http_client(request: Request, attribute: str) -> Iterator[httpx.Client]:
    injected = getattr(request.app.state, attribute, None)
    if injected is not None:
        yield injected
    else:
        with httpx.Client(timeout=15.0) as client:
            yield client


def lastfm_provider_for(
    settings: Settings, db: Session, client: httpx.Client
) -> Any:
    return lastfm_provider.provider_for(settings, db, client=client)


def listenbrainz_provider_for(
    settings: Settings, db: Session, client: httpx.Client
) -> Any:
    return listenbrainz_provider.relay_provider_for(settings, db, client=client)


def _paused_http(exc: ProviderBlocked, detail: str) -> HTTPException:
    seconds = max(0, int((exc.until - utcnow()).total_seconds()))
    return HTTPException(
        status_code=503,
        detail=detail,
        headers={"Retry-After": str(seconds)},
    )


def _username(row: Link | None) -> str | None:
    if row is None:
        return None
    extra = row.extra if isinstance(row.extra, dict) else {}
    value = extra.get("username")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _save_link(
    db: Session,
    settings: Settings,
    *,
    key: str,
    user_id: int,
    secret_value: str,
    username: str,
) -> Link:
    try:
        secret = encrypt_secret(secret_value, settings.app_key)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail="Unable to store relay link") from exc
    extra = {"username": username}
    row = db.scalar(select(Link).where(Link.key == key))
    if row is None:
        row = Link(key=key, user_id=user_id, secret=secret, extra=extra)
        db.add(row)
    else:
        row.user_id = user_id
        row.secret = secret
        row.extra = extra
    db.flush()
    return row


@router.get("/api/relay", response_model=RelayStatusOut)
def get_relay_status(
    request: Request,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> RelayStatusOut:
    settings = _settings(request)
    lastfm_row = db.scalar(
        select(Link).where(
            Link.key == LASTFM_LINK_KEY.format(user_id=current.id)
        )
    )
    listenbrainz_row = db.scalar(
        select(Link).where(
            Link.key == LISTENBRAINZ_LINK_KEY.format(user_id=current.id)
        )
    )
    return RelayStatusOut(
        lastfm=LastfmRelayOut(
            configured=_lastfm_configured(settings),
            linked=lastfm_row is not None,
            username=_username(lastfm_row),
        ),
        listenbrainz=ListenBrainzRelayOut(
            linked=listenbrainz_row is not None,
            username=_username(listenbrainz_row),
        ),
    )


def _lastfm_error_redirect() -> RedirectResponse:
    return RedirectResponse(url=LASTFM_ERROR_REDIRECT, status_code=302)


def _parse_expiry(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _delete_expired_lastfm_states(db: Session, now: datetime) -> None:
    rows = db.scalars(
        select(Link).where(Link.key.like("lastfm_state:%"))
    ).all()
    expired_ids: list[int] = []
    for row in rows:
        extra = row.extra if isinstance(row.extra, dict) else {}
        expires_at = _parse_expiry(extra.get("expires_at"))
        if expires_at is None or expires_at <= now:
            expired_ids.append(row.id)
    if expired_ids:
        db.execute(delete(Link).where(Link.id.in_(expired_ids)))


@router.post(
    "/api/relay/lastfm/connect",
    response_model=LastfmConnectOut,
    dependencies=[Depends(verify_mutation)],
)
def connect_lastfm(
    request: Request,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> LastfmConnectOut:
    settings = _settings(request)
    if not _lastfm_configured(settings):
        raise HTTPException(
            status_code=409, detail="Last.fm isn't configured on this server"
        )
    _, session_row = resolve_session(request, db)
    if session_row is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    now = utcnow()
    _delete_expired_lastfm_states(db, now)
    state = generate_token(24)
    state_hash = hash_token(state)
    expires_at = now + timedelta(seconds=LASTFM_STATE_TTL_SECONDS)
    db.add(
        Link(
            key=LASTFM_STATE_KEY.format(state_hash=state_hash),
            user_id=current.id,
            secret=state_hash,
            extra={
                "session_id": session_row.id,
                "expires_at": expires_at.isoformat(),
            },
        )
    )
    db.flush()
    callback = (
        f"{settings.public_base_url}/auth/lastfm/callback"
        f"?state={quote(state, safe='')}"
    )
    url = build_auth_url(settings.lastfm_api_key, callback)
    return LastfmConnectOut(url=url)


@router.get("/auth/lastfm/callback")
def lastfm_callback(
    request: Request,
    token: str | None = None,
    state: str | None = None,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> RedirectResponse:
    settings = _settings(request)
    if not _lastfm_configured(settings):
        raise HTTPException(status_code=400, detail="Last.fm isn't configured")
    if state is None or not state.strip():
        return _lastfm_error_redirect()
    state_hash = hash_token(state.strip())
    _, session_row = resolve_session(request, db)
    session_id = session_row.id if session_row is not None else None
    deleted = db.execute(
        delete(Link)
        .where(Link.key == LASTFM_STATE_KEY.format(state_hash=state_hash))
        .returning(Link.user_id, Link.extra)
    ).first()
    if deleted is None:
        return _lastfm_error_redirect()
    state_user_id, extra_raw = deleted
    extra = extra_raw if isinstance(extra_raw, dict) else {}
    raw_session_id = extra.get("session_id")
    state_session_id: int | None = None
    if isinstance(raw_session_id, int) and not isinstance(raw_session_id, bool):
        state_session_id = raw_session_id
    elif isinstance(raw_session_id, str):
        try:
            state_session_id = int(raw_session_id)
        except ValueError:
            state_session_id = None
    expires_at = _parse_expiry(extra.get("expires_at"))
    state_valid = (
        state_user_id == current.id
        and state_session_id is not None
        and session_id is not None
        and state_session_id == int(session_id)
        and expires_at is not None
        and expires_at > utcnow()
    )
    db.commit()
    if not state_valid:
        return _lastfm_error_redirect()
    if token is None or not token.strip():
        return _lastfm_error_redirect()
    try:
        with _http_client(request, "lastfm_http_client") as client:
            provider = lastfm_provider_for(settings, db, client)
            session_key, username = provider.get_session(token)
    except ProviderBlocked as exc:
        raise _paused_http(exc, "Last.fm is unavailable") from exc
    except LastfmError as exc:
        raise HTTPException(
            status_code=502, detail="Last.fm login could not be completed"
        ) from exc
    _save_link(
        db,
        settings,
        key=LASTFM_LINK_KEY.format(user_id=current.id),
        user_id=current.id,
        secret_value=session_key,
        username=username,
    )
    return RedirectResponse(url="/settings", status_code=302)


@router.post(
    "/api/relay/listenbrainz",
    response_model=ListenBrainzLinkOut,
    dependencies=[Depends(verify_mutation)],
)
def link_listenbrainz(
    request: Request,
    payload: ListenBrainzLinkIn,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> ListenBrainzLinkOut:
    settings = _settings(request)
    token = payload.token.strip()
    if not token:
        raise HTTPException(
            status_code=400, detail="ListenBrainz didn't accept that token"
        )
    try:
        with _http_client(request, "listenbrainz_http_client") as client:
            provider = listenbrainz_provider_for(settings, db, client)
            username = provider.validate_token(token)
    except ProviderBlocked as exc:
        raise _paused_http(exc, "ListenBrainz is unavailable") from exc
    except ListenBrainzProviderError as exc:
        raise HTTPException(
            status_code=502, detail="ListenBrainz is unavailable"
        ) from exc
    if not username:
        raise HTTPException(
            status_code=400, detail="ListenBrainz didn't accept that token"
        )
    _save_link(
        db,
        settings,
        key=LISTENBRAINZ_LINK_KEY.format(user_id=current.id),
        user_id=current.id,
        secret_value=token,
        username=username,
    )
    return ListenBrainzLinkOut(linked=True, username=username)


@router.delete(
    "/api/relay/{target}",
    response_model=OkOut,
    dependencies=[Depends(verify_mutation)],
)
def unlink_relay(
    target: Literal["lastfm", "listenbrainz"],
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> OkOut:
    key = (
        LASTFM_LINK_KEY.format(user_id=current.id)
        if target == "lastfm"
        else LISTENBRAINZ_LINK_KEY.format(user_id=current.id)
    )
    row = db.scalar(select(Link).where(Link.key == key))
    if row is not None:
        db.delete(row)
        db.flush()
    return OkOut(ok=True)


__all__ = ["router"]
