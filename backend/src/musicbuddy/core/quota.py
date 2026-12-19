"""Weekly per-user quota accounting (USR-05)."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from musicbuddy.core.security import utcnow
from musicbuddy.db.models import User
from musicbuddy.db.music import UsageLedger

GIB: int = 1024**3
WINDOW = timedelta(days=7)


class QuotaExceeded(Exception):
    """Raised when a user has exhausted a weekly quota."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(f"Weekly quota exceeded: {kind}")


def lock_user(db: Session, user_id: int) -> None:
    """Serialize quota reservations for one user within the transaction."""
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('quota'), :user_id)"),
        {"user_id": user_id},
    )


def used(
    db: Session,
    user_id: int,
    kind: str,
    now: datetime | None = None,
) -> int:
    """Sum ledger usage for one user and kind in the trailing 7 days."""
    reference = now if now is not None else utcnow()
    cutoff = reference - WINDOW
    total = db.scalar(
        select(func.coalesce(func.sum(UsageLedger.amount), 0)).where(
            UsageLedger.user_id == user_id,
            UsageLedger.kind == kind,
            UsageLedger.created_at >= cutoff,
        )
    )
    return int(total or 0)


def reserve_activation(db: Session, user: User, artist_id: int) -> None:
    """Reserve one weekly artist activation for a user or raise QuotaExceeded."""
    if user.role == "admin":
        return
    lock_user(db, int(user.id))
    quota = user.quota_artists_week
    if quota is not None and used(db, int(user.id), "artist_activation") >= int(quota):
        raise QuotaExceeded("artist_activation")
    db.add(
        UsageLedger(
            user_id=int(user.id),
            kind="artist_activation",
            amount=1,
            artist_id=artist_id,
        )
    )
    db.flush()


def check_bytes(db: Session, user: User | None, extra_bytes: int = 0) -> None:
    """Check the weekly download byte quota, optionally including extra bytes."""
    if user is None or user.role == "admin":
        return
    lock_user(db, int(user.id))
    quota = user.quota_gb_week
    if quota is not None:
        current = used(db, int(user.id), "download_bytes")
        if current + extra_bytes >= int(quota) * GIB:
            raise QuotaExceeded("download_bytes")


def remaining_bytes(db: Session, user: User | None) -> int | None:
    """Return remaining weekly download bytes, or None when unlimited."""
    if user is None or user.role == "admin":
        return None
    quota = user.quota_gb_week
    if quota is None:
        return None
    limit = int(quota) * GIB
    return max(0, limit - used(db, int(user.id), "download_bytes"))


def record_bytes(
    db: Session,
    user_id: int | None,
    amount: int,
    job_id: int | None,
    *,
    key: str | None = None,
) -> None:
    """Record transferred download bytes for a user in the caller's session.

    Each call inserts a new ledger row stamped with the current time. When
    ``key`` is provided, a row with the same dedupe key is ignored so a
    retried commit of the same delta does not double-count.
    """
    if user_id is None or amount <= 0:
        return
    statement = pg_insert(UsageLedger).values(
        user_id=user_id,
        kind="download_bytes",
        amount=amount,
        job_id=job_id,
        dedupe_key=key,
        created_at=utcnow(),
    )
    if key is not None:
        statement = statement.on_conflict_do_nothing(
            index_elements=[UsageLedger.dedupe_key],
        )
    db.execute(statement)
    db.flush()


__all__ = [
    "GIB",
    "QuotaExceeded",
    "check_bytes",
    "lock_user",
    "record_bytes",
    "remaining_bytes",
    "reserve_activation",
    "used",
]
