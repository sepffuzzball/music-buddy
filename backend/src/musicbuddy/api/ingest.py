"""Webhook and listen-ingest API routes (INT-06, INT-07, INT-11, INT-12, SEC-03)."""

from __future__ import annotations

import email.policy
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.parser import BytesParser
from typing import Any

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from musicbuddy.api import access
from musicbuddy.api.auth import (
    acquire_rate_limit_lock,
    enforce_rate_limit,
    verify_mutation,
)
from musicbuddy.core.security import generate_token, hash_token, utcnow
from musicbuddy.db.listening import NowPlaying
from musicbuddy.db.models import User
from musicbuddy.db.music import Link, Notification
from musicbuddy.listening.playback import PLEX_EVENTS, PlexEvent, handle_plex_event
from musicbuddy.listening.record import ListenInput, record_listen
from musicbuddy.listening.rules import normalize_text

router = APIRouter()

PLEX_WEBHOOK_LINK_KEY = "plex_webhook"
PLEX_WEBHOOK_BODY_LIMIT = 1024 * 1024
PLEX_WEBHOOK_RATE_LIMIT = 600
PLEX_WEBHOOK_RATE_WINDOW_SECONDS = 300

LB_LISTEN_BYTES_LIMIT = 10240
LB_LISTEN_COUNT_LIMIT = 1000
LB_BODY_BYTES_LIMIT = 10_240_000
LB_NOW_PLAYING_SOURCE = "listenbrainz"
LB_AUTH_FAIL_RATE_LIMIT = 20
LB_AUTH_FAIL_WINDOW_SECONDS = 300
LB_SUBMIT_RATE_LIMIT = 300
LB_VALIDATE_RATE_LIMIT = 60
LB_TOKEN_RATE_WINDOW_SECONDS = 300


class _InvalidLbToken(Exception):
    """Signals that a submit-listens request carried an unknown token."""


def _session_factory(request: Request) -> Any:
    factory = request.app.state.session_factory
    if factory is None:
        raise RuntimeError("Database is not configured")
    return factory


def _require_database(request: Request) -> None:
    settings = request.app.state.settings
    if settings.demo_mode:
        raise HTTPException(
            status_code=409, detail="Database is not available in demo mode"
        )
    if request.app.state.session_factory is None:
        raise HTTPException(status_code=503, detail="Database is not configured")

ACCOUNT_ZERO_WARNING_DAYS = 7


class _BodyTooLarge(Exception):
    pass


class ListenTokenExistsOut(BaseModel):
    exists: bool
    submit_url: str


class ListenTokenOut(BaseModel):
    token: str
    submit_url: str


class PlexWebhookOut(BaseModel):
    exists: bool
    account_zero_warning: bool


class PlexWebhookUrlOut(BaseModel):
    url: str


@dataclass
class _LbListen:
    listened_at: datetime | None
    listened_at_epoch: str | None
    artist_name: str
    track_name: str
    release_name: str | None
    duration_ms: int | None
    played_ms: int | None
    recording_mbid: str | None
    release_mbid: str | None
    artist_mbids: list[str]
    isrc: str | None
    tracknumber: Any
    client: str
    submission_client: str | None


async def _read_body(request: Request, limit: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared = int(content_length)
        except ValueError:
            declared = None
        if declared is not None and declared > limit:
            raise _BodyTooLarge
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise _BodyTooLarge
        chunks.append(chunk)
    return b"".join(chunks)


def _extract_payload_field(content_type: str, body: bytes) -> bytes | None:
    if not content_type.casefold().startswith("multipart/form-data"):
        return None
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
    parsed = BytesParser(policy=email.policy.default).parsebytes(header + body)
    for part in parsed.walk():
        if part.is_multipart():
            continue
        name = part.get_param("name", header="content-disposition")
        if name != "payload":
            continue
        data = part.get_payload(decode=True)
        if isinstance(data, bytes):
            return data
        if isinstance(data, str):
            return data.encode("utf-8")
    return None


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
            return int(text)
    return None


def _plex_event(event_name: str, payload: dict[str, Any]) -> PlexEvent:
    account = payload.get("Account")
    if not isinstance(account, dict):
        raise HTTPException(status_code=400, detail="Invalid Account")
    server_account_id = _to_int(account.get("id"))
    if server_account_id is None:
        raise HTTPException(status_code=400, detail="Invalid Account.id")
    account_title_raw = account.get("title")
    account_title = account_title_raw if isinstance(account_title_raw, str) else ""

    player_raw = payload.get("Player")
    player = player_raw if isinstance(player_raw, dict) else {}
    uuid_raw = player.get("uuid")
    player_uuid = uuid_raw if isinstance(uuid_raw, str) else ""
    title_raw = player.get("title")
    player_title = title_raw if isinstance(title_raw, str) else ""
    player_local = bool(player.get("local"))

    metadata_raw = payload.get("Metadata")
    metadata = metadata_raw if isinstance(metadata_raw, dict) else {}

    return PlexEvent(
        event=event_name,
        server_account_id=server_account_id,
        account_title=account_title,
        player_uuid=player_uuid,
        player_title=player_title,
        player_local=player_local,
        metadata=metadata,
        received_at=utcnow(),
    )


@router.post("/hooks/plex/{secret}", dependencies=[Depends(_require_database)])
async def plex_webhook(
    secret: str,
    request: Request,
) -> dict[str, Any]:
    session_factory = _session_factory(request)

    def check_link() -> None:
        with session_factory() as session:
            enforce_rate_limit(
                request,
                "plex_webhook",
                max_attempts=PLEX_WEBHOOK_RATE_LIMIT,
                window_seconds=PLEX_WEBHOOK_RATE_WINDOW_SECONDS,
                db=session,
            )
            link = session.scalar(
                select(Link).where(Link.key == PLEX_WEBHOOK_LINK_KEY)
            )
            if link is None or not hmac.compare_digest(
                link.secret, hash_token(secret)
            ):
                raise HTTPException(status_code=404, detail="Not found")

    await anyio.to_thread.run_sync(check_link)

    try:
        body = await _read_body(request, PLEX_WEBHOOK_BODY_LIMIT)
    except _BodyTooLarge as exc:
        raise HTTPException(status_code=413, detail="Payload too large") from exc

    content_type = request.headers.get("content-type", "")
    payload_raw = _extract_payload_field(content_type, body)
    if payload_raw is None:
        raise HTTPException(status_code=400, detail="Missing payload")
    try:
        payload = json.loads(payload_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid payload") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid payload")

    event_name = payload.get("event")
    if not isinstance(event_name, str) or event_name not in PLEX_EVENTS:
        return {}

    event = _plex_event(event_name, payload)

    def store_event() -> None:
        with session_factory() as session:
            handle_plex_event(session, event)
            session.commit()

    await anyio.to_thread.run_sync(store_event)
    return {}


def _lb_token(request: Request, *, allow_query: bool) -> str | None:
    header = request.headers.get("authorization")
    if header:
        parts = header.split(None, 1)
        if len(parts) == 2 and parts[0].casefold() == "token":
            value = parts[1].strip()
            if value:
                return value
    if allow_query:
        query = request.query_params.get("token")
        if query:
            stripped = query.strip()
            if stripped:
                return stripped
    return None


def _lb_user(db: Session, token: str | None) -> User | None:
    if not token:
        return None
    digest = hash_token(token)
    rows = db.scalars(select(Link).where(Link.key.like("lb_ingest:%"))).all()
    matched: Link | None = None
    for row in rows:
        if hmac.compare_digest(row.secret, digest):
            matched = row
            break
    if matched is None or matched.user_id is None:
        return None
    user = db.get(User, matched.user_id)
    if user is None or user.disabled:
        return None
    return user


def _lb_error(
    status: int, message: str, *, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"code": status, "error": message},
        headers=headers,
    )


def _enforce_lb_rate_limit(
    request: Request,
    action: str,
    *,
    max_attempts: int,
    window_seconds: int,
    client_scoped: bool,
    increment: bool = True,
    db: Session | None = None,
) -> JSONResponse | None:
    try:
        enforce_rate_limit(
            request,
            action,
            max_attempts=max_attempts,
            window_seconds=window_seconds,
            client_scoped=client_scoped,
            increment=increment,
            db=db,
            commit=db is None,
        )
    except HTTPException as exc:
        if exc.status_code == 429:
            headers = dict(exc.headers) if exc.headers else None
            return _lb_error(429, "Rate limit exceeded", headers=headers)
        raise
    return None


def _client_host(request: Request) -> str:
    return request.client.host if request.client is not None else "unknown"


def _lock_lb_failed_auth(request: Request, db: Session) -> None:
    acquire_rate_limit_lock(
        db, "lb_failed_auth", _client_host(request)
    )


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _first_str(sources: list[dict[str, Any]], key: str) -> str | None:
    for source in sources:
        value = source.get(key)
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                return stripped
    return None


def _artist_mbids(sources: list[dict[str, Any]]) -> list[str]:
    for source in sources:
        value = source.get("artist_mbids")
        if isinstance(value, list):
            values = [
                item.strip()
                for item in value
                if isinstance(item, str) and item.strip()
            ]
            if values:
                return values
        elif isinstance(value, str) and value.strip():
            return [value.strip()]
    return []


def _mentions_music_assistant(sources: list[dict[str, Any]]) -> bool:
    for source in sources:
        for key in ("media_player", "submission_client", "listening_from"):
            value = source.get(key)
            candidates: list[str] = []
            if isinstance(value, str):
                candidates = [value]
            elif isinstance(value, list):
                candidates = [item for item in value if isinstance(item, str)]
            for candidate in candidates:
                folded = candidate.casefold()
                if "music assistant" in folded or "music-assistant" in folded:
                    return True
    return False


def _duration_ms(additional: dict[str, Any]) -> int | None:
    if additional.get("duration_ms") is not None:
        number = _as_number(additional.get("duration_ms"))
        if number is None:
            raise ValueError("invalid duration_ms")
        return int(round(number))
    if additional.get("duration") is not None:
        number = _as_number(additional.get("duration"))
        if number is None:
            raise ValueError("invalid duration")
        return int(round(number * 1000))
    return None


def _format_epoch(number: float) -> str:
    if number.is_integer():
        return str(int(number))
    return str(number)


def _parse_lb_listen(item: dict[str, Any], listen_type: str) -> _LbListen:
    track_metadata = item.get("track_metadata")
    if not isinstance(track_metadata, dict):
        raise ValueError("track_metadata is required")
    artist_name = track_metadata.get("artist_name")
    if not isinstance(artist_name, str):
        raise ValueError("artist_name is required")
    track_name = track_metadata.get("track_name")
    if not isinstance(track_name, str):
        raise ValueError("track_name is required")
    release_raw = track_metadata.get("release_name")
    release_name = (
        release_raw if isinstance(release_raw, str) and release_raw else None
    )
    additional_raw = track_metadata.get("additional_info")
    additional = additional_raw if isinstance(additional_raw, dict) else {}
    mapping_candidates: list[dict[str, Any]] = []
    for candidate in (
        item.get("mbid_mapping"),
        additional.get("mbid_mapping"),
        track_metadata.get("mbid_mapping"),
    ):
        if isinstance(candidate, dict):
            mapping_candidates.append(candidate)
    sources = [additional, *mapping_candidates]
    detection_sources = [additional, track_metadata, item]

    listened_at: datetime | None
    listened_at_epoch: str | None
    if listen_type == "playing_now":
        if item.get("listened_at") is not None:
            raise ValueError("playing_now must not include listened_at")
        listened_at = None
        listened_at_epoch = None
    else:
        raw_listened_at = item.get("listened_at")
        if raw_listened_at is None:
            raise ValueError("listened_at is required")
        number = _as_number(raw_listened_at)
        if number is None:
            raise ValueError("invalid listened_at")
        try:
            listened_at = datetime.fromtimestamp(number, tz=UTC)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError("invalid listened_at") from exc
        listened_at_epoch = _format_epoch(number)

    duration_ms = _duration_ms(additional)
    played_ms: int | None = None
    if additional.get("duration_played") is not None:
        played_number = _as_number(additional.get("duration_played"))
        if played_number is None:
            raise ValueError("invalid duration_played")
        played_ms = int(round(played_number * 1000))

    tracknumber: Any = None
    for source in sources:
        if source.get("tracknumber") is not None:
            tracknumber = source.get("tracknumber")
            break

    submission_client = _first_str(detection_sources, "submission_client")
    client = (
        "music_assistant"
        if _mentions_music_assistant(detection_sources)
        else "other"
    )

    return _LbListen(
        listened_at=listened_at,
        listened_at_epoch=listened_at_epoch,
        artist_name=artist_name,
        track_name=track_name,
        release_name=release_name,
        duration_ms=duration_ms,
        played_ms=played_ms,
        recording_mbid=_first_str(sources, "recording_mbid"),
        release_mbid=_first_str(sources, "release_mbid"),
        artist_mbids=_artist_mbids(sources),
        isrc=_first_str(sources, "isrc"),
        tracknumber=tracknumber,
        client=client,
        submission_client=submission_client,
    )


def _lb_listen_input(
    user_id: int, listen: _LbListen, *, listen_type: str
) -> ListenInput:
    if listen.listened_at is None or listen.listened_at_epoch is None:
        raise ValueError("listened_at is required")
    is_import = listen_type == "import"
    extra: dict[str, Any] = {}
    if is_import:
        extra["via"] = "api"
    if listen.tracknumber is not None:
        extra["tracknumber"] = listen.tracknumber
    normalized = f"{normalize_text(listen.artist_name)}|{normalize_text(listen.track_name)}"
    normalized_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]
    return ListenInput(
        user_id=user_id,
        server_account_id=None,
        source="import_listenbrainz" if is_import else "listenbrainz",
        client=listen.client,
        listened_at=listen.listened_at,
        artist_name=listen.artist_name,
        track_name=listen.track_name,
        release_name=listen.release_name,
        duration_ms=listen.duration_ms,
        played_ms=listen.played_ms,
        recording_mbid=listen.recording_mbid,
        release_mbid=listen.release_mbid,
        artist_mbids=list(listen.artist_mbids),
        isrc=listen.isrc,
        event_key=(
            f"lb:{user_id}:{listen.listened_at_epoch}:{normalized_hash}"
        ),
        extra=extra,
    )


def _upsert_lb_now_playing(db: Session, user_id: int, listen: _LbListen) -> None:
    client_key = listen.submission_client or "client"
    player_key = f"lb:{user_id}:{client_key}"[:255]
    row = db.scalar(
        select(NowPlaying).where(
            NowPlaying.source == LB_NOW_PLAYING_SOURCE,
            NowPlaying.player_key == player_key,
        )
    )
    now = utcnow()
    if row is None:
        row = NowPlaying(
            user_id=user_id,
            server_account_id=None,
            source=LB_NOW_PLAYING_SOURCE,
            player_key=player_key,
            client=listen.client,
            artist=listen.artist_name,
            track=listen.track_name,
            release=listen.release_name,
            rating_key=None,
            cover=None,
            state="playing",
            position_ms=None,
            duration_ms=listen.duration_ms,
            updated_at=now,
        )
        db.add(row)
    else:
        row.user_id = user_id
        row.server_account_id = None
        row.client = listen.client
        row.artist = listen.artist_name
        row.track = listen.track_name
        row.release = listen.release_name
        row.rating_key = None
        row.cover = None
        row.state = "playing"
        row.position_ms = None
        row.duration_ms = listen.duration_ms
        row.updated_at = now
    db.flush()


@router.get("/1/validate-token")
def validate_token(
    request: Request,
    db: Session = Depends(access.database),
) -> JSONResponse:
    _lock_lb_failed_auth(request, db)
    limited = _enforce_lb_rate_limit(
        request,
        "lb_failed_auth",
        max_attempts=LB_AUTH_FAIL_RATE_LIMIT,
        window_seconds=LB_AUTH_FAIL_WINDOW_SECONDS,
        client_scoped=True,
        increment=False,
        db=db,
    )
    if limited is not None:
        db.commit()
        return limited
    token = _lb_token(request, allow_query=True)
    if token:
        limited = _enforce_lb_rate_limit(
            request,
            f"lb_validate:{hash_token(token)}",
            max_attempts=LB_VALIDATE_RATE_LIMIT,
            window_seconds=LB_TOKEN_RATE_WINDOW_SECONDS,
            client_scoped=False,
            db=db,
        )
        if limited is not None:
            db.commit()
            return limited
    user = _lb_user(db, token)
    if user is None:
        limited = _enforce_lb_rate_limit(
            request,
            "lb_failed_auth",
            max_attempts=LB_AUTH_FAIL_RATE_LIMIT,
            window_seconds=LB_AUTH_FAIL_WINDOW_SECONDS,
            client_scoped=True,
            db=db,
        )
        db.commit()
        if limited is not None:
            return limited
        return JSONResponse(
            {"code": 200, "message": "Token invalid.", "valid": False}
        )
    db.commit()
    return JSONResponse(
        {
            "code": 200,
            "message": "Token valid.",
            "valid": True,
            "user_name": user.name,
        }
    )


@router.post("/1/submit-listens", dependencies=[Depends(_require_database)])
async def submit_listens(
    request: Request,
) -> Response:
    session_factory = _session_factory(request)

    def prepare_submit() -> tuple[Response | None, int | None]:
        with session_factory() as session:
            _lock_lb_failed_auth(request, session)
            limited = _enforce_lb_rate_limit(
                request,
                "lb_failed_auth",
                max_attempts=LB_AUTH_FAIL_RATE_LIMIT,
                window_seconds=LB_AUTH_FAIL_WINDOW_SECONDS,
                client_scoped=True,
                increment=False,
                db=session,
            )
            if limited is not None:
                session.commit()
                return limited, None
            token = _lb_token(request, allow_query=False)
            if token:
                limited = _enforce_lb_rate_limit(
                    request,
                    f"lb_submit:{hash_token(token)}",
                    max_attempts=LB_SUBMIT_RATE_LIMIT,
                    window_seconds=LB_TOKEN_RATE_WINDOW_SECONDS,
                    client_scoped=False,
                    db=session,
                )
                if limited is not None:
                    session.commit()
                    return limited, None
            user = _lb_user(session, token)
            if user is None:
                limited = _enforce_lb_rate_limit(
                    request,
                    "lb_failed_auth",
                    max_attempts=LB_AUTH_FAIL_RATE_LIMIT,
                    window_seconds=LB_AUTH_FAIL_WINDOW_SECONDS,
                    client_scoped=True,
                    db=session,
                )
                session.commit()
                if limited is not None:
                    return limited, None
                raise _InvalidLbToken
            user_id = int(user.id)
            session.commit()
            return None, user_id

    try:
        limited, user_id = await anyio.to_thread.run_sync(prepare_submit)
    except _InvalidLbToken:
        return _lb_error(401, "Invalid token")
    if limited is not None:
        return limited
    assert user_id is not None

    try:
        body = await _read_body(request, LB_BODY_BYTES_LIMIT)
    except _BodyTooLarge:
        return _lb_error(400, "Request body too large")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _lb_error(400, "Invalid JSON")
    if not isinstance(payload, dict):
        return _lb_error(400, "Invalid JSON body")
    listen_type = payload.get("listen_type")
    if listen_type not in ("single", "playing_now", "import"):
        return _lb_error(400, "Invalid listen_type")
    listens_raw = payload.get("payload")
    if not isinstance(listens_raw, list):
        return _lb_error(400, "payload must be a list")
    if len(listens_raw) == 0:
        return _lb_error(400, "payload must not be empty")
    if len(listens_raw) > LB_LISTEN_COUNT_LIMIT:
        return _lb_error(400, "Too many listens")
    if listen_type != "import" and len(listens_raw) != 1:
        return _lb_error(400, f"{listen_type} requires exactly one listen")

    for item in listens_raw:
        if not isinstance(item, dict):
            return _lb_error(400, "Invalid listen")
        encoded = json.dumps(
            item, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        if len(encoded) > LB_LISTEN_BYTES_LIMIT:
            return _lb_error(400, "Listen too large")

    def store_listens() -> None:
        with session_factory() as session:
            parsed = [_parse_lb_listen(item, listen_type) for item in listens_raw]
            if listen_type == "playing_now":
                _upsert_lb_now_playing(session, user_id, parsed[0])
            else:
                inputs = [
                    _lb_listen_input(user_id, listen, listen_type=listen_type)
                    for listen in parsed
                ]
                for listen_input in inputs:
                    record_listen(session, listen_input)
            session.commit()

    try:
        await anyio.to_thread.run_sync(store_listens)
    except ValueError as exc:
        return _lb_error(400, str(exc))

    return JSONResponse({"status": "ok"})


def _public_base_url(request: Request) -> str:
    settings = request.app.state.settings
    value: str = settings.public_base_url
    return value


@router.get("/api/me/listen-token", response_model=ListenTokenExistsOut)
def get_listen_token(
    request: Request,
    response: Response,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> ListenTokenExistsOut:
    response.headers["Cache-Control"] = "no-store"
    row = db.scalar(select(Link).where(Link.key == f"lb_ingest:{current.id}"))
    return ListenTokenExistsOut(
        exists=row is not None, submit_url=_public_base_url(request)
    )


@router.post(
    "/api/me/listen-token",
    response_model=ListenTokenOut,
    dependencies=[Depends(verify_mutation)],
)
def create_listen_token(
    request: Request,
    response: Response,
    db: Session = Depends(access.database),
    current: User = Depends(access.user),
) -> ListenTokenOut:
    response.headers["Cache-Control"] = "no-store"
    token = generate_token(32)
    key = f"lb_ingest:{current.id}"
    row = db.scalar(select(Link).where(Link.key == key))
    if row is None:
        db.add(
            Link(
                key=key,
                user_id=current.id,
                secret=hash_token(token),
                extra={},
            )
        )
    else:
        row.secret = hash_token(token)
        row.user_id = current.id
    db.flush()
    return ListenTokenOut(token=token, submit_url=_public_base_url(request))


@router.get("/api/admin/plex-webhook", response_model=PlexWebhookOut)
def get_plex_webhook(
    response: Response,
    db: Session = Depends(access.database),
    _admin: User = Depends(access.admin),
) -> PlexWebhookOut:
    response.headers["Cache-Control"] = "no-store"
    exists = (
        db.scalar(select(Link.id).where(Link.key == PLEX_WEBHOOK_LINK_KEY))
        is not None
    )
    cutoff = utcnow() - timedelta(days=ACCOUNT_ZERO_WARNING_DAYS)
    warning = (
        db.scalar(
            select(Notification.id)
            .where(
                Notification.kind == "plex_account_zero",
                or_(
                    Notification.delivered_at.is_(None),
                    Notification.created_at >= cutoff,
                ),
            )
            .limit(1)
        )
        is not None
    )
    return PlexWebhookOut(exists=exists, account_zero_warning=warning)


@router.post(
    "/api/admin/plex-webhook/rotate",
    response_model=PlexWebhookUrlOut,
    dependencies=[Depends(verify_mutation)],
)
def rotate_plex_webhook(
    request: Request,
    response: Response,
    db: Session = Depends(access.database),
    _admin: User = Depends(access.admin),
) -> PlexWebhookUrlOut:
    response.headers["Cache-Control"] = "no-store"
    secret = generate_token(32)
    row = db.scalar(select(Link).where(Link.key == PLEX_WEBHOOK_LINK_KEY))
    if row is None:
        row = Link(
            key=PLEX_WEBHOOK_LINK_KEY,
            user_id=None,
            secret=hash_token(secret),
            extra={},
        )
        db.add(row)
    else:
        row.secret = hash_token(secret)
    db.flush()
    return PlexWebhookUrlOut(
        url=f"{_public_base_url(request)}/hooks/plex/{secret}"
    )
