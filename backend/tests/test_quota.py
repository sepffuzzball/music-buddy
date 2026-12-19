"""Tests for weekly quota accounting and concurrency (USR-05)."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from musicbuddy.core import quota
from musicbuddy.core.quota import GIB, QuotaExceeded
from musicbuddy.core.security import utcnow
from musicbuddy.db.models import User
from musicbuddy.db.music import UsageLedger
from musicbuddy.db.session import create_engine_from_url, make_session_factory


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def _make_user(
    db: Session,
    *,
    role: str = "member",
    quota_artists_week: int | None = None,
    quota_gb_week: int | None = None,
) -> User:
    user = User(
        name=f"User-{role}",
        role=role,
        theme="system",
        auth_source="bootstrap",
        disabled=False,
        quota_artists_week=quota_artists_week,
        quota_gb_week=quota_gb_week,
    )
    db.add(user)
    db.commit()
    return user


def test_reserve_activation_records_ledger_and_enforces_limit(db: Session) -> None:
    user = _make_user(db, quota_artists_week=2)
    quota.reserve_activation(db, user, artist_id=101)
    db.commit()
    quota.reserve_activation(db, user, artist_id=102)
    db.commit()
    assert quota.used(db, int(user.id), "artist_activation") == 2

    with pytest.raises(QuotaExceeded) as exc_info:
        quota.reserve_activation(db, user, artist_id=103)
    assert exc_info.value.kind == "artist_activation"
    db.rollback()

    rows = db.scalars(
        select(UsageLedger).where(UsageLedger.user_id == user.id)
    ).all()
    assert len(rows) == 2
    assert {row.artist_id for row in rows} == {101, 102}
    assert all(row.amount == 1 for row in rows)


def test_reserve_activation_unlimited_and_admin_exempt(db: Session) -> None:
    unlimited = _make_user(db, quota_artists_week=None)
    for artist_id in range(3):
        quota.reserve_activation(db, unlimited, artist_id=artist_id)
    db.commit()
    assert quota.used(db, int(unlimited.id), "artist_activation") == 3

    admin = _make_user(db, role="admin", quota_artists_week=1)
    db.add(
        UsageLedger(
            user_id=int(admin.id),
            kind="artist_activation",
            amount=1,
            artist_id=1,
        )
    )
    db.commit()
    quota.reserve_activation(db, admin, artist_id=2)
    db.commit()
    admin_count = db.scalar(
        select(func.count(UsageLedger.id)).where(UsageLedger.user_id == admin.id)
    )
    assert admin_count == 1


def test_used_only_counts_trailing_seven_days_and_matching_kind(db: Session) -> None:
    user = _make_user(db)
    now = utcnow()
    db.add_all(
        [
            UsageLedger(
                user_id=int(user.id),
                kind="artist_activation",
                amount=1,
                created_at=now - timedelta(days=1),
            ),
            UsageLedger(
                user_id=int(user.id),
                kind="artist_activation",
                amount=5,
                created_at=now - timedelta(days=8),
            ),
            UsageLedger(
                user_id=int(user.id),
                kind="download_bytes",
                amount=100,
                created_at=now - timedelta(days=1),
            ),
        ]
    )
    db.commit()
    assert quota.used(db, int(user.id), "artist_activation", now=now) == 1
    assert quota.used(db, int(user.id), "download_bytes", now=now) == 100


def test_check_bytes_limits_and_exemptions(db: Session) -> None:
    member = _make_user(db, quota_gb_week=1)
    quota.check_bytes(db, member)
    db.add(
        UsageLedger(
            user_id=int(member.id),
            kind="download_bytes",
            amount=GIB - 1,
        )
    )
    db.commit()
    quota.check_bytes(db, member)
    with pytest.raises(QuotaExceeded) as exc_info:
        quota.check_bytes(db, member, extra_bytes=1)
    assert exc_info.value.kind == "download_bytes"

    quota.record_bytes(db, int(member.id), 1, job_id=7)
    db.commit()
    with pytest.raises(QuotaExceeded):
        quota.check_bytes(db, member)

    admin = _make_user(db, role="admin", quota_gb_week=0)
    quota.check_bytes(db, admin)

    unlimited = _make_user(db, quota_gb_week=None)
    quota.check_bytes(db, unlimited, extra_bytes=10 * GIB)

    quota.check_bytes(db, None, extra_bytes=10 * GIB)


def test_record_bytes_noops_for_missing_user_or_nonpositive_amount(db: Session) -> None:
    user = _make_user(db)
    quota.record_bytes(db, None, 100, job_id=1)
    quota.record_bytes(db, int(user.id), 0, job_id=2)
    quota.record_bytes(db, int(user.id), -5, job_id=3)
    db.commit()
    assert db.scalars(select(UsageLedger)).all() == []

    quota.record_bytes(db, int(user.id), 42, job_id=9)
    db.commit()
    row = db.scalar(select(UsageLedger).where(UsageLedger.user_id == user.id))
    assert row is not None
    assert row.kind == "download_bytes"
    assert row.amount == 42
    assert row.job_id == 9


def test_remaining_bytes_limits_and_unlimited(db: Session) -> None:
    member = _make_user(db, quota_gb_week=1)
    assert quota.remaining_bytes(db, member) == GIB
    quota.record_bytes(db, int(member.id), GIB // 2, job_id=1)
    db.commit()
    assert quota.remaining_bytes(db, member) == GIB - GIB // 2
    quota.record_bytes(db, int(member.id), GIB, job_id=2)
    db.commit()
    assert quota.remaining_bytes(db, member) == 0

    admin = _make_user(db, role="admin", quota_gb_week=0)
    assert quota.remaining_bytes(db, admin) is None
    unlimited = _make_user(db, quota_gb_week=None)
    assert quota.remaining_bytes(db, unlimited) is None
    assert quota.remaining_bytes(db, None) is None


def test_record_bytes_key_insert_once_and_uses_caller_transaction(
    database_url: str,
) -> None:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as setup:
            user = _make_user(setup, quota_gb_week=10)
            user_id = int(user.id)

        first = factory()
        second = factory()
        try:
            quota.record_bytes(first, user_id, 10, job_id=1, key="job:1")
            quota.record_bytes(first, user_id, 5, job_id=1, key="job:1")
            uncommitted = second.scalar(
                select(func.count(UsageLedger.id)).where(
                    UsageLedger.user_id == user_id
                )
            )
            assert uncommitted == 0

            first.commit()
            row = second.scalar(
                select(UsageLedger).where(UsageLedger.user_id == user_id)
            )
            assert row is not None
            assert row.kind == "download_bytes"
            assert row.amount == 10
            assert row.job_id == 1
            assert row.dedupe_key == "job:1"

            quota.record_bytes(first, user_id, 7, job_id=2, key="job:2")
            first.commit()
            count = second.scalar(
                select(func.count(UsageLedger.id)).where(
                    UsageLedger.user_id == user_id
                )
            )
            total = second.scalar(
                select(func.sum(UsageLedger.amount)).where(
                    UsageLedger.user_id == user_id
                )
            )
            assert count == 2
            assert total == 17
        finally:
            first.close()
            second.close()
    finally:
        engine.dispose()


def test_concurrent_reserve_is_serialized_by_user_lock(database_url: str) -> None:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as setup:
            user = _make_user(setup, quota_artists_week=1)
            user_id = int(user.id)

        first = factory()
        second = factory()
        try:
            first_user = first.get(User, user_id)
            assert first_user is not None
            quota.reserve_activation(first, first_user, artist_id=1)
            second_user = second.get(User, user_id)
            assert second_user is not None

            outcome: dict[str, str] = {}

            def contender() -> None:
                try:
                    quota.reserve_activation(second, second_user, artist_id=2)
                    outcome["status"] = "ok"
                except QuotaExceeded as exc:
                    outcome["status"] = "quota"
                    outcome["kind"] = exc.kind
                finally:
                    second.close()

            thread = threading.Thread(target=contender)
            thread.start()
            time.sleep(0.3)
            assert thread.is_alive()

            first.commit()
            thread.join(timeout=5)
            assert not thread.is_alive()
            assert outcome == {"status": "quota", "kind": "artist_activation"}

            count = first.scalar(
                select(func.count(UsageLedger.id)).where(
                    UsageLedger.user_id == user_id,
                    UsageLedger.kind == "artist_activation",
                )
            )
            assert count == 1
        finally:
            first.close()
    finally:
        engine.dispose()
