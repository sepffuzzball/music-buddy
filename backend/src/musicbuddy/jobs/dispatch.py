"""Durable job queue dispatch on top of the ``jobs`` table."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from musicbuddy.core import limiter, settings_store
from musicbuddy.core.config import Settings
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.notify import notify
from musicbuddy.core.security import utcnow
from musicbuddy.db.music import Job, JobRun, SchedulerRun
from musicbuddy.db.session import create_engine_from_url
from musicbuddy.jobs.control import JobStopped, ShutdownRequested
from musicbuddy.jobs.registry import DOWNLOAD_KINDS, handler_for

ACTIVE_STATUSES = ("queued", "running")
REQUEST_ACTIVE_STATUSES = ("pending_approval", "queued", "running")
MAX_ATTEMPTS = 3
STALE_RUNNING_TIMEOUT = timedelta(minutes=10)
RETRY_BACKOFF_SECONDS = 30
DOWNLOAD_PERMIT_KEY = 727278

_URL_RE = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*://|/)[^\s\"'<>]+")
_URL_USERINFO_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@")
_BEARER_RE = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~%+/=-]+")
_TERMINAL_JOB_STATUSES = frozenset(
    {"done", "completed", "succeeded", "failed", "error", "cancelled", "canceled", "aborted"}
)

logger = logging.getLogger(__name__)


def _cleanup_import_hook(job: Job) -> None:
    from musicbuddy.jobs.relay import cleanup_import_file

    cleanup_import_file(job)


TERMINAL_HOOKS: dict[str, Callable[[Job], None]] = {
    "listen_import": _cleanup_import_hook,
}


def _run_terminal_hook(job: Job | None) -> None:
    if job is None:
        return
    status = str(job.status or "").strip().lower()
    if status not in _TERMINAL_JOB_STATUSES:
        return
    kind = str(job.kind or "").strip().lower()
    hook = TERMINAL_HOOKS.get(kind)
    if hook is None:
        return
    try:
        hook(job)
    except Exception:
        logger.exception("Terminal hook failed for job %s (%s)", job.id, kind)


def _payload_lock_key(kind: str, user_id: int | None, payload: dict[str, Any]) -> int:
    canonical = json.dumps(
        [kind, user_id, payload],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def enqueue(
    db: Session,
    kind: str,
    user_id: int | None,
    payload: dict[str, Any],
    priority: int = 0,
) -> Job:
    """Create a queued job, reusing an active job with the same payload."""
    lock_key = _payload_lock_key(kind, user_id, payload)
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
    filters = [
        Job.kind == kind,
        Job.status.in_(ACTIVE_STATUSES),
        Job.payload == payload,
    ]
    if user_id is None:
        filters.append(Job.user_id.is_(None))
    else:
        filters.append(Job.user_id == user_id)
    existing = db.scalar(select(Job).where(*filters).order_by(Job.id.asc()).limit(1))
    if existing is not None:
        return existing
    job = Job(
        kind=kind,
        user_id=user_id,
        status="queued",
        priority=priority,
        payload=dict(payload),
        progress=0,
        attempts=0,
        next_run=utcnow(),
    )
    db.add(job)
    db.flush()
    return job


def request_job(
    db: Session,
    kind: str,
    payload: dict[str, Any],
    *,
    owner_id: int | None,
    priority: int = 0,
    needs_approval: bool = False,
) -> tuple[Job, bool]:
    """Create a job or reuse an active one, including pending approvals.

    Returns ``(job, created)``. An existing job is returned unchanged so an
    already-authorized job is never moved back into approval.
    """
    lock_key = _payload_lock_key(kind, owner_id, payload)
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
    filters = [
        Job.kind == kind,
        Job.status.in_(REQUEST_ACTIVE_STATUSES),
        Job.payload == payload,
    ]
    if owner_id is None:
        filters.append(Job.user_id.is_(None))
    else:
        filters.append(Job.user_id == owner_id)
    existing = db.scalar(select(Job).where(*filters).order_by(Job.id.asc()).limit(1))
    if existing is not None:
        return existing, False
    status = "pending_approval" if needs_approval else "queued"
    job = Job(
        kind=kind,
        user_id=owner_id,
        status=status,
        priority=priority,
        payload=dict(payload),
        progress=0,
        attempts=0,
        next_run=utcnow(),
    )
    db.add(job)
    db.flush()
    if needs_approval:
        notify(
            db,
            kind="approval",
            title="Approval needed",
            body=f"{kind} job {job.id} is waiting for admin approval.",
            user_id=None,
            dedupe_key=f"job:{job.id}:approval",
        )
    return job, True


def _scrub_url(match: re.Match[str]) -> str:
    url = match.group(0)
    url = _URL_USERINFO_RE.sub(r"\1***@", url)
    cut = min((index for index in (url.find("?"), url.find("#")) if index != -1), default=-1)
    if cut != -1:
        return url[:cut] + "?***"
    return url


def _sanitize_error(exc: Exception, settings: Settings) -> str:
    raw = str(exc).strip()
    message = raw.splitlines()[0] if raw else ""
    text = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    text = _URL_RE.sub(_scrub_url, text)
    text = _BEARER_RE.sub(r"\1 ***", text)
    secrets_to_scrub = sorted(
        {
            value
            for value in (
                settings.app_key,
                settings.bootstrap_password,
                settings.tidal_client_secret,
                settings.plex_token,
            )
            if value
        },
        key=len,
        reverse=True,
    )
    for secret in secrets_to_scrub:
        text = text.replace(secret, "***")
    if len(text) > 500:
        text = text[:497] + "..."
    return text


def _emit_download_failed(db: Session, job: Job) -> None:
    if job.kind not in DOWNLOAD_KINDS:
        return
    notify(
        db,
        kind="download_failed",
        title="Download failed",
        body=job.error or f"Download job {job.id} failed.",
        user_id=job.user_id,
        dedupe_key=f"job:{job.id}:failed",
    )


def _finish_run(
    db: Session,
    job_id: int,
    claim_token: str | None,
    status: str,
    *,
    error: str | None = None,
) -> None:
    if not claim_token:
        return
    run = db.execute(
        select(JobRun)
        .where(
            JobRun.job_id == job_id,
            JobRun.claim_token == claim_token,
            JobRun.status == "running",
        )
        .order_by(JobRun.id.desc())
        .limit(1)
        .with_for_update()
    ).scalar_one_or_none()
    if run is not None:
        run.status = status
        run.error = error
        run.finished_at = utcnow()


def _recover_stale(db: Session) -> None:
    now = utcnow()
    cutoff = now - STALE_RUNNING_TIMEOUT
    last_seen = func.coalesce(Job.heartbeat_at, Job.started_at)
    stale_jobs = (
        db.scalars(
            select(Job)
            .where(
                Job.status == "running",
                or_(last_seen.is_(None), last_seen < cutoff),
            )
            .with_for_update(skip_locked=True)
        ).all()
    )
    if not stale_jobs:
        return
    terminal_jobs: list[Job] = []
    for job in stale_jobs:
        if job.attempts >= MAX_ATTEMPTS:
            error = job.error or "Worker stopped while running job"
            _finish_run(db, int(job.id), job.claim_token, "failed", error=error)
            job.claim_token = None
            job.heartbeat_at = None
            job.status = "failed"
            job.finished_at = now
            job.error = error
            _emit_download_failed(db, job)
            terminal_jobs.append(job)
        else:
            error = "Recovered stale running job"
            _finish_run(db, int(job.id), job.claim_token, "stopped", error=error)
            job.claim_token = None
            job.heartbeat_at = None
            job.status = "queued"
            job.started_at = None
            job.next_run = now
            job.error = error
    db.commit()
    for job in terminal_jobs:
        _run_terminal_hook(job)


def _downloads_blocked(
    db: Session, settings: Settings, now: Any, *, include_gate: bool = True
) -> bool:
    if not settings.downloads_enabled:
        return True
    app_settings = settings_store.load(db)
    if limiter.in_quiet_hours(now, app_settings):
        return True
    if limiter.caps_reached(db, app_settings):
        return True
    if not limiter.disk_ok(Path(settings.library_path), app_settings):
        return True
    if limiter.blocked_until(db, limiter.TIDAL_PROVIDER) is not None:
        return True
    if not include_gate:
        return False
    gate = db.get(SchedulerRun, "download_gate")
    return gate is not None and gate.next_run is not None and gate.next_run > now


def _acquire_download_permit(db: Session, concurrency: int) -> int | None:
    slots = max(1, int(concurrency))
    for slot in range(1, slots + 1):
        acquired = db.execute(
            text("SELECT pg_try_advisory_lock(:key, :slot)"),
            {"key": DOWNLOAD_PERMIT_KEY, "slot": slot},
        ).scalar_one()
        if bool(acquired):
            return slot
    return None


def _release_download_permit(db: Session, slot: int) -> None:
    try:
        db.rollback()
        db.execute(
            text("SELECT pg_advisory_unlock(:key, :slot)"),
            {"key": DOWNLOAD_PERMIT_KEY, "slot": slot},
        )
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def _claim_next(
    db: Session, settings: Settings, *, download_permit: bool
) -> Job | None:
    now = utcnow()
    filters = [Job.status == "queued", Job.next_run <= now]
    if not download_permit:
        filters.append(Job.kind.notin_(sorted(DOWNLOAD_KINDS)))
    elif _downloads_blocked(db, settings, now):
        if _downloads_blocked(db, settings, now, include_gate=False):
            filters.append(Job.kind.notin_(sorted(DOWNLOAD_KINDS)))
        else:
            filters.append(
                or_(
                    Job.kind.notin_(sorted(DOWNLOAD_KINDS)),
                    Job.extra["phase"].astext.in_(("published", "confirmed")),
                )
            )
    job = db.execute(
        select(Job)
        .where(*filters)
        .order_by(Job.priority.asc(), Job.id.asc())
        .with_for_update(skip_locked=True)
        .limit(1)
    ).scalar_one_or_none()
    if job is None:
        return None
    job.status = "running"
    job.attempts += 1
    job.started_at = now
    job.finished_at = None
    job.error = None
    claim_token = secrets.token_hex(16)
    job.claim_token = claim_token
    job.heartbeat_at = now
    db.add(
        JobRun(
            job_id=job.id,
            attempt=job.attempts,
            claim_token=claim_token,
            status="running",
            started_at=now,
        )
    )
    db.commit()
    return job


def _lock_job(db: Session, job_id: int) -> Job | None:
    return db.execute(
        select(Job)
        .where(Job.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _mark_failed(db: Session, job: Job, exc: Exception, settings: Settings) -> None:
    now = utcnow()
    job.error = _sanitize_error(exc, settings)
    job.claim_token = None
    if job.attempts >= MAX_ATTEMPTS:
        job.status = "failed"
        job.finished_at = now
        _emit_download_failed(db, job)
    else:
        job.status = "queued"
        job.started_at = None
        backoff = RETRY_BACKOFF_SECONDS * (2 ** (job.attempts - 1))
        job.next_run = now + timedelta(seconds=backoff)


def _requeue(db: Session, job_id: int, claim_token: str | None) -> None:
    """Return a yielded job to the queue without counting the attempt."""
    job = _lock_job(db, job_id)
    if job is not None and job.status == "running" and job.claim_token == claim_token:
        job.status = "queued"
        job.attempts = max(0, int(job.attempts or 0) - 1)
        job.claim_token = None
        job.heartbeat_at = None
        job.started_at = None
        job.error = None
        job.next_run = utcnow()
        _finish_run(db, job_id, claim_token, "stopped", error=None)
    else:
        _finish_run(db, job_id, claim_token, "stopped", error=None)
    db.commit()


def _defer(
    db: Session,
    job_id: int,
    claim_token: str | None,
    until: datetime,
    exc: ProviderBlocked,
    settings: Settings,
) -> None:
    """Defer a provider-blocked job until ``until`` without counting the attempt."""
    job = _lock_job(db, job_id)
    error = _sanitize_error(exc, settings)
    if job is not None and job.status == "running" and job.claim_token == claim_token:
        job.status = "queued"
        job.attempts = max(0, int(job.attempts or 0) - 1)
        job.claim_token = None
        job.heartbeat_at = None
        job.started_at = None
        job.finished_at = None
        job.error = None
        job.next_run = until
        _finish_run(db, job_id, claim_token, "deferred", error=error)
    else:
        _finish_run(db, job_id, claim_token, "stopped", error=error)
    db.commit()


def run_next(settings: Settings) -> bool:
    """Claim and run one due job. Returns False when the queue has no due job."""
    engine = create_engine_from_url(settings.database_url)
    connection = engine.connect()
    db = Session(bind=connection, expire_on_commit=False)
    permit_slot: int | None = None
    try:
        _recover_stale(db)
        if settings.downloads_enabled:
            app_settings = settings_store.load(db)
            permit_slot = _acquire_download_permit(
                db, int(app_settings.download_concurrency)
            )
        job = _claim_next(db, settings, download_permit=permit_slot is not None)
        if job is None:
            return False
        job_id = job.id
        claim_token = job.claim_token
        try:
            handler = handler_for(job.kind)
            handler(db, job, settings)
        except ShutdownRequested:
            db.rollback()
            _requeue(db, job_id, claim_token)
            _run_terminal_hook(db.get(Job, job_id))
            return True
        except ProviderBlocked as exc:
            db.rollback()
            _defer(db, job_id, claim_token, exc.until, exc, settings)
            _run_terminal_hook(db.get(Job, job_id))
            return True
        except JobStopped as exc:
            db.rollback()
            if str(getattr(exc, "status", "") or "").strip().lower() == "queued":
                _requeue(db, job_id, claim_token)
                _run_terminal_hook(db.get(Job, job_id))
            else:
                stopped_job = _lock_job(db, job_id)
                _finish_run(db, job_id, claim_token, "stopped", error=None)
                db.commit()
                _run_terminal_hook(stopped_job)
            return True
        except Exception as exc:
            db.rollback()
            failed_job = _lock_job(db, job_id)
            if (
                failed_job is not None
                and failed_job.status == "running"
                and failed_job.claim_token == claim_token
            ):
                _mark_failed(db, failed_job, exc, settings)
                _finish_run(db, job_id, claim_token, "failed", error=failed_job.error)
            else:
                _finish_run(db, job_id, claim_token, "stopped", error=None)
            db.commit()
            _run_terminal_hook(failed_job)
            return True
        db.flush()
        finished_job = _lock_job(db, job_id)
        if (
            finished_job is not None
            and finished_job.status == "running"
            and finished_job.claim_token == claim_token
        ):
            finished_job.status = "done"
            finished_job.progress = 100
            finished_job.finished_at = utcnow()
            finished_job.error = None
            finished_job.claim_token = None
            _finish_run(db, job_id, claim_token, "done", error=None)
            if finished_job.kind in DOWNLOAD_KINDS:
                notify(
                    db,
                    kind="downloaded",
                    title="Download complete",
                    body=f"Download job {job_id} completed.",
                    user_id=finished_job.user_id,
                    dedupe_key=f"job:{job_id}:downloaded",
                )
        elif (
            finished_job is not None
            and finished_job.status == "queued"
            and finished_job.claim_token is None
        ):
            _finish_run(db, job_id, claim_token, "deferred", error=None)
        else:
            _finish_run(db, job_id, claim_token, "stopped", error=None)
        db.commit()
        _run_terminal_hook(finished_job)
        return True
    finally:
        if permit_slot is not None:
            _release_download_permit(db, permit_slot)
        db.close()
        connection.close()
        engine.dispose()
