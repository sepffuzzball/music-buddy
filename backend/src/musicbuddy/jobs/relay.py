"""Relay outbox forwarding to Last.fm/ListenBrainz and one-off history import jobs."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from musicbuddy.core import limiter
from musicbuddy.core.config import Settings
from musicbuddy.core.notify import notify
from musicbuddy.core.security import decrypt_secret, utcnow
from musicbuddy.db.listening import Listen, RelayOutbox
from musicbuddy.db.music import Job, Link
from musicbuddy.jobs import control
from musicbuddy.listening.imports import import_file
from musicbuddy.providers.lastfm import (
    LastfmError,
    LastfmInvalidSession,
    LastfmProviderError,
    ScrobbleAck,
    ScrobbleResult,
)
from musicbuddy.providers.lastfm import provider_for as _default_lastfm_provider
from musicbuddy.providers.listenbrainz import (
    relay_provider_for as _default_listenbrainz_provider,
)

MAX_RELAY_ATTEMPTS = 10
BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 6 * 60 * 60
LASTFM_BATCH_SIZE = 50
LISTENBRAINZ_BATCH_SIZE = 1000
_CANCELLED_STATUSES = frozenset({"cancelled", "canceled", "aborted"})
_TERMINAL_JOB_STATUSES = frozenset(
    {"done", "completed", "succeeded", "failed", "error", *_CANCELLED_STATUSES}
)
IMPORT_SWEEP_AGE_SECONDS = 3600

_URL_RE = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*://|/)[^\s\"'<>]+")
_AUTH_RE = re.compile(r"(?i)\b(Bearer|Token)\s+[A-Za-z0-9._~%+/=-]+")


class RelayJobError(RuntimeError):
    """Raised when a relay or import job cannot be executed."""


def lastfm_provider_for(settings: Settings, db: Session) -> Any:
    return _default_lastfm_provider(settings, db)


def listenbrainz_provider_for(settings: Settings, db: Session) -> Any:
    return _default_listenbrainz_provider(settings, db)


def _close_provider(provider: Any) -> None:
    close = getattr(provider, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _scrub_url(match: re.Match[str]) -> str:
    url = match.group(0)
    cut = min(
        (index for index in (url.find("?"), url.find("#")) if index != -1),
        default=-1,
    )
    if cut != -1:
        return url[:cut] + "?***"
    return url


def _sanitize_error(exc: Exception, secrets: Sequence[str]) -> str:
    raw = str(exc).strip()
    message = raw.splitlines()[0] if raw else ""
    text = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    for secret in sorted({value for value in secrets if value}, key=len, reverse=True):
        text = text.replace(secret, "***")
    text = _AUTH_RE.sub(lambda match: f"{match.group(1)} ***", text)
    text = _URL_RE.sub(_scrub_url, text)
    text = " ".join(text.split())
    if len(text) > 200:
        text = text[:197] + "..."
    return text


def _mark_sent(rows: list[RelayOutbox]) -> None:
    for row in rows:
        row.state = "sent"
        row.next_attempt_at = None
        row.last_error = None


def _mark_failed_permanently(
    rows: list[RelayOutbox], message: str
) -> None:
    for row in rows:
        row.state = "failed"
        row.next_attempt_at = None
        row.last_error = message[:200]


def _mark_ignored(row: RelayOutbox, ack: ScrobbleAck) -> None:
    row.state = "failed"
    row.next_attempt_at = None
    code = ack.code or "ignored"
    message = f"ignored code {code}"
    if ack.message:
        message = f"{message}: {ack.message}"
    row.last_error = message[:200]


def _coerce_ack(item: Any) -> ScrobbleAck:
    if isinstance(item, ScrobbleAck):
        return item
    if item is True:
        return ScrobbleAck("accepted")
    if item is False:
        return ScrobbleAck("ignored", code="ignored")
    if isinstance(item, str):
        code = item.strip()
        if not code:
            return ScrobbleAck("unknown")
        if code == "0":
            return ScrobbleAck("accepted")
        return ScrobbleAck("ignored", code=code)
    if isinstance(item, dict):
        status = item.get("status")
        if status in ("accepted", "ignored", "unknown"):
            return ScrobbleAck(
                status,
                code=str(item.get("code")) if item.get("code") is not None else None,
                message=str(item.get("message") or ""),
            )
        accepted = item.get("accepted")
        if accepted is True:
            return ScrobbleAck("accepted")
        code_raw = item.get("code")
        if code_raw is None and item.get("ignored") is not None:
            code_raw = item.get("ignored")
        code = str(code_raw).strip() if code_raw is not None else ""
        message = item.get("message")
        if accepted is False or code not in ("", "0"):
            return ScrobbleAck(
                "ignored",
                code=code or "ignored",
                message=str(message) if isinstance(message, str) else "",
            )
        if code == "0":
            return ScrobbleAck("accepted")
        return ScrobbleAck(
            "unknown",
            code=code or None,
            message=str(message) if isinstance(message, str) else "",
        )
    raw_status = getattr(item, "status", None)
    if raw_status in ("accepted", "ignored", "unknown"):
        raw_code = getattr(item, "code", None)
        message = getattr(item, "message", "")
        return ScrobbleAck(
            raw_status,
            code=str(raw_code) if raw_code is not None else None,
            message=str(message) if message else "",
        )
    accepted = getattr(item, "accepted", None)
    if isinstance(accepted, bool):
        if accepted:
            return ScrobbleAck("accepted")
        raw_code = getattr(item, "code", None)
        return ScrobbleAck(
            "ignored",
            code=str(raw_code) if raw_code is not None else "ignored",
        )
    return ScrobbleAck("unknown")


def _scrobble_acks(result: Any, count: int) -> list[ScrobbleAck]:
    if result is None:
        return [ScrobbleAck("unknown") for _ in range(count)]
    if isinstance(result, ScrobbleAck):
        raw: list[Any] = [result]
    elif isinstance(result, ScrobbleResult):
        raw = list(result.acks)
    elif isinstance(result, (list, tuple)):
        raw = list(result)
    elif hasattr(result, "acks"):
        raw = list(result.acks)
    else:
        return [ScrobbleAck("unknown") for _ in range(count)]
    acks = [_coerce_ack(item) for item in raw[:count]]
    if len(acks) < count:
        acks.extend(ScrobbleAck("unknown") for _ in range(count - len(acks)))
    return acks


def _lastfm_retryable(exc: Exception) -> bool:
    if isinstance(exc, limiter.ProviderBlocked):
        return True
    if isinstance(exc, LastfmProviderError):
        return exc.status_code is None or exc.status_code >= 500 or exc.status_code == 429
    if isinstance(exc, LastfmError):
        return exc.status_code is not None and (
            exc.status_code >= 500 or exc.status_code == 429
        )
    return True


def _delete_source(source: Path) -> None:
    try:
        source.unlink(missing_ok=True)
    except OSError:
        pass


def cleanup_import_file(job: Job) -> None:
    """Remove the staged file referenced by a terminal import job."""
    payload = job.payload if isinstance(job.payload, dict) else {}
    path_raw = payload.get("path")
    if isinstance(path_raw, str) and path_raw.strip():
        _delete_source(Path(path_raw.strip()))


def sweep_import_files(db: Session, settings: Settings) -> None:
    """Remove old staged import files whose jobs are terminal or missing."""
    directory = Path(settings.staging_path) / "imports"
    try:
        if not directory.is_dir():
            return
        entries = list(directory.iterdir())
    except OSError:
        return
    active_by_path: dict[Path, bool] = {}
    jobs = db.scalars(select(Job).where(Job.kind == "listen_import")).all()
    for job in jobs:
        payload = job.payload if isinstance(job.payload, dict) else {}
        path_raw = payload.get("path")
        if not isinstance(path_raw, str) or not path_raw.strip():
            continue
        status = str(job.status or "").strip().lower()
        active = status not in _TERMINAL_JOB_STATUSES
        key = Path(path_raw.strip()).resolve()
        active_by_path[key] = active_by_path.get(key, False) or active
    now = utcnow().timestamp()
    for entry in entries:
        try:
            if not entry.is_file():
                continue
            if now - entry.stat().st_mtime < IMPORT_SWEEP_AGE_SECONDS:
                continue
            entry_active = active_by_path.get(entry.resolve())
            if entry_active is not True:
                _delete_source(entry)
        except OSError:
            continue


def _record_failure(
    rows: list[RelayOutbox], exc: Exception, secrets: Sequence[str]
) -> None:
    message = _sanitize_error(exc, secrets)
    current = utcnow()
    for row in rows:
        attempts = int(row.attempts or 0) + 1
        row.attempts = attempts
        row.last_error = message[:200]
        if attempts >= MAX_RELAY_ATTEMPTS:
            row.state = "failed"
            row.next_attempt_at = None
        else:
            delay = min(
                BACKOFF_BASE_SECONDS * (2**attempts), BACKOFF_MAX_SECONDS
            )
            row.next_attempt_at = current + timedelta(seconds=delay)


def _lastfm_track(listen: Listen) -> dict[str, Any]:
    track: dict[str, Any] = {
        "artist": listen.artist_name,
        "track": listen.track_name,
        "timestamp": int(listen.listened_at.timestamp()),
    }
    if listen.release_name:
        track["album"] = listen.release_name
    return track


def _listenbrainz_listen(listen: Listen) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "artist_name": listen.artist_name,
        "track_name": listen.track_name,
    }
    if listen.release_name:
        metadata["release_name"] = listen.release_name
    additional: dict[str, Any] = {}
    if listen.recording_mbid:
        additional["recording_mbid"] = listen.recording_mbid
    if listen.release_mbid:
        additional["release_mbid"] = listen.release_mbid
    if listen.isrc:
        additional["isrc"] = listen.isrc
    if listen.artist_mbids:
        additional["artist_mbids"] = list(listen.artist_mbids)
    if additional:
        metadata["additional_info"] = additional
    return {
        "listened_at": int(listen.listened_at.timestamp()),
        "track_metadata": metadata,
    }


def _send_lastfm(
    db: Session,
    job: Job,
    settings: Settings,
    *,
    user_id: int,
    link: Link,
    token: str,
    pairs: list[tuple[RelayOutbox, Listen]],
    provider: Any,
) -> None:
    secrets = [
        settings.app_key,
        settings.lastfm_api_secret,
        settings.lastfm_api_key,
        token,
    ]
    for start in range(0, len(pairs), LASTFM_BATCH_SIZE):
        chunk = pairs[start : start + LASTFM_BATCH_SIZE]
        rows = [row for row, _ in chunk]
        tracks = [_lastfm_track(listen) for _, listen in chunk]
        try:
            result = provider.scrobble(token, tracks)
        except limiter.ProviderBlocked:
            raise
        except LastfmInvalidSession:
            db.delete(link)
            notify(
                db,
                kind="link_failed",
                title="Last.fm disconnected",
                body=(
                    "Last.fm rejected the stored session key. Link your "
                    "Last.fm account again in settings."
                ),
                user_id=user_id,
            )
            _mark_failed_permanently(rows, "invalid session")
            db.flush()
            db.commit()
            control.checkpoint(db, job)
            break
        except Exception as exc:
            if _lastfm_retryable(exc):
                _record_failure(rows, exc, secrets)
            else:
                _mark_failed_permanently(rows, _sanitize_error(exc, secrets))
            db.flush()
            db.commit()
            control.checkpoint(db, job)
            break
        else:
            acks = _scrobble_acks(result, len(rows))
            unknown_rows: list[RelayOutbox] = []
            for row, ack in zip(rows, acks, strict=True):
                if ack.status == "accepted":
                    _mark_sent([row])
                elif ack.status == "ignored":
                    _mark_ignored(row, ack)
                else:
                    unknown_rows.append(row)
            if unknown_rows:
                _record_failure(
                    unknown_rows,
                    LastfmProviderError("Ambiguous Last.fm scrobble response"),
                    secrets,
                )
            db.flush()
            db.commit()
            control.checkpoint(db, job)
            if unknown_rows:
                break


def _send_listenbrainz(
    db: Session,
    job: Job,
    settings: Settings,
    *,
    token: str,
    pairs: list[tuple[RelayOutbox, Listen]],
    provider: Any,
) -> None:
    secrets = [settings.app_key, token]
    for start in range(0, len(pairs), LISTENBRAINZ_BATCH_SIZE):
        chunk = pairs[start : start + LISTENBRAINZ_BATCH_SIZE]
        for row, listen in chunk:
            try:
                provider.submit_listens(
                    token,
                    [_listenbrainz_listen(listen)],
                    listen_type="single",
                )
            except limiter.ProviderBlocked:
                raise
            except Exception as exc:
                _record_failure([row], exc, secrets)
                db.flush()
                db.commit()
                control.checkpoint(db, job)
                return
            else:
                _mark_sent([row])
                db.commit()
                control.checkpoint(db, job)


def _process_group(
    db: Session,
    job: Job,
    settings: Settings,
    *,
    user_id: int,
    target: str,
    rows: list[RelayOutbox],
) -> None:
    link = db.scalar(
        select(Link).where(Link.key == f"relay:{target}:{user_id}")
    )
    if link is None:
        _mark_failed_permanently(rows, "not linked")
        db.flush()
        control.checkpoint(db, job)
        return
    try:
        token = decrypt_secret(link.secret, settings.app_key)
    except (ValueError, TypeError) as exc:
        _record_failure(rows, exc, [settings.app_key])
        db.flush()
        control.checkpoint(db, job)
        return

    listen_ids = [int(row.listen_id) for row in rows]
    listens = {
        int(listen.id): listen
        for listen in db.scalars(
            select(Listen).where(Listen.id.in_(listen_ids))
        ).all()
    }
    pairs: list[tuple[RelayOutbox, Listen]] = []
    for row in rows:
        listen = listens.get(int(row.listen_id))
        if listen is None:
            row.state = "failed"
            row.next_attempt_at = None
            row.last_error = "missing listen"
        else:
            pairs.append((row, listen))
    if not pairs:
        db.flush()
        control.checkpoint(db, job)
        return
    db.flush()

    provider = (
        lastfm_provider_for(settings, db)
        if target == "lastfm"
        else listenbrainz_provider_for(settings, db)
    )
    try:
        if target == "lastfm":
            _send_lastfm(
                db,
                job,
                settings,
                user_id=user_id,
                link=link,
                token=token,
                pairs=pairs,
                provider=provider,
            )
        elif target == "listenbrainz":
            _send_listenbrainz(
                db,
                job,
                settings,
                token=token,
                pairs=pairs,
                provider=provider,
            )
        else:
            raise RelayJobError(f"Unsupported relay target: {target!r}")
    finally:
        _close_provider(provider)


def _handle_relay_listens(db: Session, job: Job, settings: Settings) -> None:
    now = utcnow()
    rows = db.scalars(
        select(RelayOutbox)
        .where(
            RelayOutbox.state == "pending",
            or_(
                RelayOutbox.next_attempt_at.is_(None),
                RelayOutbox.next_attempt_at <= now,
            ),
        )
        .order_by(RelayOutbox.id)
        .with_for_update(skip_locked=True)
    ).all()
    if not rows:
        return
    groups: dict[tuple[int, str], list[RelayOutbox]] = {}
    for row in rows:
        groups.setdefault((int(row.user_id), str(row.target)), []).append(row)
    for (user_id, target), group_rows in groups.items():
        _process_group(
            db,
            job,
            settings,
            user_id=user_id,
            target=target,
            rows=group_rows,
        )


def _handle_listen_import(db: Session, job: Job, settings: Settings) -> None:
    """Run a staged import; terminal file cleanup is owned by dispatch."""
    payload = job.payload if isinstance(job.payload, dict) else {}
    path_raw = payload.get("path")
    if not isinstance(path_raw, str) or not path_raw.strip():
        raise RelayJobError("Invalid listen_import payload: missing path")
    source = Path(path_raw)
    format_raw = payload.get("format")
    user_raw = payload.get("user_id")
    if not isinstance(format_raw, str) or not format_raw.strip():
        raise RelayJobError("Invalid listen_import payload: missing format")
    try:
        user_id = int(user_raw)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise RelayJobError(
            "Invalid listen_import payload: missing user_id"
        ) from exc
    result = import_file(
        db,
        source,
        user_id,
        format_raw,
        checkpoint=lambda: control.checkpoint(db, job),
    )
    row = db.scalar(
        select(Job)
        .where(Job.id == job.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is not None:
        extra = dict(row.extra) if isinstance(row.extra, dict) else {}
        extra.update(result)
        row.extra = extra
        row.heartbeat_at = utcnow()
        db.flush()


def handle(db: Session, job: Job, settings: Settings) -> None:
    """Execute a relay or import job."""
    kind = str(job.kind or "").strip().lower()
    if kind == "relay_listens":
        sweep_import_files(db, settings)
        _handle_relay_listens(db, job, settings)
    elif kind == "listen_import":
        sweep_import_files(db, settings)
        _handle_listen_import(db, job, settings)
    else:
        raise RelayJobError(f"Unsupported relay job kind: {kind!r}")
    db.commit()


__all__ = [
    "BACKOFF_BASE_SECONDS",
    "BACKOFF_MAX_SECONDS",
    "IMPORT_SWEEP_AGE_SECONDS",
    "LASTFM_BATCH_SIZE",
    "LISTENBRAINZ_BATCH_SIZE",
    "MAX_RELAY_ATTEMPTS",
    "RelayJobError",
    "cleanup_import_file",
    "handle",
    "lastfm_provider_for",
    "listenbrainz_provider_for",
    "sweep_import_files",
]
