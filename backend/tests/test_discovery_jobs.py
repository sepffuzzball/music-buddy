"""Discovery refresh job fencing, outage and concurrency tests (DIS-07..09, USR-04)."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from tidalapi.exceptions import TooManyRequests

from musicbuddy.core import settings_store
from musicbuddy.core.config import Settings
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.core.settings_store import AppSettings
from musicbuddy.db.discovery import (
    DiscoveryAutoAdd,
    DiscoveryPrefs,
    Recommendation,
)
from musicbuddy.db.listening import Listen
from musicbuddy.db.models import User
from musicbuddy.db.music import Artist, Job
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.discovery.fake import FakeCatalog, FakeSimilarSource
from musicbuddy.discovery.sources import (
    DiscoveryProviders,
    SeedArtist,
    SimilarArtist,
)
from musicbuddy.jobs import control
from musicbuddy.jobs import discovery as discovery_job
from musicbuddy.jobs.registry import PRIORITY

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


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
) -> User:
    user = User(
        name=name,
        role=role,
        theme="system",
        auth_source="bootstrap",
        username=name.lower().replace(" ", "-"),
    )
    db.add(user)
    db.flush()
    return user


def add_listen(
    db: Session,
    *,
    user: User,
    artist_name: str,
    artist_mbids: list[str] | None = None,
    listened_at: datetime | None = None,
) -> Listen:
    listen = Listen(
        user_id=user.id,
        listened_at=listened_at or utcnow(),
        source="plex_webhook",
        client="plexamp",
        artist_name=artist_name,
        track_name="Track",
        artist_mbids=artist_mbids or [],
    )
    db.add(listen)
    db.flush()
    return listen


def make_job(
    db: Session,
    *,
    payload: dict[str, Any] | None = None,
    claim_token: str | None = "token-1",
) -> Job:
    job = Job(
        kind="discovery_refresh",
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


def test_outage_records_sources_unavailable_warning_and_keeps_feed(
    db: Session,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    existing = Recommendation(
        user_id=user.id,
        artist_key="mbid:existing",
        name="Existing Pick",
        artist_mbid="existing",
        score=70,
        raw_score=1.0,
        explanation="Because you played Seed One",
    )
    db.add(existing)
    db.commit()

    class BlockedSource:
        name = "listenbrainz"

        def similar(
            self, seed: SeedArtist, limit: int = 50
        ) -> list[SimilarArtist]:
            del seed, limit
            raise ProviderBlocked("listenbrainz", NOW + timedelta(hours=1))

    providers = DiscoveryProviders(similar=[BlockedSource()])
    monkeypatch.setattr(
        discovery_job, "_providers_for", lambda db_arg, settings_arg: providers
    )
    job = make_job(db, payload={"scope": "user", "user_id": int(user.id)})

    discovery_job.handle(db, job, settings)

    stored_job = db.execute(
        select(Job)
        .where(Job.id == job.id)
        .execution_options(populate_existing=True)
    ).scalar_one()
    warnings = stored_job.extra.get("warnings", [])
    assert "sources_unavailable" in warnings
    stored = db.scalars(
        select(Recommendation).where(Recommendation.user_id == user.id)
    ).all()
    assert [row.name for row in stored] == ["Existing Pick"]


def test_publication_validation_rejects_changed_claim_token(
    db: Session,
    database_url: str,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    job = make_job(db, payload={"scope": "user", "user_id": int(user.id)})
    providers = DiscoveryProviders(
        similar=[
            FakeSimilarSource(
                "listenbrainz",
                {
                    "mbid:seed-1": [
                        SimilarArtist(
                            "Stale Pick", "stale-1", None, 0.8, "listenbrainz"
                        )
                    ]
                },
            )
        ]
    )
    monkeypatch.setattr(
        discovery_job, "_providers_for", lambda db_arg, settings_arg: providers
    )
    original_prepare = discovery_job.prepare_refresh

    def fake_prepare(
        db_arg: Session,
        providers_arg: DiscoveryProviders,
        cfg: Any,
        now: datetime,
        user_id: int | None,
        *,
        heartbeat: Any = None,
    ) -> Any:
        result = original_prepare(
            db_arg, providers_arg, cfg, now, user_id, heartbeat=heartbeat
        )
        engine = create_engine_from_url(database_url)
        try:
            factory = make_session_factory(engine)
            with factory() as other:
                row = other.get(Job, job.id)
                assert row is not None
                row.claim_token = "token-2"
                other.commit()
        finally:
            engine.dispose()
        return result

    monkeypatch.setattr(discovery_job, "prepare_refresh", fake_prepare)

    with pytest.raises(control.JobStopped):
        discovery_job.handle(db, job, settings)

    assert (
        db.scalars(
            select(Recommendation).where(Recommendation.user_id == user.id)
        ).all()
        == []
    )
    other_job = db.execute(
        select(Job)
        .where(Job.id == job.id)
        .execution_options(populate_existing=True)
    ).scalar_one()
    assert other_job.claim_token == "token-2"


def test_auto_add_weekly_cap_concurrent_sessions(
    db: Session,
    database_url: str,
    settings: Settings,
) -> None:
    user = add_user(db)
    db.add(
        DiscoveryPrefs(
            user_id=user.id,
            auto_add=True,
            min_score=0,
            weekly_cap=1,
        )
    )
    db.add(
        Recommendation(
            user_id=user.id,
            artist_key="mbid:cap",
            name="Cap Pick",
            artist_mbid="cap",
            tidal_id="t-cap",
            score=80,
            raw_score=1.5,
            explanation="Because you played Seed One",
        )
    )
    db.commit()
    app = AppSettings()
    providers = DiscoveryProviders(
        catalog=FakeCatalog(
            albums={
                "t-cap": {
                    "tidal_id": "album-cap",
                    "title": "Cap Album",
                    "popularity": 1,
                }
            }
        )
    )
    now = utcnow()

    engine_a = create_engine_from_url(database_url)
    engine_b = create_engine_from_url(database_url)
    factory_a = make_session_factory(engine_a)
    factory_b = make_session_factory(engine_b)
    first_done = threading.Event()
    release_first = threading.Event()
    second_done = threading.Event()
    errors: list[BaseException] = []

    def run_first() -> None:
        session = factory_a()
        try:
            user_a = session.get(User, int(user.id))
            assert user_a is not None
            discovery_job._apply_auto_add(
                session, settings, user_a, app, providers, now
            )
            first_done.set()
            release_first.wait(timeout=15)
            session.commit()
        except BaseException as exc:
            errors.append(exc)
            first_done.set()
        finally:
            session.close()

    def run_second() -> None:
        session = factory_b()
        try:
            user_b = session.get(User, int(user.id))
            assert user_b is not None
            discovery_job._apply_auto_add(
                session, settings, user_b, app, providers, now
            )
            session.commit()
        except BaseException as exc:
            errors.append(exc)
        finally:
            session.close()
            second_done.set()

    first = threading.Thread(target=run_first)
    first.start()
    assert first_done.wait(timeout=15)
    second = threading.Thread(target=run_second)
    second.start()
    time.sleep(0.4)
    assert not second_done.is_set()
    release_first.set()
    first.join(timeout=30)
    second.join(timeout=30)
    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []

    auto_adds = db.scalars(
        select(DiscoveryAutoAdd).where(DiscoveryAutoAdd.user_id == user.id)
    ).all()
    assert len(auto_adds) == 1
    assert auto_adds[0].artist_key == "mbid:cap"
    jobs = db.scalars(
        select(Job).where(
            Job.kind == "download",
            Job.user_id == user.id,
            Job.payload == {"tidal_id": "album-cap"},
        )
    ).all()
    assert len(jobs) == 1
    count = db.scalar(
        select(func.count())
        .select_from(DiscoveryAutoAdd)
        .where(DiscoveryAutoAdd.user_id == user.id)
    )
    assert count == 1


def test_outage_skips_auto_add_and_promotion(
    db: Session,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    now = utcnow()
    settings_store.update(db, {"discovery": {"promote_plays": 3}})
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    db.add(
        DiscoveryPrefs(
            user_id=user.id,
            auto_add=True,
            min_score=0,
            weekly_cap=5,
        )
    )
    db.add(
        Recommendation(
            user_id=user.id,
            artist_key="mbid:existing",
            name="Existing Pick",
            artist_mbid="existing",
            tidal_id="t-existing",
            aliases=["mbid:existing", "tidal:t-existing", "name:existing pick"],
            score=90,
            raw_score=2.0,
            explanation="Because you played Seed One",
        )
    )
    promoted = Artist(
        name="Promoted Artist",
        mbid="promo-mbid",
        tidal_id="t-promo",
        monitored=False,
        owner_id=user.id,
        extra={},
    )
    db.add(promoted)
    db.flush()
    entry = DiscoveryAutoAdd(
        user_id=user.id,
        artist_id=promoted.id,
        artist_key="mbid:promo-mbid",
        created_at=now - timedelta(days=2),
    )
    db.add(entry)
    for _ in range(3):
        add_listen(
            db,
            user=user,
            artist_name="Promoted Artist",
            artist_mbids=["promo-mbid"],
            listened_at=now - timedelta(days=1),
        )
    db.commit()

    class BlockedSource:
        name = "listenbrainz"

        def similar(
            self, seed: SeedArtist, limit: int = 50
        ) -> list[SimilarArtist]:
            del seed, limit
            raise ProviderBlocked("listenbrainz", NOW + timedelta(hours=1))

    providers = DiscoveryProviders(
        similar=[BlockedSource()],
        catalog=FakeCatalog(
            albums={
                "t-existing": {"tidal_id": "album-existing", "title": "A"},
                "t-promo": {"tidal_id": "album-promo", "title": "B"},
            }
        ),
    )
    monkeypatch.setattr(
        discovery_job, "_providers_for", lambda db_arg, settings_arg: providers
    )
    job = make_job(db, payload={"scope": "user", "user_id": int(user.id)})

    discovery_job.handle(db, job, settings)

    stored_job = db.execute(
        select(Job)
        .where(Job.id == job.id)
        .execution_options(populate_existing=True)
    ).scalar_one()
    assert "sources_unavailable" in stored_job.extra.get("warnings", [])
    auto_adds = db.scalars(
        select(DiscoveryAutoAdd).where(DiscoveryAutoAdd.user_id == user.id)
    ).all()
    assert [row.artist_key for row in auto_adds] == ["mbid:promo-mbid"]
    db.refresh(promoted)
    db.refresh(entry)
    assert promoted.monitored is False
    assert entry.promoted_at is None
    downloads = db.scalars(
        select(Job).where(Job.kind == "download", Job.user_id == user.id)
    ).all()
    assert downloads == []


def test_provider_reads_run_without_holding_job_row_lock(
    db: Session,
    database_url: str,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    db.add(
        DiscoveryPrefs(
            user_id=user.id,
            auto_add=True,
            min_score=0,
            weekly_cap=1,
        )
    )
    db.commit()
    job = make_job(db, payload={"scope": "user", "user_id": int(user.id)})
    lock_observations: list[bool] = []

    def row_lock_is_free() -> bool:
        engine = create_engine_from_url(database_url)
        try:
            factory = make_session_factory(engine)
            with factory() as other:
                try:
                    other.execute(
                        select(Job)
                        .where(Job.id == job.id)
                        .with_for_update(nowait=True)
                    ).scalar_one()
                except Exception:
                    return False
                finally:
                    other.rollback()
            return True
        finally:
            engine.dispose()

    class LockCheckingSource:
        name = "listenbrainz"

        def similar(
            self, seed: SeedArtist, limit: int = 50
        ) -> list[SimilarArtist]:
            del seed, limit
            lock_observations.append(row_lock_is_free())
            return [
                SimilarArtist(
                    "Fresh Pick", "fresh-1", "t-fresh", 0.8, "listenbrainz"
                )
            ]

    class LockCheckingCatalog(FakeCatalog):
        def top_album(
            self,
            artist_tidal_id: str,
            on_page: Any = None,
        ) -> dict[str, Any] | None:
            if callable(on_page):
                on_page()
            lock_observations.append(row_lock_is_free())
            return super().top_album(artist_tidal_id)

    providers = DiscoveryProviders(
        similar=[LockCheckingSource()],
        catalog=LockCheckingCatalog(
            albums={
                "t-fresh": {"tidal_id": "album-fresh", "title": "Fresh"}
            }
        ),
    )
    monkeypatch.setattr(
        discovery_job, "_providers_for", lambda db_arg, settings_arg: providers
    )

    discovery_job.handle(db, job, settings)

    assert lock_observations
    assert all(lock_observations)
    stored_job = db.execute(
        select(Job)
        .where(Job.id == job.id)
        .execution_options(populate_existing=True)
    ).scalar_one()
    assert stored_job.claim_token == "token-1"
    assert db.scalars(
        select(DiscoveryAutoAdd).where(DiscoveryAutoAdd.user_id == user.id)
    ).all()


def test_auto_add_prefetch_stops_after_remaining_albums(
    db: Session,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    db.add(
        DiscoveryPrefs(
            user_id=user.id,
            auto_add=True,
            min_score=0,
            weekly_cap=1,
        )
    )
    db.commit()

    class AlbumCatalog:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def resolve_artist(self, name: str, mbid: str | None) -> str | None:
            del name, mbid
            return None

        def top_album(
            self,
            artist_tidal_id: str,
            on_page: Any = None,
        ) -> dict[str, Any] | None:
            if callable(on_page):
                on_page()
            self.calls.append(artist_tidal_id)
            if artist_tidal_id == "t-two":
                raise TooManyRequests("limit")
            return {
                "tidal_id": f"album-{artist_tidal_id}",
                "title": "Album",
                "popularity": 1,
            }

    catalog = AlbumCatalog()
    providers = DiscoveryProviders(
        similar=[
            FakeSimilarSource(
                "listenbrainz",
                {
                    "mbid:seed-1": [
                        SimilarArtist(
                            "Pick One", "pick-1", "t-one", 0.9, "listenbrainz"
                        ),
                        SimilarArtist(
                            "Pick Two", "pick-2", "t-two", 0.4, "listenbrainz"
                        ),
                    ]
                },
            )
        ],
        catalog=catalog,
    )
    monkeypatch.setattr(
        discovery_job, "_providers_for", lambda db_arg, settings_arg: providers
    )
    job = make_job(db, payload={"scope": "user", "user_id": int(user.id)})

    discovery_job.handle(db, job, settings)

    recommendations = db.scalars(
        select(Recommendation)
        .where(Recommendation.user_id == user.id)
        .order_by(Recommendation.score.desc())
    ).all()
    assert {row.artist_key for row in recommendations} == {
        "mbid:pick-1",
        "mbid:pick-2",
    }
    auto_adds = db.scalars(
        select(DiscoveryAutoAdd).where(DiscoveryAutoAdd.user_id == user.id)
    ).all()
    assert [row.artist_key for row in auto_adds] == ["mbid:pick-1"]
    assert catalog.calls == ["t-one"]
    downloads = db.scalars(
        select(Job).where(Job.kind == "download", Job.user_id == user.id)
    ).all()
    assert [row.payload for row in downloads] == [{"tidal_id": "album-t-one"}]


def test_auto_add_catalog_failure_records_warning_and_skips_pick(
    db: Session,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    db.add(
        DiscoveryPrefs(
            user_id=user.id,
            auto_add=True,
            min_score=0,
            weekly_cap=1,
        )
    )
    db.commit()

    class FlakyCatalog:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def resolve_artist(self, name: str, mbid: str | None) -> str | None:
            del name, mbid
            return None

        def top_album(
            self,
            artist_tidal_id: str,
            on_page: Any = None,
        ) -> dict[str, Any] | None:
            if callable(on_page):
                on_page()
            self.calls.append(artist_tidal_id)
            if artist_tidal_id == "t-one":
                raise TooManyRequests("secret stuff")
            return {
                "tidal_id": f"album-{artist_tidal_id}",
                "title": "Album",
                "popularity": 1,
            }

    catalog = FlakyCatalog()
    providers = DiscoveryProviders(
        similar=[
            FakeSimilarSource(
                "listenbrainz",
                {
                    "mbid:seed-1": [
                        SimilarArtist(
                            "Pick One", "pick-1", "t-one", 0.9, "listenbrainz"
                        ),
                        SimilarArtist(
                            "Pick Two", "pick-2", "t-two", 0.4, "listenbrainz"
                        ),
                    ]
                },
            )
        ],
        catalog=catalog,
    )
    monkeypatch.setattr(
        discovery_job, "_providers_for", lambda db_arg, settings_arg: providers
    )
    job = make_job(db, payload={"scope": "user", "user_id": int(user.id)})

    discovery_job.handle(db, job, settings)

    stored_job = db.execute(
        select(Job)
        .where(Job.id == job.id)
        .execution_options(populate_existing=True)
    ).scalar_one()
    warnings = stored_job.extra.get("warnings", [])
    assert any(
        "TooManyRequests" in warning and "t-one" in warning
        for warning in warnings
    )
    assert all("secret stuff" not in warning for warning in warnings)
    auto_adds = db.scalars(
        select(DiscoveryAutoAdd).where(DiscoveryAutoAdd.user_id == user.id)
    ).all()
    assert [row.artist_key for row in auto_adds] == ["mbid:pick-2"]
    assert catalog.calls == ["t-one", "t-two"]


def test_favorites_outage_preserves_feed_and_skips_auto_add(
    db: Session,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    db.add(
        DiscoveryPrefs(
            user_id=user.id,
            auto_add=True,
            min_score=0,
            weekly_cap=5,
        )
    )
    db.add(
        Recommendation(
            user_id=user.id,
            artist_key="tidal:fav-existing",
            name="Fav Existing",
            tidal_id="fav-existing",
            aliases=["tidal:fav-existing", "name:fav existing"],
            score=90,
            raw_score=2.0,
            explanation="Because Fav Existing is in your TIDAL favorites",
        )
    )
    db.commit()

    class FailingFavorites:
        def favorites(
            self,
            user_id: int,
            on_page: Any = None,
        ) -> list[tuple[str, str | None, str | None]]:
            del user_id
            if callable(on_page):
                on_page()
            raise ProviderBlocked("tidal", NOW + timedelta(hours=1))

    providers = DiscoveryProviders(
        similar=[FakeSimilarSource("lastfm", {})],
        favorites=FailingFavorites(),
        catalog=FakeCatalog(
            albums={
                "fav-existing": {
                    "tidal_id": "album-fav",
                    "title": "Fav Album",
                    "popularity": 1,
                }
            }
        ),
    )
    monkeypatch.setattr(
        discovery_job, "_providers_for", lambda db_arg, settings_arg: providers
    )
    job = make_job(db, payload={"scope": "user", "user_id": int(user.id)})

    discovery_job.handle(db, job, settings)

    stored_job = db.execute(
        select(Job)
        .where(Job.id == job.id)
        .execution_options(populate_existing=True)
    ).scalar_one()
    assert "sources_unavailable" in stored_job.extra.get("warnings", [])
    recommendations = db.scalars(
        select(Recommendation).where(Recommendation.user_id == user.id)
    ).all()
    assert [row.name for row in recommendations] == ["Fav Existing"]
    assert (
        db.scalars(
            select(DiscoveryAutoAdd).where(DiscoveryAutoAdd.user_id == user.id)
        ).all()
        == []
    )
    assert (
        db.scalars(
            select(Job).where(Job.kind == "download", Job.user_id == user.id)
        ).all()
        == []
    )


def test_auto_add_identity_conflict_warns_skips_and_continues_to_next_user(
    db: Session,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_one = add_user(db, "Member One")
    user_two = add_user(db, "Member Two")
    add_listen(
        db, user=user_one, artist_name="Seed One", artist_mbids=["seed-1"]
    )
    add_listen(
        db, user=user_two, artist_name="Seed Two", artist_mbids=["seed-2"]
    )
    db.add_all(
        [
            DiscoveryPrefs(
                user_id=user_one.id,
                auto_add=True,
                min_score=0,
                weekly_cap=2,
            ),
            DiscoveryPrefs(
                user_id=user_two.id,
                auto_add=True,
                min_score=0,
                weekly_cap=1,
            ),
        ]
    )
    db.add_all(
        [
            Artist(
                name="Conflict MBID Artist",
                mbid="conflict-mbid",
                monitored=False,
                policy="all",
                owner_id=user_one.id,
                extra={},
            ),
            Artist(
                name="Conflict Tidal Artist",
                tidal_id="t-conflict",
                monitored=False,
                policy="all",
                owner_id=user_one.id,
                extra={},
            ),
        ]
    )
    db.commit()

    providers = DiscoveryProviders(
        similar=[
            FakeSimilarSource(
                "listenbrainz",
                {
                    "mbid:seed-1": [
                        SimilarArtist(
                            "Conflict Pick",
                            "conflict-mbid",
                            "t-conflict",
                            0.9,
                            "listenbrainz",
                        ),
                        SimilarArtist(
                            "Valid Pick",
                            "valid-pick",
                            "t-valid",
                            0.4,
                            "listenbrainz",
                        ),
                    ],
                    "mbid:seed-2": [
                        SimilarArtist(
                            "Other Pick",
                            "other-pick",
                            "t-other",
                            0.8,
                            "listenbrainz",
                        )
                    ],
                },
            )
        ],
        catalog=FakeCatalog(
            albums={
                "t-conflict": {
                    "tidal_id": "album-conflict",
                    "title": "Conflict Album",
                },
                "t-valid": {
                    "tidal_id": "album-valid",
                    "title": "Valid Album",
                },
                "t-other": {
                    "tidal_id": "album-other",
                    "title": "Other Album",
                },
            }
        ),
    )
    monkeypatch.setattr(
        discovery_job, "_providers_for", lambda db_arg, settings_arg: providers
    )
    job = make_job(db, payload={"scope": "all"})

    discovery_job.handle(db, job, settings)

    stored_job = db.execute(
        select(Job)
        .where(Job.id == job.id)
        .execution_options(populate_existing=True)
    ).scalar_one()
    warnings = stored_job.extra.get("warnings", [])
    assert warnings == ["artist identity conflict: mbid:conflict-mbid"]

    user_one_rows = db.scalars(
        select(Recommendation).where(Recommendation.user_id == user_one.id)
    ).all()
    assert {row.artist_key for row in user_one_rows} == {
        "mbid:conflict-mbid",
        "mbid:valid-pick",
    }
    user_one_auto_adds = db.scalars(
        select(DiscoveryAutoAdd).where(
            DiscoveryAutoAdd.user_id == user_one.id
        )
    ).all()
    assert [row.artist_key for row in user_one_auto_adds] == ["mbid:valid-pick"]
    user_one_downloads = db.scalars(
        select(Job).where(
            Job.kind == "download", Job.user_id == user_one.id
        )
    ).all()
    assert [item.payload for item in user_one_downloads] == [
        {"tidal_id": "album-valid"}
    ]

    user_two_auto_adds = db.scalars(
        select(DiscoveryAutoAdd).where(
            DiscoveryAutoAdd.user_id == user_two.id
        )
    ).all()
    assert [row.artist_key for row in user_two_auto_adds] == ["mbid:other-pick"]
    user_two_downloads = db.scalars(
        select(Job).where(
            Job.kind == "download", Job.user_id == user_two.id
        )
    ).all()
    assert [item.payload for item in user_two_downloads] == [
        {"tidal_id": "album-other"}
    ]


def test_promotion_identity_conflict_warns_skips_and_continues_to_next_entry(
    db: Session,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    settings_store.update(db, {"discovery": {"promote_plays": 3}})
    now = utcnow()
    add_listen(
        db,
        user=user,
        artist_name="Seed One",
        artist_mbids=["seed-1"],
        listened_at=now - timedelta(days=1),
    )
    db.add_all(
        [
            Artist(
                name="Conflict MBID Artist",
                mbid="conflict-mbid",
                monitored=False,
                policy="all",
                owner_id=user.id,
                extra={},
            ),
            Artist(
                name="Conflict Tidal Artist",
                tidal_id="t-conflict",
                monitored=False,
                policy="all",
                owner_id=user.id,
                extra={},
            ),
        ]
    )
    valid_artist = Artist(
        name="Valid Promo",
        mbid="valid-promo",
        tidal_id="t-valid-promo",
        monitored=False,
        policy="all",
        owner_id=user.id,
        extra={},
    )
    db.add(valid_artist)
    db.flush()
    created_at = now - timedelta(days=2)
    conflict_entry = DiscoveryAutoAdd(
        user_id=user.id,
        artist_id=None,
        artist_key="mbid:conflict-mbid",
        created_at=created_at,
    )
    valid_entry = DiscoveryAutoAdd(
        user_id=user.id,
        artist_id=valid_artist.id,
        artist_key="mbid:valid-promo",
        created_at=created_at,
    )
    db.add_all([conflict_entry, valid_entry])
    for _ in range(3):
        add_listen(
            db,
            user=user,
            artist_name="Conflict Artist",
            artist_mbids=["conflict-mbid"],
            listened_at=now - timedelta(days=1),
        )
        add_listen(
            db,
            user=user,
            artist_name="Valid Promo",
            artist_mbids=["valid-promo"],
            listened_at=now - timedelta(days=1),
        )
    db.commit()

    providers = DiscoveryProviders(
        similar=[FakeSimilarSource("listenbrainz", {})],
        catalog=FakeCatalog(artists={"conflict-mbid": "t-conflict"}),
    )
    monkeypatch.setattr(
        discovery_job, "_providers_for", lambda db_arg, settings_arg: providers
    )
    job = make_job(db, payload={"scope": "user", "user_id": int(user.id)})

    discovery_job.handle(db, job, settings)

    stored_job = db.execute(
        select(Job)
        .where(Job.id == job.id)
        .execution_options(populate_existing=True)
    ).scalar_one()
    warnings = stored_job.extra.get("warnings", [])
    assert warnings == ["artist identity conflict: mbid:conflict-mbid"]
    db.refresh(conflict_entry)
    db.refresh(valid_entry)
    db.refresh(valid_artist)
    assert conflict_entry.promoted_at is None
    assert valid_entry.promoted_at is not None
    assert valid_artist.monitored is True
    sync = db.scalar(
        select(Job).where(
            Job.kind == "discography_sync",
            Job.payload == {"artist_id": valid_artist.id},
        )
    )
    assert sync is not None
