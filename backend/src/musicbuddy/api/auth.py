"""Authentication, session and user API routes."""

from __future__ import annotations

import hmac
import math
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Literal, cast
from urllib.parse import quote, urlencode, urlsplit

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from musicbuddy.api.avatars import avatar_path
from musicbuddy.api.schemas import (
    BootstrapIn,
    OkOut,
    PlexAuthOut,
    Role,
    SessionOut,
    Theme,
    ThemeIn,
    UserOut,
    VersionOut,
)
from musicbuddy.core.config import Settings, normalize_origin
from musicbuddy.core.security import (
    csrf_token,
    encrypt_secret,
    generate_token,
    hash_token,
    utcnow,
    verify_csrf,
    verify_password,
)
from musicbuddy.db.models import AppState, PlexAuthState, User, UserSession
from musicbuddy.providers.plex import PlexProviderError

SESSION_COOKIE = "mb_session"
CSRF_COOKIE = "mb_csrf"
PLEX_STATE_COOKIE = "mb_plex_state"

SESSION_IDLE_DAYS = 30
SESSION_IDLE_SECONDS = SESSION_IDLE_DAYS * 24 * 60 * 60
PLEX_STATE_TTL_SECONDS = 10 * 60
RATE_LIMIT_MAX_ATTEMPTS = 10
RATE_LIMIT_WINDOW_SECONDS = 300

router = APIRouter()


class AdminUserOut(UserOut):
    needs_approval: bool
    quota_artists_week: int | None
    quota_gb_week: int | None
    plex_account_id: int | None
    login_access: Literal["profile", "granted", "configured", "bootstrap"]


class DemoState:
    """In-memory state for DEMO_MODE; never touches the production database."""

    def __init__(self) -> None:
        self.theme: Theme = "dark"
        self._rate_events: dict[str, deque[float]] = {}

    def user(self) -> UserOut:
        return UserOut(id=1, name="Demo", role="admin", theme=self.theme, avatar=None)

    def allow(
        self,
        key: str,
        *,
        max_attempts: int = RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds: int = RATE_LIMIT_WINDOW_SECONDS,
        increment: bool = True,
    ) -> bool:
        now = time.time()
        events = self._rate_events.setdefault(key, deque())
        while events and events[0] <= now - window_seconds:
            events.popleft()
        if increment:
            if len(events) >= max_attempts:
                return False
            events.append(now)
            return True
        return len(events) < max_attempts


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


@contextmanager
def db_session(request: Request) -> Iterator[Session]:
    factory = request.app.state.session_factory
    if factory is None:
        raise RuntimeError("Database is not configured")
    with factory() as session:
        yield session


def _request_session_factory(request: Request) -> Any:
    factory = request.app.state.session_factory
    if factory is None:
        raise RuntimeError("Database is not configured")
    return factory


def _client_host(request: Request) -> str:
    return request.client.host if request.client is not None else "unknown"


def _set_cookie(
    response: Response,
    name: str,
    value: str,
    settings: Settings,
    *,
    max_age: int = SESSION_IDLE_SECONDS,
    httponly: bool = True,
) -> None:
    response.set_cookie(
        key=name,
        value=value,
        max_age=max_age,
        path="/",
        httponly=httponly,
        secure=settings.cookie_secure,
        samesite="lax",
    )


def _delete_cookie(
    response: Response, name: str, settings: Settings, *, httponly: bool = True
) -> None:
    response.set_cookie(
        key=name,
        value="",
        max_age=0,
        path="/",
        httponly=httponly,
        secure=settings.cookie_secure,
        samesite="lax",
    )


def _request_origin(request: Request) -> str | None:
    origin = request.headers.get("origin")
    if origin:
        candidate = origin
    else:
        referer = request.headers.get("referer")
        if not referer:
            return None
        parts = urlsplit(referer)
        if not parts.scheme or not parts.netloc:
            return None
        candidate = f"{parts.scheme}://{parts.netloc}"
    try:
        return normalize_origin(candidate)
    except ValueError:
        return None


def verify_mutation(request: Request) -> None:
    """Require a valid double-submit CSRF token and same-origin request."""
    settings = _settings(request)
    nonce = request.cookies.get(CSRF_COOKIE)
    header = request.headers.get("X-CSRF-Token")
    if not verify_csrf(header, nonce, settings.app_key):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")
    if _request_origin(request) != settings.public_origin:
        raise HTTPException(status_code=403, detail="Origin mismatch")


def enforce_rate_limit(
    request: Request,
    action: str,
    *,
    max_attempts: int = RATE_LIMIT_MAX_ATTEMPTS,
    window_seconds: int = RATE_LIMIT_WINDOW_SECONDS,
    client_scoped: bool = True,
    increment: bool = True,
    db: Session | None = None,
    commit: bool = True,
) -> None:
    settings = _settings(request)
    key = f"{action}:{_client_host(request)}" if client_scoped else action
    if settings.demo_mode:
        demo: DemoState = request.app.state.demo_state
        if not demo.allow(
            key,
            max_attempts=max_attempts,
            window_seconds=window_seconds,
            increment=increment,
        ):
            raise HTTPException(
                status_code=429,
                detail="Too many attempts",
                headers={"Retry-After": str(window_seconds)},
            )
        return
    now = utcnow()

    def execute(session: Session) -> tuple[int, datetime]:
        if increment:
            row = session.execute(
                text(
                    """
                    INSERT INTO auth_rate_limits (key, window_start, count)
                    VALUES (:key, :now, 1)
                    ON CONFLICT (key) DO UPDATE SET
                        count = CASE
                            WHEN auth_rate_limits.window_start
                                 + make_interval(secs => :window) <= :now
                            THEN 1
                            ELSE auth_rate_limits.count + 1
                        END,
                        window_start = CASE
                            WHEN auth_rate_limits.window_start
                                 + make_interval(secs => :window) <= :now
                            THEN :now
                            ELSE auth_rate_limits.window_start
                        END
                    RETURNING count, window_start
                    """
                ),
                {"key": key, "now": now, "window": window_seconds},
            ).one()
            if commit:
                session.commit()
            return int(row[0]), row[1]
        existing = session.execute(
            text(
                "SELECT count, window_start FROM auth_rate_limits WHERE key = :key"
            ),
            {"key": key},
        ).first()
        if existing is None or (
            existing[1] + timedelta(seconds=window_seconds) <= now
        ):
            return 0, now
        return int(existing[0]), existing[1]

    if db is not None:
        count, window_start = execute(db)
    else:
        with db_session(request) as session:
            count, window_start = execute(session)

    if increment:
        limited = count > max_attempts
    else:
        limited = count >= max_attempts
    if limited:
        remaining = (
            window_start + timedelta(seconds=window_seconds) - now
        ).total_seconds()
        retry_after = max(1, math.ceil(remaining))
        raise HTTPException(
            status_code=429,
            detail="Too many attempts",
            headers={"Retry-After": str(retry_after)},
        )


def acquire_rate_limit_lock(db: Session, action: str, key: str) -> None:
    """Serialize a rate-limit check/lookup/update sequence for one bucket key."""
    db.execute(
        text(
            "SELECT pg_advisory_xact_lock("
            "hashtext(:action), hashtext(:key))"
        ),
        {"action": action, "key": key},
    )


def public_user(user: User) -> UserOut:
    return UserOut(
        id=user.id,
        name=user.name,
        role=cast(Role, user.role),
        theme=cast(Theme, user.theme),
        avatar=avatar_path(user.id, user.plex_thumb),
    )


def _positive_account_id(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _effective_role(user: User, settings: Settings) -> Role:
    if user.auth_source != "plex":
        return cast(Role, user.role)
    account_id = user.plex_account_id
    if _positive_account_id(account_id) and account_id in settings.plex_admin_id_set:
        return "admin"
    return "member"


def _login_access(
    user: User, settings: Settings
) -> Literal["profile", "granted", "configured", "bootstrap"]:
    if user.auth_source != "plex":
        return "bootstrap"
    account_id = user.plex_account_id
    if _positive_account_id(account_id) and account_id in settings.plex_eligible_ids:
        return "configured"
    if user.plex_login_granted:
        return "granted"
    return "profile"


def serialize_admin_user(user: User, settings: Settings) -> AdminUserOut:
    return AdminUserOut(
        id=user.id,
        name=user.name,
        role=_effective_role(user, settings),
        theme=cast(Theme, user.theme),
        avatar=avatar_path(user.id, user.plex_thumb),
        needs_approval=bool(user.needs_approval),
        quota_artists_week=user.quota_artists_week,
        quota_gb_week=user.quota_gb_week,
        plex_account_id=user.plex_account_id,
        login_access=_login_access(user, settings),
    )


def bootstrap_available(db: Session) -> bool:
    state = db.get(AppState, 1)
    if (
        state is None
        or not state.bootstrap_initialized
        or state.bootstrap_disabled
        or state.bootstrap_user_id is None
    ):
        return False
    user = db.get(User, state.bootstrap_user_id)
    return (
        user is not None
        and not user.disabled
        and user.auth_source == "bootstrap"
        and bool(user.password_hash)
    )


def resolve_session(request: Request, db: Session) -> tuple[User | None, UserSession | None]:
    """Resolve the session cookie, re-checking Plex allowlists and roles."""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None, None
    now = utcnow()
    row = db.scalar(select(UserSession).where(UserSession.token_hash == hash_token(token)))
    if row is None:
        return None, None
    if row.expires_at <= now:
        db.delete(row)
        db.commit()
        return None, None
    user = db.get(User, row.user_id)
    if user is None:
        db.delete(row)
        db.commit()
        return None, None
    if user.disabled:
        db.execute(delete(UserSession).where(UserSession.user_id == user.id))
        db.commit()
        return None, None

    settings = _settings(request)
    changed = False
    if user.auth_source == "plex":
        admin_ids = settings.plex_admin_id_set
        eligible_ids = settings.plex_eligible_ids
        account_id = user.plex_account_id
        allowed = _positive_account_id(account_id) and (
            account_id in eligible_ids or bool(user.plex_login_granted)
        )
        if not allowed:
            db.execute(delete(UserSession).where(UserSession.user_id == user.id))
            db.commit()
            return None, None
        desired_role = "admin" if account_id in admin_ids else "member"
        if user.role != desired_role:
            user.role = desired_role
            changed = True

    row.last_seen_at = now
    row.expires_at = now + timedelta(days=SESSION_IDLE_DAYS)
    changed = True
    if changed:
        db.commit()
    return user, row


def _issue_session(request: Request, db: Session, user: User) -> str:
    old_token = request.cookies.get(SESSION_COOKIE)
    if old_token:
        db.execute(delete(UserSession).where(UserSession.token_hash == hash_token(old_token)))
    token = generate_token(32)
    now = utcnow()
    db.add(
        UserSession(
            user_id=user.id,
            token_hash=hash_token(token),
            last_seen_at=now,
            expires_at=now + timedelta(days=SESSION_IDLE_DAYS),
        )
    )
    return token


def _require_user(request: Request, db: Session) -> User:
    user, _ = resolve_session(request, db)
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def _require_admin(request: Request, db: Session) -> User:
    user = _require_user(request, db)
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin required")
    return user


@router.get("/api/session", response_model=SessionOut)
def get_session(request: Request, response: Response) -> SessionOut:
    settings = _settings(request)
    nonce = request.cookies.get(CSRF_COOKIE)
    if not nonce:
        nonce = generate_token(24)
        _set_cookie(response, CSRF_COOKIE, nonce, settings)
    csrf = csrf_token(nonce, settings.app_key)

    if settings.demo_mode:
        demo: DemoState = request.app.state.demo_state
        return SessionOut(user=demo.user(), csrf=csrf, demo=True, bootstrap=False)

    with db_session(request) as db:
        user, _ = resolve_session(request, db)
        available = bootstrap_available(db)
        public = public_user(user) if user is not None else None
    if user is not None:
        session_token = request.cookies.get(SESSION_COOKIE)
        if session_token:
            _set_cookie(response, SESSION_COOKIE, session_token, settings)
    return SessionOut(user=public, csrf=csrf, demo=False, bootstrap=available)


@router.get("/api/version", response_model=VersionOut)
def get_version(request: Request) -> VersionOut:
    return VersionOut(version=_settings(request).version)


@router.get("/api/users", response_model=list[AdminUserOut])
def list_users(request: Request) -> list[AdminUserOut]:
    settings = _settings(request)
    if settings.demo_mode:
        demo: DemoState = request.app.state.demo_state
        demo_user = demo.user()
        return [
            AdminUserOut(
                id=demo_user.id,
                name=demo_user.name,
                role=demo_user.role,
                theme=demo_user.theme,
                avatar=None,
                needs_approval=False,
                quota_artists_week=None,
                quota_gb_week=None,
                plex_account_id=None,
                login_access="bootstrap",
            )
        ]
    with db_session(request) as db:
        _require_admin(request, db)
        users = db.scalars(select(User).where(User.disabled.is_(False)).order_by(User.id)).all()
        return [serialize_admin_user(user, settings) for user in users]


@router.post(
    "/api/auth/bootstrap",
    response_model=SessionOut,
    dependencies=[Depends(verify_mutation)],
)
def bootstrap_login(request: Request, response: Response, payload: BootstrapIn) -> SessionOut:
    settings = _settings(request)
    if settings.demo_mode:
        raise HTTPException(status_code=400, detail="Bootstrap is not available in demo mode")
    enforce_rate_limit(request, "bootstrap_login")
    with db_session(request) as db:
        state = db.execute(
            select(AppState).where(AppState.id == 1).with_for_update()
        ).scalar_one_or_none()
        if (
            state is None
            or not state.bootstrap_initialized
            or state.bootstrap_disabled
            or state.bootstrap_user_id is None
        ):
            db.commit()
            raise HTTPException(status_code=400, detail="Bootstrap is not available")
        user = db.get(User, state.bootstrap_user_id)
        valid = (
            user is not None
            and not user.disabled
            and user.auth_source == "bootstrap"
            and user.username == payload.username
            and user.password_hash is not None
            and verify_password(user.password_hash, payload.password)
        )
        if not valid or user is None:
            db.commit()
            raise HTTPException(status_code=401, detail="Invalid credentials")
        token = _issue_session(request, db, user)
        db.commit()
        public = public_user(user)
        available = bootstrap_available(db)

    nonce = generate_token(24)
    _set_cookie(response, SESSION_COOKIE, token, settings)
    _set_cookie(response, CSRF_COOKIE, nonce, settings)
    return SessionOut(
        user=public,
        csrf=csrf_token(nonce, settings.app_key),
        demo=False,
        bootstrap=available,
    )


@router.post(
    "/api/auth/plex",
    response_model=PlexAuthOut,
    dependencies=[Depends(verify_mutation)],
)
async def start_plex(request: Request, response: Response) -> PlexAuthOut:
    settings = _settings(request)

    def rate_limit() -> None:
        enforce_rate_limit(request, "plex_pin")

    await anyio.to_thread.run_sync(rate_limit)
    if settings.demo_mode:
        return PlexAuthOut(url="/")
    provider = request.app.state.plex_provider
    client_identifier = f"musicbuddy-{generate_token(16)}"
    try:
        pin = await provider.create_pin(client_identifier)
    except PlexProviderError as exc:
        raise HTTPException(status_code=502, detail="Plex is unavailable") from exc

    state_token = generate_token(24)
    callback_url = (
        f"{settings.public_base_url}/auth/plex/callback?state={quote(state_token, safe='')}"
    )
    query = urlencode(
        {
            "clientID": client_identifier,
            "code": pin.code,
            "context[device][product]": "MusicBuddy",
            "forwardUrl": callback_url,
        },
        quote_via=quote,
    )
    url = f"https://app.plex.tv/auth#?{query}"

    if not settings.demo_mode:
        pin_id = int(pin.pin_id)

        def store_state() -> None:
            with _request_session_factory(request)() as db:
                db.add(
                    PlexAuthState(
                        state_hash=hash_token(state_token),
                        pin_id=pin_id,
                        client_identifier=client_identifier,
                        expires_at=utcnow()
                        + timedelta(seconds=PLEX_STATE_TTL_SECONDS),
                    )
                )
                db.commit()

        await anyio.to_thread.run_sync(store_state)

    _set_cookie(
        response,
        PLEX_STATE_COOKIE,
        state_token,
        settings,
        max_age=PLEX_STATE_TTL_SECONDS,
    )
    return PlexAuthOut(url=url)


@router.get("/auth/plex/callback")
async def plex_callback(request: Request) -> Response:
    settings = _settings(request)

    def rate_limit() -> None:
        enforce_rate_limit(request, "plex_callback")

    await anyio.to_thread.run_sync(rate_limit)

    if settings.demo_mode:
        response = RedirectResponse(url="/", status_code=302)
        _delete_cookie(response, PLEX_STATE_COOKIE, settings)
        return response

    state = request.query_params.get("state")
    cookie_state = request.cookies.get(PLEX_STATE_COOKIE)
    if not state or not cookie_state or not hmac.compare_digest(state, cookie_state):
        raise HTTPException(status_code=400, detail="Invalid auth state")

    def consume_state() -> tuple[int, str]:
        with _request_session_factory(request)() as db:
            now = utcnow()
            consumed = db.execute(
                update(PlexAuthState)
                .where(
                    PlexAuthState.state_hash == hash_token(state),
                    PlexAuthState.consumed_at.is_(None),
                    PlexAuthState.expires_at > now,
                )
                .values(consumed_at=now)
                .returning(PlexAuthState.pin_id, PlexAuthState.client_identifier)
            ).first()
            if consumed is None:
                db.rollback()
                raise HTTPException(
                    status_code=400, detail="Invalid or expired auth state"
                )
            db.commit()
            return int(consumed[0]), str(consumed[1])

    pin_id, client_identifier = await anyio.to_thread.run_sync(consume_state)

    provider = request.app.state.plex_provider
    try:
        pin = await provider.get_pin(pin_id, client_identifier)
        if not pin.auth_token:
            raise HTTPException(status_code=400, detail="Plex sign-in is not complete")
        account = await provider.get_account(pin.auth_token, client_identifier)
    except PlexProviderError as exc:
        raise HTTPException(status_code=502, detail="Plex is unavailable") from exc

    admin_ids = settings.plex_admin_id_set
    eligible_ids = settings.plex_eligible_ids
    if not _positive_account_id(account.id):
        raise HTTPException(status_code=403, detail="Plex account is not allowed")
    env_eligible = account.id in eligible_ids
    desired_role = "admin" if account.id in admin_ids else "member"

    try:
        encrypted_token = encrypt_secret(pin.auth_token, settings.app_key)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail="Unable to store Plex token") from exc

    account_id = int(account.id)
    account_username = account.username
    account_thumb = account.thumb

    def store_login() -> str:
        with _request_session_factory(request)() as db:
            if env_eligible:
                db.execute(
                    pg_insert(User)
                    .values(
                        name=account_username or f"Plex {account_id}",
                        role=desired_role,
                        theme="system",
                        auth_source="plex",
                        plex_account_id=account_id,
                        plex_token_encrypted=encrypted_token,
                        plex_thumb=account_thumb,
                        disabled=False,
                        needs_approval=False,
                        plex_login_granted=False,
                    )
                    .on_conflict_do_nothing(index_elements=["plex_account_id"])
                )
                user = db.execute(
                    select(User)
                    .where(User.plex_account_id == account_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                ).scalar_one_or_none()
                if user is None:
                    raise HTTPException(
                        status_code=403, detail="Plex account is not allowed"
                    )
                if user.disabled:
                    raise HTTPException(
                        status_code=403, detail="Plex account is not allowed"
                    )
            else:
                user = db.execute(
                    select(User)
                    .where(User.plex_account_id == account_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                ).scalar_one_or_none()
                if (
                    user is None
                    or user.auth_source != "plex"
                    or user.disabled
                    or not user.plex_login_granted
                    or not _positive_account_id(user.plex_account_id)
                ):
                    raise HTTPException(
                        status_code=403, detail="Plex account is not allowed"
                    )

            if account_username:
                user.name = account_username
            user.role = desired_role
            user.auth_source = "plex"
            user.plex_token_encrypted = encrypted_token
            if account_thumb is not None:
                user.plex_thumb = account_thumb
            if user.theme not in (
                "system",
                "light",
                "dark",
                "tokyo-night",
                "tokyo-night-storm",
                "tokyo-night-day",
                "catppuccin-latte",
                "catppuccin-frappe",
                "catppuccin-macchiato",
                "catppuccin-mocha",
            ):
                user.theme = "system"

            if desired_role == "admin":
                state_row = db.execute(
                    select(AppState).where(AppState.id == 1).with_for_update()
                ).scalar_one_or_none()
                if state_row is None:
                    state_row = AppState(
                        id=1, bootstrap_initialized=False, bootstrap_disabled=True
                    )
                    db.add(state_row)
                    db.flush()
                if not state_row.bootstrap_disabled:
                    state_row.bootstrap_disabled = True
                    if state_row.bootstrap_user_id is not None:
                        bootstrap_user = db.get(User, state_row.bootstrap_user_id)
                        if bootstrap_user is not None:
                            bootstrap_user.disabled = True
                        db.execute(
                            delete(UserSession).where(
                                UserSession.user_id == state_row.bootstrap_user_id
                            )
                        )

            token = _issue_session(request, db, user)
            db.commit()
            return token

    token = await anyio.to_thread.run_sync(store_login)

    nonce = generate_token(24)
    response = RedirectResponse(url="/", status_code=302)
    _set_cookie(response, SESSION_COOKIE, token, settings)
    _set_cookie(response, CSRF_COOKIE, nonce, settings)
    _delete_cookie(response, PLEX_STATE_COOKIE, settings)
    return response


@router.post(
    "/api/auth/logout",
    response_model=OkOut,
    dependencies=[Depends(verify_mutation)],
)
def logout(request: Request, response: Response) -> OkOut:
    settings = _settings(request)
    if not settings.demo_mode:
        token = request.cookies.get(SESSION_COOKIE)
        if token:
            with db_session(request) as db:
                db.execute(delete(UserSession).where(UserSession.token_hash == hash_token(token)))
                db.commit()
    _delete_cookie(response, SESSION_COOKIE, settings)
    nonce = generate_token(24)
    _set_cookie(response, CSRF_COOKIE, nonce, settings)
    return OkOut(ok=True)


@router.patch(
    "/api/me/theme",
    response_model=UserOut,
    dependencies=[Depends(verify_mutation)],
)
def update_theme(request: Request, payload: ThemeIn) -> UserOut:
    settings = _settings(request)
    if settings.demo_mode:
        demo: DemoState = request.app.state.demo_state
        demo.theme = payload.theme
        return demo.user()
    with db_session(request) as db:
        user = _require_user(request, db)
        user.theme = payload.theme
        db.commit()
        return public_user(user)
