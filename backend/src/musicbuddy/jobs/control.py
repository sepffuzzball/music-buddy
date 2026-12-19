"""Cooperative job control: checkpointing running jobs and detecting stops."""

from __future__ import annotations

import threading

from sqlalchemy import select
from sqlalchemy.orm import Session

from musicbuddy.core.security import utcnow
from musicbuddy.db.music import Job

_shutdown_event = threading.Event()


class JobStopped(Exception):
    """Raised when a running job has been cancelled, paused or lost its claim."""

    status: str

    def __init__(self, status: str) -> None:
        super().__init__(f"Job stopped: {status}")
        self.status = status


class ShutdownRequested(JobStopped):
    """Raised when graceful shutdown asks the current job to yield (REL-02)."""

    def __init__(self) -> None:
        super().__init__("shutdown")


def request_shutdown() -> None:
    """Mark the process as shutting down; checked at job checkpoints."""
    _shutdown_event.set()


def shutdown_requested() -> bool:
    """Return True once graceful shutdown has been requested."""
    return _shutdown_event.is_set()


def checkpoint(db: Session, job: Job) -> None:
    """Verify the job is still ours and running, then refresh its heartbeat.

    Locks the job row so a concurrent cancellation or state change is observed.
    Raises ``JobStopped`` when the row is no longer ``running`` or is owned by a
    different claim token. Raises ``ShutdownRequested`` when graceful shutdown
    was requested (REL-02). Otherwise records a heartbeat and commits.
    """
    expected_token = job.claim_token
    row = db.execute(
        select(Job)
        .where(Job.id == job.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if row is None:
        raise JobStopped("missing")
    status = str(row.status or "").strip().lower()
    if status != "running" or row.claim_token != expected_token:
        raise JobStopped(status)
    if shutdown_requested():
        raise ShutdownRequested()
    row.heartbeat_at = utcnow()
    db.commit()
