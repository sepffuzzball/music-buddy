"""TIDAL links, OAuth PKCE callbacks and catalog API routes."""

from __future__ import annotations

import hmac
import math
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from musicbuddy.api import access
from musicbuddy.api.auth import SESSION_COOKIE, verify_mutation
from musicbuddy.api.schemas import OkOut
from musicbuddy.core.config import Settings
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import generate_token, hash_token, utcnow
from musicbuddy.db.models import User
from musicbuddy.db.music import Link
from musicbuddy.providers import tidal as tidal_provider
from musicbuddy.providers.tidal import (
    DOWNLOAD_LINK_KEY,
    TidalNotLinkedError,
    TidalProviderError,
    decode_tokens,
    encode_tokens,
    expiry_is_expired,
    pending_link_key,
    personal_link_key,
    validate_tidal_redirect,
)

router = APIRouter()

PENDING_TTL_SECONDS = 10 * 60
LINK_KIND_PERSONAL = "personal"
LINK_KIND_DOWNLOAD = "download"
WEB_SOURCE_MAX_WAIT_SECONDS = 5.0


class TidalStatusOut(BaseModel):
    personal: bool
    download: bool
    configured: bool


class TidalConnectIn(BaseModel):
    kind: Literal["personal", "download"]


class TidalUrlOut(BaseModel):
    url: str


class TidalCompleteIn(BaseModel):
    redirect: str = Field(min_length=1, max_length=4096)


class CatalogArtistOut(BaseModel):
    id: str
    name: str


class CatalogAlbumOut(BaseModel):
    id: str
    title: str
    artist: str
    artist_id: str
    cover: str | None
    date: str | None
    kind: str


class CatalogOut(BaseModel):
    artists: list[CatalogArtistOut]
    albums: list[CatalogAlbumOut]


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _configured(settings: Settings) -> bool:
    return bool(settings.tidal_client_id and settings.tidal_client_secret)


def source_for(
    db: Session,
    settings: Settings,
    max_wait: float | None = None,
) -> Any:
    return tidal_provider.source_for(db, settings, max_wait=max_wait)


def begin_download_pkce(session_factory: Any = None) -> dict[str, str]:
    return tidal_provider.begin_download_pkce(session_factory)


def complete_download_pkce(**kwargs: Any) -> dict[str, Any]:
    return tidal_provider.complete_download_pkce(**kwargs)


def exchange_personal_code(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return tidal_provider.exchange_personal_code(*args, **kwargs)


def refresh_personal_tokens(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return tidal_provider.refresh_personal_tokens(*args, **kwargs)


@contextmanager
def _http_client(request: Request) -> Iterator[httpx.Client]:
    injected = getattr(request.app.state, "tidal_http_client", None)
    if injected is not None:
        yield injected
    else:
        with httpx.Client(timeout=15.0) as client:
            yield client


def _session_hash(request: Request) -> str:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return hash_token(token)


def _pending_expires_at() -> str:
    return (utcnow() + timedelta(seconds=PENDING_TTL_SECONDS)).isoformat()


def _pending_expired(extra: Mapping[str, Any]) -> bool:
    raw = extra.get("expires_at")
    if not raw:
        return True
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed <= utcnow()


def _save_link(
    db: Session,
    settings: Settings,
    *,
    key: str,
    user_id: int,
    tokens: Mapping[str, Any],
    kind: str,
) -> Link:
    secret = encode_tokens(tokens, settings)
    extra = {"kind": kind, "expires_at": tokens.get("expiry_time")}
    row = db.scalar(select(Link).where(Link.key == key))
    if row is None:
        row = Link(key=key, user_id=user_id, secret=secret, extra=extra)
        db.add(row)
    else:
        row.user_id = user_id
        row.secret = secret
        row.extra = extra
        db.add(row)
    db.commit()
    return row


def _store_pending(
    db: Session,
    settings: Settings,
    *,
    kind: str,
    user: User,
    session_hash: str,
    secret_payload: Mapping[str, Any],
    state_hash: str | None,
) -> None:
    key = pending_link_key(kind, user.id, session_hash)
    secret = encode_tokens(secret_payload, settings)
    extra: dict[str, Any] = {
        "kind": kind,
        "user_id": user.id,
        "session_hash": session_hash,
        "expires_at": _pending_expires_at(),
    }
    if state_hash is not None:
        extra["state_hash"] = state_hash
    row = db.scalar(select(Link).where(Link.key == key))
    if row is None:
        row = Link(key=key, user_id=user.id, secret=secret, extra=extra)
        db.add(row)
    else:
        row.user_id = user.id
        row.secret = secret
        row.extra = extra
        db.add(row)
    db.commit()


def _take_pending(
    db: Session,
    settings: Settings,
    *,
    kind: str,
    user: User,
    session_hash: str,
    expected_state_hash: str | None = None,
) -> dict[str, Any]:
    key = pending_link_key(kind, user.id, session_hash)
    row = db.scalar(select(Link).where(Link.key == key).with_for_update())
    if row is None or row.user_id != user.id:
        raise HTTPException(status_code=400, detail="No pending TIDAL login")
    extra: Mapping[str, Any] = row.extra if isinstance(row.extra, dict) else {}
    if extra.get("kind") != kind or _pending_expired(extra):
        db.delete(row)
        db.commit()
        raise HTTPException(status_code=400, detail="TIDAL login has expired")
    if expected_state_hash is not None:
        stored = str(extra.get("state_hash") or "")
        if not stored or not hmac.compare_digest(stored, expected_state_hash):
            raise HTTPException(status_code=400, detail="Invalid TIDAL login state")
    secret = row.secret
    db.delete(row)
    db.commit()
    try:
        return decode_tokens(secret, settings)
    except TidalProviderError as exc:
        raise HTTPException(status_code=400, detail="Invalid TIDAL login state") from exc


def _refresh_personal_if_needed(
    request: Request,
    db: Session,
    settings: Settings,
    link: Link,
) -> None:
    if not settings.tidal_client_id:
        return
    try:
        tokens = decode_tokens(link.secret, settings)
    except TidalProviderError:
        return
    if not expiry_is_expired(tokens.get("expiry_time")):
        return
    if not tokens.get("refresh_token"):
        return
    try:
        with _http_client(request) as client:
            updated = refresh_personal_tokens(settings, tokens, client=client)
    except TidalProviderError:
        return
    link.secret = encode_tokens(updated, settings)
    extra = dict(link.extra) if isinstance(link.extra, dict) else {}
    extra["expires_at"] = updated.get("expiry_time")
    link.extra = extra
    db.add(link)
    db.commit()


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


def _source_provider(
    request: Request,
    db: Session,
    settings: Settings,
    *,
    max_wait: float | None = None,
) -> Any:
    override = getattr(request.app.state, "tidal_source_factory", None)
    if override is None:
        override = getattr(request.app.state, "tidal_source_provider", None)
    if override is not None:
        if callable(override):
            try:
                return override(db, settings)
            except ProviderBlocked as exc:
                raise _paused_http(exc) from exc
        return override
    try:
        return source_for(db, settings, max_wait=max_wait)
    except TidalNotLinkedError as exc:
        raise HTTPException(
            status_code=400, detail="TIDAL download account is not linked"
        ) from exc
    except ProviderBlocked as exc:
        raise _paused_http(exc) from exc
    except TidalProviderError as exc:
        raise HTTPException(status_code=502, detail="TIDAL is unavailable") from exc


def _provider_operation(operation: Any) -> Any:
    try:
        return operation()
    except ProviderBlocked as exc:
        raise _paused_http(exc) from exc
    except TidalProviderError as exc:
        raise HTTPException(status_code=502, detail="TIDAL is unavailable") from exc


def _clear_artist_tidal_cache(request: Request) -> None:
    from musicbuddy.api.artists import clear_artist_tidal_cache

    clear_artist_tidal_cache(request)


@router.get("/api/tidal", response_model=TidalStatusOut)
def get_tidal_status(
    request: Request,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> TidalStatusOut:
    settings = _settings(request)
    personal = db.scalar(select(Link).where(Link.key == personal_link_key(current.id)))
    if personal is not None:
        _refresh_personal_if_needed(request, db, settings, personal)
        personal = db.scalar(select(Link).where(Link.key == personal_link_key(current.id)))
    download = db.scalar(select(Link.id).where(Link.key == DOWNLOAD_LINK_KEY))
    return TidalStatusOut(
        personal=personal is not None,
        download=download is not None,
        configured=_configured(settings),
    )


@router.post(
    "/api/tidal/connect",
    response_model=TidalUrlOut,
    dependencies=[Depends(verify_mutation)],
)
def connect_tidal(
    request: Request,
    payload: TidalConnectIn,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> TidalUrlOut:
    settings = _settings(request)
    session_hash = _session_hash(request)
    if payload.kind == LINK_KIND_DOWNLOAD:
        if current.role != "admin":
            raise HTTPException(status_code=403, detail="Admin required")
        factory = getattr(request.app.state, "tidal_session_factory", None)
        try:
            login = begin_download_pkce(factory)
        except TidalProviderError as exc:
            raise HTTPException(status_code=502, detail="Unable to start TIDAL login") from exc
        url = str(login.get("url") or "")
        if not url:
            raise HTTPException(status_code=502, detail="Unable to start TIDAL login")
        _store_pending(
            db,
            settings,
            kind=LINK_KIND_DOWNLOAD,
            user=current,
            session_hash=session_hash,
            secret_payload={
                "code_verifier": str(login.get("code_verifier") or ""),
                "client_unique_key": str(login.get("client_unique_key") or ""),
                "redirect_uri": str(login.get("redirect_uri") or ""),
            },
            state_hash=None,
        )
        return TidalUrlOut(url=url)
    if not _configured(settings):
        raise HTTPException(status_code=400, detail="TIDAL is not configured")
    state = generate_token(24)
    verifier, challenge = tidal_provider.oauth_pkce_pair()
    url = tidal_provider.build_personal_auth_url(
        settings, state=state, code_challenge=challenge
    )
    _store_pending(
        db,
        settings,
        kind=LINK_KIND_PERSONAL,
        user=current,
        session_hash=session_hash,
        secret_payload={
            "code_verifier": verifier,
            "redirect_uri": f"{settings.public_base_url}/auth/tidal/callback",
        },
        state_hash=hash_token(state),
    )
    return TidalUrlOut(url=url)


@router.post(
    "/api/tidal/complete",
    response_model=OkOut,
    dependencies=[Depends(verify_mutation)],
)
def complete_tidal_download(
    request: Request,
    payload: TidalCompleteIn,
    db: Session = Depends(access.database),
    current: User = Depends(access.admin),
) -> OkOut:
    settings = _settings(request)
    session_hash = _session_hash(request)
    try:
        validate_tidal_redirect(payload.redirect)
    except TidalProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    pending = _take_pending(
        db,
        settings,
        kind=LINK_KIND_DOWNLOAD,
        user=current,
        session_hash=session_hash,
    )
    verifier = str(pending.get("code_verifier") or "")
    unique_key = str(pending.get("client_unique_key") or "")
    redirect_uri = str(pending.get("redirect_uri") or "")
    if not verifier:
        raise HTTPException(status_code=400, detail="Invalid TIDAL login state")
    factory = getattr(request.app.state, "tidal_session_factory", None)
    try:
        tokens = complete_download_pkce(
            code_verifier=verifier,
            client_unique_key=unique_key,
            redirect_uri=redirect_uri,
            redirect=payload.redirect,
            session_factory=factory,
        )
    except TidalProviderError as exc:
        raise HTTPException(
            status_code=502, detail="TIDAL login could not be completed"
        ) from exc
    if not tokens.get("access_token"):
        raise HTTPException(status_code=502, detail="TIDAL login could not be completed")
    _save_link(
        db,
        settings,
        key=DOWNLOAD_LINK_KEY,
        user_id=current.id,
        tokens=tokens,
        kind=LINK_KIND_DOWNLOAD,
    )
    _clear_artist_tidal_cache(request)
    return OkOut(ok=True)


@router.get("/auth/tidal/callback")
def tidal_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> RedirectResponse:
    settings = _settings(request)
    if not code or not state:
        raise HTTPException(status_code=400, detail="Invalid TIDAL login state")
    if not _configured(settings):
        raise HTTPException(status_code=400, detail="TIDAL is not configured")
    session_hash = _session_hash(request)
    pending = _take_pending(
        db,
        settings,
        kind=LINK_KIND_PERSONAL,
        user=current,
        session_hash=session_hash,
        expected_state_hash=hash_token(state),
    )
    verifier = str(pending.get("code_verifier") or "")
    if not verifier:
        raise HTTPException(status_code=400, detail="Invalid TIDAL login state")
    try:
        with _http_client(request) as client:
            tokens = exchange_personal_code(
                settings, code=code, code_verifier=verifier, client=client
            )
    except TidalProviderError as exc:
        raise HTTPException(status_code=502, detail="TIDAL login could not be completed") from exc
    _save_link(
        db,
        settings,
        key=personal_link_key(current.id),
        user_id=current.id,
        tokens=tokens,
        kind=LINK_KIND_PERSONAL,
    )
    return RedirectResponse(url="/settings", status_code=302)


@router.delete(
    "/api/tidal/{kind}",
    response_model=OkOut,
    dependencies=[Depends(verify_mutation)],
)
def delete_tidal_link(
    kind: Literal["personal", "download"],
    request: Request,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> OkOut:
    if kind == LINK_KIND_DOWNLOAD:
        if current.role != "admin":
            raise HTTPException(status_code=403, detail="Admin required")
        key = DOWNLOAD_LINK_KEY
    else:
        key = personal_link_key(current.id)
    row = db.scalar(select(Link).where(Link.key == key))
    if row is not None:
        db.delete(row)
        db.commit()
    if kind == LINK_KIND_DOWNLOAD:
        _clear_artist_tidal_cache(request)
    return OkOut(ok=True)


@router.get("/api/catalog", response_model=CatalogOut)
def catalog_search(
    request: Request,
    q: str = "",
    db: Session = Depends(access.database),
    _current: User = Depends(access.user),
) -> CatalogOut:
    if not q.strip():
        return CatalogOut(artists=[], albums=[])
    settings = _settings(request)
    provider = _source_provider(
        request, db, settings, max_wait=WEB_SOURCE_MAX_WAIT_SECONDS
    )
    db.close()
    data = _provider_operation(lambda: provider.search(q))
    if not isinstance(data, Mapping):
        raise HTTPException(status_code=502, detail="TIDAL is unavailable")
    artists_raw = data.get("artists") or []
    albums_raw = data.get("albums") or []
    return CatalogOut(
        artists=[CatalogArtistOut.model_validate(item) for item in artists_raw],
        albums=[CatalogAlbumOut.model_validate(item) for item in albums_raw],
    )


@router.get("/api/catalog/artists/{artist_id}/albums", response_model=list[CatalogAlbumOut])
def catalog_artist_albums(
    artist_id: str,
    request: Request,
    db: Session = Depends(access.database),
    _current: User = Depends(access.user),
) -> list[CatalogAlbumOut]:
    settings = _settings(request)
    provider = _source_provider(
        request, db, settings, max_wait=WEB_SOURCE_MAX_WAIT_SECONDS
    )
    db.close()
    rows = _provider_operation(lambda: provider.discography(artist_id))
    if not isinstance(rows, list):
        raise HTTPException(status_code=502, detail="TIDAL is unavailable")
    return [CatalogAlbumOut.model_validate(item) for item in rows]
