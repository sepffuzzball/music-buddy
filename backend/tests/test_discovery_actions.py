"""Discovery feed actions, auto-add and promotion tests (DIS-06, DIS-07, RATE-06)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from musicbuddy.core import settings_store
from musicbuddy.core.config import Settings
from musicbuddy.core.security import utcnow
from musicbuddy.db.discovery import (
    DiscoveryAutoAdd,
    DiscoveryFeedback,
    DiscoveryPrefs,
    Recommendation,
)
from musicbuddy.db.listening import Listen
from musicbuddy.db.models import User
from musicbuddy.db.music import Artist, Job, Notification
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.discovery import actions
from musicbuddy.discovery.fake import FakeCatalog, FakeSimilarSource
from musicbuddy.discovery.scoring import artist_key
from musicbuddy.discovery.sources import DiscoveryProviders, SimilarArtist
from musicbuddy.jobs import discovery as discovery_job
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


def add_user(
    db: Session,
    name: str = "Member",
    *,
    role: str = "member",
    needs_approval: bool = False,
    quota_gb_week: int | None = None,
) -> User:
    user = User(
        name=name,
        role=role,
        theme="system",
        auth_source="bootstrap",
        username=name.lower().replace(" ", "-"),
        needs_approval=needs_approval,
        quota_gb_week=quota_gb_week,
    )
    db.add(user)
    db.flush()
    return user


def make_rec(
    name: str,
    mbid: str | None = None,
    tidal_id: str | None = None,
) -> Recommendation:
    return Recommendation(
        user_id=None,
        artist_key=artist_key(mbid, tidal_id, name),
        name=name,
        artist_mbid=mbid,
        tidal_id=tidal_id,
        score=70,
        raw_score=1.0,
    )


def add_listen(
    db: Session,
    *,
    user: User,
    artist_name: str,
    listened_at: datetime | None = None,
    artist_mbids: list[str] | None = None,
    artist_id: int | None = None,
) -> Listen:
    listen = Listen(
        user_id=user.id,
        listened_at=listened_at or utcnow(),
        source="plex_webhook",
        client="plexamp",
        artist_name=artist_name,
        track_name="Track",
        artist_mbids=artist_mbids or [],
        artist_id=artist_id,
    )
    db.add(listen)
    db.flush()
    return listen


def make_job(
    db: Session,
    *,
    kind: str = "discovery_refresh",
    payload: dict[str, Any] | None = None,
    claim_token: str | None = "token-1",
) -> Job:
    job = Job(
        kind=kind,
        user_id=None,
        status="running",
        priority=PRIORITY["discovery"],
        payload=payload or {},
        progress=0,
        attempts=1,
        claim_token=claim_token,
    )
    db.add(job)
    db.commit()
    return job


def test_add_and_monitor_creates_artist_and_discography_sync(
    db: Session, settings: Settings
) -> None:
    user = add_user(db)
    providers = DiscoveryProviders(
        catalog=FakeCatalog(artists={"mbid:artist-1": "t-1"})
    )
    rec = make_rec("New Artist", mbid="artist-1")

    outcome = actions.add_and_monitor(db, settings, user, rec, providers)
    db.commit()

    assert outcome["status"] == "monitoring"
    artist = db.get(Artist, outcome["artist_id"])
    assert artist is not None
    assert artist.name == "New Artist"
    assert artist.mbid == "artist-1"
    assert artist.tidal_id == "t-1"
    assert artist.owner_id == user.id
    assert artist.monitored is True
    sync = db.scalar(
        select(Job).where(
            Job.kind == "discography_sync",
            Job.payload == {"artist_id": artist.id},
        )
    )
    assert sync is not None
    assert sync.user_id == user.id
    assert sync.status == "queued"

    again = actions.add_and_monitor(
        db, settings, user, make_rec("NEW ARTIST!", tidal_id="t-1"), providers
    )
    db.commit()
    assert again["artist_id"] == artist.id
    assert db.scalars(select(Artist).where(Artist.tidal_id == "t-1")).all() == [artist]


def test_add_and_monitor_pending_approval_when_needs_approval(
    db: Session, settings: Settings
) -> None:
    user = add_user(db, "Approval Member", needs_approval=True)
    providers = DiscoveryProviders()
    rec = make_rec("Pending Artist", tidal_id="t-pending")

    outcome = actions.add_and_monitor(db, settings, user, rec, providers)
    db.commit()

    assert outcome["status"] == "pending_approval"
    artist = db.get(Artist, outcome["artist_id"])
    assert artist is not None
    assert artist.monitored is False
    assert artist.owner_id == user.id
    pending = db.scalar(
        select(Job).where(
            Job.kind == "monitor_artist",
            Job.status == "pending_approval",
        )
    )
    assert pending is not None
    assert pending.user_id == user.id
    assert pending.payload == {"artist_id": artist.id}


def test_grab_album_picks_top_popularity_and_priority(
    db: Session, settings: Settings
) -> None:
    user = add_user(db)
    providers = DiscoveryProviders(
        catalog=FakeCatalog(
            albums={
                "t-grab": [
                    {"tidal_id": "alb-low", "title": "Low", "popularity": 5},
                    {"tidal_id": "alb-high", "title": "High", "popularity": 95},
                    {"tidal_id": "alb-mid", "title": "Mid", "popularity": 40},
                ],
                "t-auto": [
                    {"tidal_id": "alb-auto", "title": "Auto", "popularity": 12}
                ],
            }
        )
    )

    manual = actions.grab_album(
        db, settings, user, make_rec("Grab Artist", tidal_id="t-grab"), providers
    )
    auto = actions.grab_album(
        db,
        settings,
        user,
        make_rec("Auto Artist", tidal_id="t-auto"),
        providers,
        auto=True,
    )
    db.commit()

    assert manual["status"] == "queued"
    manual_job = db.get(Job, manual["job_id"])
    assert manual_job is not None
    assert manual_job.kind == "download"
    assert manual_job.user_id == user.id
    assert manual_job.payload == {"tidal_id": "alb-high"}
    assert manual_job.priority == PRIORITY["manual"]
    assert manual_job.status == "queued"
    grab_artist = db.get(Artist, manual["artist_id"])
    assert grab_artist is not None
    assert grab_artist.monitored is False
    assert grab_artist.owner_id == user.id

    assert auto["status"] == "queued"
    auto_job = db.get(Job, auto["job_id"])
    assert auto_job is not None
    assert auto_job.payload == {"tidal_id": "alb-auto"}
    assert auto_job.priority == PRIORITY["discovery"]

    deduped = actions.grab_album(
        db,
        settings,
        user,
        make_rec("Auto Artist", tidal_id="t-auto"),
        providers,
        auto=True,
    )
    assert deduped["job_id"] == auto["job_id"]
    assert (
        len(
            db.scalars(
                select(Job).where(
                    Job.kind == "download",
                    Job.payload == {"tidal_id": "alb-auto"},
                )
            ).all()
        )
        == 1
    )


def test_grab_album_pending_approval_and_no_album(
    db: Session, settings: Settings
) -> None:
    pending_user = add_user(db, "Pending Grab", needs_approval=True)
    providers = DiscoveryProviders(
        catalog=FakeCatalog(
            albums={
                "t-approval": [
                    {"tidal_id": "alb-approval", "title": "A", "popularity": 1}
                ]
            }
        )
    )
    pending = actions.grab_album(
        db,
        settings,
        pending_user,
        make_rec("Approval Artist", tidal_id="t-approval"),
        providers,
    )
    db.commit()
    assert pending["status"] == "pending_approval"
    pending_job = db.get(Job, pending["job_id"])
    assert pending_job is not None
    assert pending_job.status == "pending_approval"

    repeat = actions.grab_album(
        db,
        settings,
        pending_user,
        make_rec("Approval Artist", tidal_id="t-approval"),
        providers,
    )
    db.commit()
    assert repeat["status"] == "pending_approval"
    assert repeat["job_id"] == pending["job_id"]
    assert (
        len(
            db.scalars(
                select(Job).where(
                    Job.kind == "download",
                    Job.user_id == pending_user.id,
                    Job.payload == {"tidal_id": "alb-approval"},
                )
            ).all()
        )
        == 1
    )
    notes = db.scalars(
        select(Notification).where(
            Notification.kind == "approval",
            Notification.dedupe_key == f"job:{pending['job_id']}:approval",
        )
    ).all()
    assert len(notes) == 1

    user = add_user(db, "No Album User")
    missing = actions.grab_album(
        db, settings, user, make_rec("Missing Artist", tidal_id="t-missing"), providers
    )
    db.commit()
    assert missing["status"] == "no_album"
    assert missing["job_id"] is None
    assert db.get(Artist, missing["artist_id"]) is not None
    assert (
        db.scalars(
            select(Job).where(
                Job.kind == "download",
                Job.user_id == user.id,
            )
        ).all()
        == []
    )


def test_grab_album_reuses_existing_queued_manual_job(
    db: Session, settings: Settings
) -> None:
    user = add_user(db, "Queued Grab", needs_approval=True)
    existing = Job(
        kind="download",
        user_id=user.id,
        status="queued",
        priority=PRIORITY["manual"],
        payload={"tidal_id": "alb-queued"},
        progress=0,
        attempts=0,
        next_run=utcnow(),
    )
    db.add(existing)
    db.commit()
    existing_id = int(existing.id)
    providers = DiscoveryProviders(
        catalog=FakeCatalog(
            albums={
                "t-queued": [
                    {"tidal_id": "alb-queued", "title": "Q", "popularity": 1}
                ]
            }
        )
    )

    outcome = actions.grab_album(
        db,
        settings,
        user,
        make_rec("Queued Artist", tidal_id="t-queued"),
        providers,
    )
    db.commit()

    assert outcome["status"] == "queued"
    assert outcome["job_id"] == existing_id
    stored = db.get(Job, existing_id)
    assert stored is not None
    assert stored.status == "queued"
    assert stored.priority == PRIORITY["manual"]
    assert stored.user_id == user.id
    assertion_jobs = db.scalars(
        select(Job).where(
            Job.kind == "download",
            Job.user_id == user.id,
            Job.payload == {"tidal_id": "alb-queued"},
        )
    ).all()
    assert [job.id for job in assertion_jobs] == [existing_id]


def test_grab_album_reports_running_job_as_queued(
    db: Session, settings: Settings
) -> None:
    user = add_user(db, "Running Grab")
    existing = Job(
        kind="download",
        user_id=user.id,
        status="running",
        priority=PRIORITY["manual"],
        payload={"tidal_id": "alb-running"},
        progress=10,
        attempts=1,
        next_run=utcnow(),
    )
    db.add(existing)
    db.commit()
    existing_id = int(existing.id)
    providers = DiscoveryProviders(
        catalog=FakeCatalog(
            albums={
                "t-running": [
                    {"tidal_id": "alb-running", "title": "R", "popularity": 1}
                ]
            }
        )
    )

    outcome = actions.grab_album(
        db,
        settings,
        user,
        make_rec("Running Artist", tidal_id="t-running"),
        providers,
    )
    db.commit()

    assert outcome["status"] == "queued"
    assert outcome["job_id"] == existing_id
    stored = db.get(Job, existing_id)
    assert stored is not None
    assert stored.status == "running"


def test_artist_homonym_with_different_mbid_is_not_reused(
    db: Session, settings: Settings
) -> None:
    user = add_user(db, "Homonym User")
    existing = Artist(
        name="Shared Name",
        mbid="old-mbid",
        tidal_id="old-tidal",
        monitored=False,
        owner_id=user.id,
        extra={},
    )
    db.add(existing)
    db.commit()
    existing_id = int(existing.id)
    providers = DiscoveryProviders()

    outcome = actions.add_and_monitor(
        db,
        settings,
        user,
        make_rec("Shared Name", mbid="new-mbid", tidal_id="new-tidal"),
        providers,
    )
    db.commit()

    assert outcome["artist_id"] != existing_id
    created = db.get(Artist, outcome["artist_id"])
    assert created is not None
    assert created.mbid == "new-mbid"
    assert created.tidal_id == "new-tidal"


def test_artist_exact_mbid_wins_over_earlier_name_match(
    db: Session, settings: Settings
) -> None:
    user = add_user(db, "Mbid User")
    by_name = Artist(
        name="Shared Name",
        monitored=False,
        owner_id=user.id,
        extra={},
    )
    by_mbid = Artist(
        name="Other Name",
        mbid="target-mbid",
        monitored=False,
        owner_id=user.id,
        extra={},
    )
    db.add_all([by_name, by_mbid])
    db.commit()
    by_name_id = int(by_name.id)
    by_mbid_id = int(by_mbid.id)
    providers = DiscoveryProviders(
        catalog=FakeCatalog(artists={"mbid:target-mbid": "target-tidal"})
    )

    outcome = actions.add_and_monitor(
        db, settings, user, make_rec("Shared Name", mbid="target-mbid"), providers
    )
    db.commit()

    assert outcome["artist_id"] == by_mbid_id
    matched = db.get(Artist, by_mbid_id)
    assert matched is not None
    assert matched.tidal_id == "target-tidal"
    earlier = db.get(Artist, by_name_id)
    assert earlier is not None
    assert earlier.tidal_id is None


def test_artist_identity_conflict_raises_before_activation_or_enqueue(
    db: Session, settings: Settings
) -> None:
    user = add_user(db, "Conflict User")
    mbid_row = Artist(
        name="MBID Row",
        mbid="conflict-mbid",
        tidal_id=None,
        monitored=False,
        owner_id=user.id,
        extra={},
    )
    tidal_row = Artist(
        name="Tidal Row",
        tidal_id="conflict-tidal",
        mbid=None,
        monitored=False,
        owner_id=user.id,
        extra={},
    )
    db.add_all([mbid_row, tidal_row])
    db.commit()
    mbid_row_id = int(mbid_row.id)
    tidal_row_id = int(tidal_row.id)
    rec = make_rec(
        "MBID Row", mbid="conflict-mbid", tidal_id="conflict-tidal"
    )

    with pytest.raises(actions.ArtistIdentityConflict) as add_error:
        actions.add_and_monitor(db, settings, user, rec, DiscoveryProviders())
    assert add_error.value.artist_ids == (mbid_row_id, tidal_row_id)
    assert db.scalars(select(Job)).all() == []
    db.refresh(mbid_row)
    db.refresh(tidal_row)
    assert mbid_row.monitored is False
    assert mbid_row.tidal_id is None
    assert tidal_row.monitored is False
    assert tidal_row.mbid is None

    with pytest.raises(actions.ArtistIdentityConflict) as grab_error:
        actions.grab_album(db, settings, user, rec, DiscoveryProviders())
    assert grab_error.value.artist_ids == (mbid_row_id, tidal_row_id)
    assert db.scalars(select(Job)).all() == []
    assert db.scalars(select(Artist)).all() == [mbid_row, tidal_row]


def test_artist_concurrent_create_yields_one_artist(
    settings: Settings, database_url: str
) -> None:
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    try:
        with factory() as setup:
            first_user = add_user(setup, "Concurrent One")
            second_user = add_user(setup, "Concurrent Two")
            setup.commit()
            user_ids = (int(first_user.id), int(second_user.id))
        barrier = threading.Barrier(2)
        artist_ids: list[int] = []
        errors: list[BaseException] = []
        results_lock = threading.Lock()
        providers = DiscoveryProviders()

        def worker(user_id: int) -> None:
            try:
                with factory() as session:
                    user = session.get(User, user_id)
                    assert user is not None
                    barrier.wait(timeout=5)
                    outcome = actions.add_and_monitor(
                        session,
                        settings,
                        user,
                        make_rec("Concurrent Artist", mbid="concurrent-mbid"),
                        providers,
                    )
                    session.commit()
                    with results_lock:
                        artist_ids.append(int(outcome["artist_id"]))
            except BaseException as exc:  # noqa: BLE001
                with results_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(uid,)) for uid in user_ids]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        assert len(artist_ids) == 2
        assert artist_ids[0] == artist_ids[1]
        with factory() as check:
            count = check.scalar(
                select(func.count(Artist.id)).where(Artist.mbid == "concurrent-mbid")
            )
            assert count == 1
    finally:
        engine.dispose()


def test_artist_concurrent_mbid_name_and_name_only_yield_one_artist(
    settings: Settings, database_url: str
) -> None:
    engine = create_engine_from_url(database_url)
    factory = make_session_factory(engine)
    try:
        with factory() as setup:
            first_user = add_user(setup, "Shared Mbid User")
            second_user = add_user(setup, "Shared Name User")
            setup.commit()
            user_ids = (int(first_user.id), int(second_user.id))
        barrier = threading.Barrier(2)
        artist_ids: list[int] = []
        errors: list[BaseException] = []
        results_lock = threading.Lock()
        providers = DiscoveryProviders()

        def worker(user_id: int, with_mbid: bool) -> None:
            try:
                with factory() as session:
                    user = session.get(User, user_id)
                    assert user is not None
                    rec = (
                        make_rec("Shared Concurrent Artist", mbid="shared-mbid")
                        if with_mbid
                        else make_rec("shared concurrent artist!")
                    )
                    barrier.wait(timeout=5)
                    outcome = actions.add_and_monitor(
                        session, settings, user, rec, providers
                    )
                    session.commit()
                    with results_lock:
                        artist_ids.append(int(outcome["artist_id"]))
            except BaseException as exc:  # noqa: BLE001
                with results_lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(user_ids[0], True)),
            threading.Thread(target=worker, args=(user_ids[1], False)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        assert len(artist_ids) == 2
        assert artist_ids[0] == artist_ids[1]
        with factory() as check:
            artists = check.scalars(select(Artist)).all()
            assert len(artists) == 1
            assert artists[0].mbid == "shared-mbid"
    finally:
        engine.dispose()


def test_dismiss_snooze_and_undo_feedback(db: Session) -> None:
    user = add_user(db)
    settings_store.update(db, {"discovery": {"snooze_days": 5}})
    rec = make_rec("Feedback Artist", mbid="feedback-1")

    actions.dismiss(db, user, rec)
    db.flush()
    row = db.scalar(
        select(DiscoveryFeedback).where(
            DiscoveryFeedback.user_id == user.id,
            DiscoveryFeedback.artist_key == rec.artist_key,
        )
    )
    assert row is not None
    assert row.kind == "dismissed"
    assert row.until is None
    assert row.name == "Feedback Artist"

    before = utcnow()
    actions.snooze(db, user, rec)
    db.commit()
    row = db.get(DiscoveryFeedback, row.id)
    assert row is not None
    assert row.kind == "snoozed"
    assert row.until is not None
    assert before + timedelta(days=4, hours=23) < row.until
    assert row.until < utcnow() + timedelta(days=5, minutes=1)
    assert (
        db.scalars(
            select(DiscoveryFeedback).where(DiscoveryFeedback.user_id == user.id)
        ).all()
        == [row]
    )

    actions.undo_feedback(db, user, rec.artist_key)
    db.commit()
    assert (
        db.scalars(
            select(DiscoveryFeedback).where(DiscoveryFeedback.user_id == user.id)
        ).all()
        == []
    )


def test_auto_add_respects_min_score_weekly_cap_and_discovery_priority(
    db: Session,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    now = utcnow()
    db.add(
        DiscoveryPrefs(
            user_id=user.id,
            auto_add=True,
            min_score=58,
            weekly_cap=3,
        )
    )
    # One recent auto-add counts toward the rolling 7-day cap; the old one does not.
    db.add_all(
        [
            DiscoveryAutoAdd(
                user_id=user.id,
                artist_key="mbid:prior-recent",
                created_at=now - timedelta(days=2),
            ),
            DiscoveryAutoAdd(
                user_id=user.id,
                artist_key="mbid:prior-old",
                created_at=now - timedelta(days=8),
            ),
        ]
    )
    add_listen(
        db,
        user=user,
        artist_name="Auto Seed",
        listened_at=now,
        artist_mbids=["auto-seed"],
    )
    db.commit()

    candidates = [
        SimilarArtist("Pick A", "auto-a", "t-a", 1.0, "listenbrainz"),
        SimilarArtist("Pick B", "auto-b", "t-b", 0.9, "listenbrainz"),
        SimilarArtist("Pick C", "auto-c", "t-c", 0.8, "listenbrainz"),
        SimilarArtist("Pick D", "auto-d", "t-d", 0.5, "listenbrainz"),
    ]
    providers = DiscoveryProviders(
        similar=[
            FakeSimilarSource("listenbrainz", {"mbid:auto-seed": candidates})
        ],
        catalog=FakeCatalog(
            albums={
                "t-a": [{"tidal_id": "album-a", "title": "A", "popularity": 1}],
                "t-b": [{"tidal_id": "album-b", "title": "B", "popularity": 1}],
                "t-c": [{"tidal_id": "album-c", "title": "C", "popularity": 1}],
                "t-d": [{"tidal_id": "album-d", "title": "D", "popularity": 1}],
            }
        ),
    )
    monkeypatch.setattr(
        discovery_job, "_providers_for", lambda db_arg, settings_arg: providers
    )
    job = make_job(
        db, payload={"scope": "user", "user_id": int(user.id)}
    )
    before = utcnow()

    discovery_job.handle(db, job, settings)

    rows = db.scalars(
        select(DiscoveryAutoAdd)
        .where(DiscoveryAutoAdd.user_id == user.id)
        .order_by(DiscoveryAutoAdd.id)
    ).all()
    new_rows = [row for row in rows if row.artist_key.startswith("mbid:auto-")]
    assert [row.artist_key for row in new_rows] == ["mbid:auto-a", "mbid:auto-b"]
    assert all(row.created_at >= before for row in new_rows)
    assert all(row.album_job_id is not None for row in new_rows)
    assert all(row.artist_id is not None for row in new_rows)

    jobs = db.scalars(
        select(Job)
        .where(Job.kind == "download", Job.user_id == user.id)
        .order_by(Job.id)
    ).all()
    assert len(jobs) == 2
    assert {job.payload["tidal_id"] for job in jobs} == {"album-a", "album-b"}
    assert all(job.priority == PRIORITY["discovery"] for job in jobs)
    assert all(job.status == "queued" for job in jobs)


def test_promotion_after_promote_plays(
    db: Session,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    settings_store.update(db, {"discovery": {"promote_plays": 3}})
    now = utcnow()
    promoted = Artist(
        name="Promoted Artist",
        mbid="promo-mbid",
        tidal_id="t-promo",
        monitored=False,
        owner_id=user.id,
        extra={},
    )
    unpromoted = Artist(
        name="Unpromoted Artist",
        mbid="promo-other",
        tidal_id="t-other",
        monitored=False,
        owner_id=user.id,
        extra={},
    )
    db.add_all([promoted, unpromoted])
    db.flush()
    created_at = now - timedelta(days=2)
    db.add_all(
        [
            DiscoveryAutoAdd(
                user_id=user.id,
                artist_id=promoted.id,
                artist_key="mbid:promo-mbid",
                created_at=created_at,
            ),
            DiscoveryAutoAdd(
                user_id=user.id,
                artist_id=unpromoted.id,
                artist_key="mbid:promo-other",
                created_at=created_at,
            ),
        ]
    )
    for _ in range(3):
        add_listen(
            db,
            user=user,
            artist_name="Promoted Artist",
            listened_at=now - timedelta(days=1),
            artist_mbids=["promo-mbid"],
            artist_id=promoted.id,
        )
    for _ in range(2):
        add_listen(
            db,
            user=user,
            artist_name="Unpromoted Artist",
            listened_at=now - timedelta(days=1),
            artist_mbids=["promo-other"],
            artist_id=unpromoted.id,
        )
    db.commit()

    providers = DiscoveryProviders(
        similar=[FakeSimilarSource("listenbrainz", {})]
    )
    monkeypatch.setattr(
        discovery_job, "_providers_for", lambda db_arg, settings_arg: providers
    )
    job = make_job(db, payload={"scope": "user", "user_id": int(user.id)})

    discovery_job.handle(db, job, settings)

    db.refresh(promoted)
    db.refresh(unpromoted)
    entries = {
        row.artist_key: row
        for row in db.scalars(
            select(DiscoveryAutoAdd).where(DiscoveryAutoAdd.user_id == user.id)
        ).all()
    }
    assert promoted.monitored is True
    assert entries["mbid:promo-mbid"].promoted_at is not None
    assert unpromoted.monitored is False
    assert entries["mbid:promo-other"].promoted_at is None
    sync = db.scalar(
        select(Job).where(
            Job.kind == "discography_sync",
            Job.payload == {"artist_id": promoted.id},
        )
    )
    assert sync is not None
    assert sync.status == "queued"
