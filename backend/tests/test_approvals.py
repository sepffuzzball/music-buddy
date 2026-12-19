"""Tests for the artist activation and approval service (USR-04, USR-05)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from musicbuddy.api import library
from musicbuddy.core import approvals, quota
from musicbuddy.core.quota import GIB, QuotaExceeded
from musicbuddy.db.models import User
from musicbuddy.db.music import Artist, Job, UsageLedger
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.jobs.registry import PRIORITY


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
    needs_approval: bool = False,
    quota_artists_week: int | None = None,
    quota_gb_week: int | None = None,
) -> User:
    user = User(
        name=f"User-{role}",
        role=role,
        theme="system",
        auth_source="bootstrap",
        disabled=False,
        needs_approval=needs_approval,
        quota_artists_week=quota_artists_week,
        quota_gb_week=quota_gb_week,
    )
    db.add(user)
    db.commit()
    return user


def _make_artist(
    db: Session,
    *,
    tidal_id: str,
    monitored: bool = False,
    extra: dict[str, Any] | None = None,
) -> Artist:
    artist = Artist(
        name=f"Artist {tidal_id}",
        tidal_id=tidal_id,
        monitored=monitored,
        policy="all",
        extra=extra if extra is not None else {},
    )
    db.add(artist)
    db.commit()
    return artist


def test_request_activation_member_needs_approval_reuses_pending_job(db: Session) -> None:
    member = _make_user(db, needs_approval=True, quota_artists_week=0)
    member_id = int(member.id)
    artist = _make_artist(db, tidal_id="1001")
    artist_id = int(artist.id)

    status, first_id = approvals.request_activation(db, member, artist)
    db.commit()
    assert (status, first_id) == ("pending_approval", first_id)
    assert status == "pending_approval"
    assert artist.monitored is False
    assert artist.extra == {}

    job = db.get(Job, first_id)
    assert job is not None
    assert job.kind == "monitor_artist"
    assert job.status == "pending_approval"
    assert job.user_id == member_id
    assert job.payload == {"artist_id": artist_id}
    assert job.priority == PRIORITY["manual"]
    assert quota.used(db, member_id, "artist_activation") == 0

    status_again, second_id = approvals.request_activation(db, member, artist)
    db.commit()
    assert (status_again, second_id) == ("pending_approval", first_id)
    jobs = db.scalars(select(Job).where(Job.kind == "monitor_artist")).all()
    assert [int(job.id) for job in jobs] == [first_id]


def test_request_activation_member_already_monitored_no_change_or_quota(db: Session) -> None:
    member = _make_user(db, needs_approval=True, quota_artists_week=0)
    member_id = int(member.id)
    artist = _make_artist(db, tidal_id="1002", monitored=True, extra={"monitored_at": "keep"})
    artist_id = int(artist.id)

    status, identifier = approvals.request_activation(db, member, artist)
    db.commit()
    assert (status, identifier) == ("monitored", artist_id)
    assert artist.monitored is True
    assert artist.extra == {"monitored_at": "keep"}
    assert quota.used(db, member_id, "artist_activation") == 0
    assert db.scalars(select(Job)).all() == []


def test_request_activation_direct_quota_sync_and_admin_exemption(db: Session) -> None:
    member = _make_user(db, quota_artists_week=1)
    member_id = int(member.id)
    artist = _make_artist(db, tidal_id="1003")
    artist_id = int(artist.id)

    status, identifier = approvals.request_activation(db, member, artist)
    db.commit()
    assert (status, identifier) == ("monitored", artist_id)
    assert artist.monitored is True
    assert isinstance(artist.extra.get("monitored_at"), str)
    assert quota.used(db, member_id, "artist_activation") == 1
    sync = db.scalar(
        select(Job).where(
            Job.kind == "discography_sync",
            Job.payload == {"artist_id": artist_id},
        )
    )
    assert sync is not None
    assert sync.status == "queued"
    assert sync.user_id == member_id
    assert sync.priority == PRIORITY["backfill"]

    second = _make_artist(db, tidal_id="1004")
    with pytest.raises(QuotaExceeded):
        approvals.request_activation(db, member, second)
    db.rollback()

    admin = _make_user(db, role="admin", quota_artists_week=0)
    admin_id = int(admin.id)
    third = _make_artist(db, tidal_id="1005")
    third_id = int(third.id)
    admin_status, admin_identifier = approvals.request_activation(db, admin, third)
    db.commit()
    assert (admin_status, admin_identifier) == ("monitored", third_id)
    assert third.monitored is True
    assert db.scalars(select(UsageLedger).where(UsageLedger.user_id == admin_id)).all() == []


def test_approve_monitor_charges_requester_and_reject_is_terminal(db: Session) -> None:
    admin = _make_user(db, role="admin")
    member = _make_user(db, quota_artists_week=1)
    member_id = int(member.id)
    artist = _make_artist(db, tidal_id="1006")
    artist_id = int(artist.id)
    job = Job(
        kind="monitor_artist",
        user_id=member_id,
        status="pending_approval",
        priority=0,
        payload={"artist_id": artist_id},
        progress=0,
    )
    db.add(job)
    db.commit()
    job_id = int(job.id)

    approvals.approve(db, admin, job)
    db.commit()
    stored_job = db.get(Job, job_id)
    assert stored_job is not None
    assert stored_job.status == "done"
    assert stored_job.progress == 100
    assert stored_job.finished_at is not None
    stored_artist = db.get(Artist, artist_id)
    assert stored_artist is not None
    assert stored_artist.monitored is True
    assert isinstance(stored_artist.extra.get("monitored_at"), str)
    assert quota.used(db, member_id, "artist_activation") == 1
    sync = db.scalar(
        select(Job).where(
            Job.kind == "discography_sync",
            Job.payload == {"artist_id": artist_id},
        )
    )
    assert sync is not None
    assert sync.user_id == member_id
    assert sync.status == "queued"
    assert sync.priority == PRIORITY["backfill"]

    second = _make_artist(db, tidal_id="1007")
    second_id = int(second.id)
    blocked_job = Job(
        kind="monitor_artist",
        user_id=member_id,
        status="pending_approval",
        priority=0,
        payload={"artist_id": second_id},
        progress=0,
    )
    db.add(blocked_job)
    db.commit()
    blocked_job_id = int(blocked_job.id)
    with pytest.raises(QuotaExceeded):
        approvals.approve(db, admin, blocked_job)
    db.rollback()
    stored_blocked = db.get(Job, blocked_job_id)
    assert stored_blocked is not None
    assert stored_blocked.status == "pending_approval"
    stored_second = db.get(Artist, second_id)
    assert stored_second is not None
    assert stored_second.monitored is False

    reject_job = Job(
        kind="download",
        user_id=member_id,
        status="pending_approval",
        priority=0,
        payload={"tidal_id": "1"},
        progress=0,
    )
    db.add(reject_job)
    db.commit()
    reject_id = int(reject_job.id)
    approvals.reject(db, admin, reject_job)
    db.commit()
    stored_reject = db.get(Job, reject_id)
    assert stored_reject is not None
    assert stored_reject.status == "rejected"
    assert stored_reject.finished_at is not None


def test_approve_already_monitored_marks_done_without_charge_or_sync(db: Session) -> None:
    admin = _make_user(db, role="admin")
    member = _make_user(db, quota_artists_week=1)
    member_id = int(member.id)
    artist = _make_artist(
        db, tidal_id="1008", monitored=True, extra={"monitored_at": "keep"}
    )
    artist_id = int(artist.id)
    job = Job(
        kind="monitor_artist",
        user_id=member_id,
        status="pending_approval",
        priority=0,
        payload={"artist_id": artist_id},
        progress=0,
    )
    db.add(job)
    db.commit()
    job_id = int(job.id)

    approvals.approve(db, admin, job)
    db.commit()
    stored_job = db.get(Job, job_id)
    assert stored_job is not None
    assert stored_job.status == "done"
    assert stored_job.progress == 100
    assert quota.used(db, member_id, "artist_activation") == 0
    assert (
        db.scalars(select(Job).where(Job.kind == "discography_sync")).all() == []
    )
    stored_artist = db.get(Artist, artist_id)
    assert stored_artist is not None
    assert stored_artist.monitored is True
    assert stored_artist.extra == {"monitored_at": "keep"}


def test_concurrent_approvals_same_artist_charge_once(database_url: str) -> None:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as setup:
            admin = _make_user(setup, role="admin")
            member = _make_user(setup, quota_artists_week=5)
            artist = _make_artist(setup, tidal_id="1009")
            admin_id = int(admin.id)
            member_id = int(member.id)
            artist_id = int(artist.id)
            job_ids: list[int] = []
            for _ in range(2):
                job = Job(
                    kind="monitor_artist",
                    user_id=member_id,
                    status="pending_approval",
                    priority=0,
                    payload={"artist_id": artist_id},
                    progress=0,
                )
                setup.add(job)
                setup.flush()
                job_ids.append(int(job.id))
            setup.commit()

        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def approve_one(job_id: int) -> None:
            with factory() as session:
                admin_row = session.get(User, admin_id)
                job_row = session.get(Job, job_id)
                assert admin_row is not None
                assert job_row is not None
                barrier.wait(timeout=5)
                try:
                    approvals.approve(session, admin_row, job_row)
                    session.commit()
                except BaseException as exc:  # noqa: BLE001
                    session.rollback()
                    errors.append(exc)

        threads = [
            threading.Thread(target=approve_one, args=(job_id,))
            for job_id in job_ids
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        with factory() as check:
            ledger_count = check.scalar(
                select(func.count(UsageLedger.id)).where(
                    UsageLedger.user_id == member_id,
                    UsageLedger.kind == "artist_activation",
                )
            )
            assert ledger_count == 1
            sync_count = check.scalar(
                select(func.count(Job.id)).where(
                    Job.kind == "discography_sync",
                    Job.payload == {"artist_id": artist_id},
                )
            )
            assert sync_count == 1
            statuses = check.scalars(
                select(Job.status).where(Job.id.in_(job_ids))
            ).all()
            assert sorted(statuses) == ["done", "done"]
            stored_artist = check.get(Artist, artist_id)
            assert stored_artist is not None
            assert stored_artist.monitored is True
    finally:
        engine.dispose()


def test_approve_download_checks_quota(db: Session) -> None:
    admin = _make_user(db, role="admin")
    member = _make_user(db, quota_gb_week=1)
    member_id = int(member.id)
    db.add(
        UsageLedger(
            user_id=member_id,
            kind="download_bytes",
            amount=GIB,
        )
    )
    job = Job(
        kind="download",
        user_id=member_id,
        status="pending_approval",
        priority=0,
        payload={"tidal_id": "2"},
        progress=0,
    )
    db.add(job)
    db.commit()
    job_id = int(job.id)

    with pytest.raises(QuotaExceeded):
        approvals.approve(db, admin, job)
    db.rollback()
    stored = db.get(Job, job_id)
    assert stored is not None
    assert stored.status == "pending_approval"

    unlimited = _make_user(db)
    unlimited_id = int(unlimited.id)
    allowed_job = Job(
        kind="download",
        user_id=unlimited_id,
        status="pending_approval",
        priority=0,
        payload={"tidal_id": "3"},
        progress=0,
    )
    db.add(allowed_job)
    db.commit()
    allowed_job_id = int(allowed_job.id)
    approvals.approve(db, admin, allowed_job)
    db.commit()
    queued = db.get(Job, allowed_job_id)
    assert queued is not None
    assert queued.status == "queued"
    assert queued.finished_at is None
    assert queued.error is None
    assert queued.claim_token is None

def test_approve_and_reject_recheck_pending_state_under_lock(db: Session) -> None:
    admin = _make_user(db, role="admin")
    member = _make_user(db)
    member_id = int(member.id)
    job = Job(
        kind="download",
        user_id=member_id,
        status="done",
        priority=0,
        payload={"tidal_id": "20"},
        progress=100,
    )
    db.add(job)
    db.commit()
    with pytest.raises(approvals.NotPendingApproval):
        approvals.approve(db, admin, job)
    with pytest.raises(approvals.NotPendingApproval):
        approvals.reject(db, admin, job)


def test_concurrent_approve_and_member_retry_does_not_deadlock(
    database_url: str,
) -> None:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as setup:
            admin = _make_user(setup, role="admin")
            member = _make_user(setup)
            admin_id = int(admin.id)
            member_id = int(member.id)
            approval_job = Job(
                kind="download",
                user_id=member_id,
                status="pending_approval",
                priority=0,
                payload={"tidal_id": "21"},
                progress=0,
            )
            retry_job = Job(
                kind="download",
                user_id=member_id,
                status="failed",
                priority=0,
                payload={"tidal_id": "22"},
                progress=0,
                error="boom",
            )
            setup.add_all([approval_job, retry_job])
            setup.commit()
            approval_job_id = int(approval_job.id)
            retry_job_id = int(retry_job.id)

        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def run_approve() -> None:
            with factory() as session:
                admin_row = session.get(User, admin_id)
                job_row = session.get(Job, approval_job_id)
                assert admin_row is not None
                assert job_row is not None
                barrier.wait(timeout=5)
                try:
                    approvals.approve(session, admin_row, job_row)
                    session.commit()
                except BaseException as exc:  # noqa: BLE001
                    session.rollback()
                    errors.append(exc)

        def run_retry() -> None:
            with factory() as session:
                member_row = session.get(User, member_id)
                assert member_row is not None
                request = SimpleNamespace(
                    app=SimpleNamespace(
                        state=SimpleNamespace(
                            settings=SimpleNamespace(downloads_enabled=True)
                        )
                    )
                )
                barrier.wait(timeout=5)
                try:
                    library.change_job_state(
                        retry_job_id, "retry", request, session, member_row
                    )
                    session.commit()
                except BaseException as exc:  # noqa: BLE001
                    session.rollback()
                    errors.append(exc)

        threads = [
            threading.Thread(target=run_approve),
            threading.Thread(target=run_retry),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        with factory() as check:
            approval_row = check.get(Job, approval_job_id)
            retry_row = check.get(Job, retry_job_id)
            assert approval_row is not None
            assert retry_row is not None
            assert approval_row.status == "queued"
            assert retry_row.status == "queued"
    finally:
        engine.dispose()
