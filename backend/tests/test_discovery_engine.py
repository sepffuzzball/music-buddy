"""Discovery refresh engine and visibility tests (DIS-01..05, DIS-08, DIS-09)."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.settings_store import DiscoverySettings
from musicbuddy.db.discovery import DiscoveryFeedback, Recommendation
from musicbuddy.db.listening import Listen
from musicbuddy.db.models import User
from musicbuddy.db.music import Album, Artist
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.discovery.engine import RefreshResult, refresh, visible
from musicbuddy.discovery.fake import (
    FakeCatalog,
    FakeEnricher,
    FakeFavorites,
    FakeSimilarSource,
)
from musicbuddy.discovery.scoring import artist_key
from musicbuddy.discovery.sources import (
    ArtistInfo,
    DiscoveryProviders,
    SeedArtist,
    SimilarArtist,
)
from musicbuddy.jobs.control import JobStopped, ShutdownRequested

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


def add_user(db: Session, name: str = "Listener") -> User:
    user = User(
        name=name,
        role="member",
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
    listened_at: datetime = NOW,
    artist_mbids: list[str] | None = None,
) -> Listen:
    listen = Listen(
        user_id=user.id,
        listened_at=listened_at,
        source="plex_webhook",
        client="plexamp",
        artist_name=artist_name,
        track_name="Track",
        artist_mbids=artist_mbids or [],
    )
    db.add(listen)
    db.flush()
    return listen


def make_rec(
    key: str,
    name: str,
    mbid: str | None = None,
    tidal_id: str | None = None,
) -> Recommendation:
    return Recommendation(
        user_id=None,
        artist_key=key,
        name=name,
        artist_mbid=mbid,
        tidal_id=tidal_id,
        score=50,
        raw_score=0.5,
    )


def test_refresh_ranks_candidates_stores_enrichment_and_explanation(db: Session) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    source = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:seed-1": [
                SimilarArtist("Low Pick", "low-mbid", None, 0.4, "listenbrainz"),
                SimilarArtist("High Pick", "high-mbid", None, 0.95, "listenbrainz"),
            ]
        },
    )
    enricher = FakeEnricher(
        {
            "high-mbid": ArtistInfo(
                name="High Pick",
                mbid="high-mbid",
                tidal_id="t-high",
                image="https://img/high.jpg",
                genres=["rock", "indie"],
                top_tracks=[{"title": "Song One"}],
                listeners=12000,
                tidal_url="https://tidal.com/artist/t-high",
            )
        }
    )
    providers = DiscoveryProviders(similar=[source], enricher=enricher)
    cfg = DiscoverySettings(feed_size=10)

    rows = refresh(db, providers, cfg, NOW, int(user.id))
    db.commit()

    assert [row.name for row in rows] == ["High Pick", "Low Pick"]
    top = rows[0]
    assert top.user_id == user.id
    assert top.artist_key == "mbid:high-mbid"
    assert top.tidal_id == "t-high"
    assert top.image == "https://img/high.jpg"
    assert top.genres == ["rock", "indie"]
    assert top.top_tracks == [{"title": "Song One"}]
    assert top.tidal_url == "https://tidal.com/artist/t-high"
    assert top.sources == ["listenbrainz"]
    assert top.reasons and top.reasons[0]["seed_key"] == "mbid:seed-1"
    assert top.explanation.startswith("Because you played Seed One (1 plays)")
    assert rows[1].explanation.startswith("Because you played Seed One")
    stored = db.scalars(
        select(Recommendation)
        .where(Recommendation.user_id == user.id)
        .order_by(Recommendation.score.desc())
    ).all()
    assert [row.name for row in stored] == ["High Pick", "Low Pick"]
    assert stored[0].score >= stored[1].score


def test_refresh_excludes_library_monitored_dismissed_and_snoozed(db: Session) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])

    library_artist = Artist(name="Library Pick", mbid="lib-1", tidal_id="t-lib")
    monitored_artist = Artist(
        name="Monitored Pick", mbid="mon-1", monitored=True
    )
    db.add_all([library_artist, monitored_artist])
    db.flush()
    db.add(Album(artist_id=library_artist.id, title="Owned Album"))
    db.add_all(
        [
            DiscoveryFeedback(
                user_id=user.id,
                artist_key="mbid:dis-1",
                artist_mbid="dis-1",
                name="Dismissed Pick",
                kind="dismissed",
            ),
            DiscoveryFeedback(
                user_id=user.id,
                artist_key="mbid:sno-1",
                artist_mbid="sno-1",
                name="Snoozed Pick",
                kind="snoozed",
                until=NOW + timedelta(days=5),
            ),
        ]
    )
    db.flush()
    source = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:seed-1": [
                SimilarArtist("Library Pick", "lib-1", None, 0.9, "listenbrainz"),
                SimilarArtist("Monitored Pick", "mon-1", None, 0.9, "listenbrainz"),
                SimilarArtist("Dismissed Pick", "dis-1", None, 0.9, "listenbrainz"),
                SimilarArtist("Snoozed Pick", "sno-1", None, 0.9, "listenbrainz"),
                SimilarArtist("Allowed Pick", "ok-1", None, 0.5, "listenbrainz"),
            ]
        },
    )
    providers = DiscoveryProviders(similar=[source])

    rows = refresh(db, providers, DiscoverySettings(), NOW, int(user.id))
    assert [row.name for row in rows] == ["Allowed Pick"]


def test_refresh_user_includes_tidal_favorites_as_seeds(db: Session) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    source = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:fav-1": [
                SimilarArtist("Favorite Pick", "fav-pick", None, 0.8, "listenbrainz")
            ]
        },
    )
    providers = DiscoveryProviders(
        similar=[source],
        favorites=FakeFavorites({int(user.id): [("Fav Seed", "fav-1", None)]}),
    )
    rows = refresh(db, providers, DiscoverySettings(), NOW, int(user.id))
    assert "Favorite Pick" in {row.name for row in rows}
    fav_row = next(row for row in rows if row.name == "Favorite Pick")
    assert "TIDAL favorites" in fav_row.explanation


def test_refresh_household_blends_active_users(db: Session) -> None:
    first = add_user(db, "First")
    second = add_user(db, "Second")
    disabled = add_user(db, "Disabled")
    disabled.disabled = True
    add_listen(db, user=first, artist_name="Seed A", artist_mbids=["seed-a"])
    add_listen(db, user=second, artist_name="Seed B", artist_mbids=["seed-b"])
    add_listen(db, user=disabled, artist_name="Seed C", artist_mbids=["seed-c"])
    source = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:seed-a": [
                SimilarArtist("Shared Pick", "shared", None, 0.5, "listenbrainz"),
                SimilarArtist("Only A", "only-a", None, 0.8, "listenbrainz"),
            ],
            "mbid:seed-b": [
                SimilarArtist("Shared Pick", "shared", None, 0.6, "listenbrainz"),
                SimilarArtist("Only B", "only-b", None, 0.7, "listenbrainz"),
            ],
            "mbid:seed-c": [
                SimilarArtist("Disabled Pick", "disabled-only", None, 1.0, "listenbrainz")
            ],
        },
    )
    providers = DiscoveryProviders(similar=[source])

    rows = refresh(db, providers, DiscoverySettings(), NOW, None)
    db.commit()

    names = [row.name for row in rows]
    assert names[0] == "Shared Pick"
    assert "Only A" in names and "Only B" in names
    assert "Disabled Pick" not in names
    assert all(row.user_id is None for row in rows)
    assert rows[0].explanation.startswith("Because the household played ")
    stored = db.scalars(
        select(Recommendation).where(Recommendation.user_id.is_(None))
    ).all()
    assert {row.name for row in stored} == set(names)


def test_refresh_skips_blocked_similar_source_and_records_warning(db: Session) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    add_listen(db, user=user, artist_name="Seed Two", artist_mbids=["seed-2"])

    class BlockedSource:
        name = "lastfm"

        def __init__(self) -> None:
            self.calls = 0

        def similar(
            self, seed: SeedArtist, limit: int = 50
        ) -> list[SimilarArtist]:
            del seed, limit
            self.calls += 1
            raise ProviderBlocked("lastfm", NOW + timedelta(hours=1))

    blocked = BlockedSource()
    good = FakeSimilarSource(
        "tidal",
        {
            "mbid:seed-1": [
                SimilarArtist("Good Pick", "good-1", None, 0.7, "tidal")
            ],
            "mbid:seed-2": [
                SimilarArtist("Second Pick", "good-2", None, 0.6, "tidal")
            ],
        },
    )
    providers = DiscoveryProviders(similar=[blocked, good])

    result = refresh(db, providers, DiscoverySettings(), NOW, int(user.id))
    assert isinstance(result, RefreshResult)
    assert {row.name for row in result} == {"Good Pick", "Second Pick"}
    assert blocked.calls == 1
    assert any("lastfm provider blocked until" in item for item in result.warnings)


def test_refresh_skips_seed_when_source_raises_and_continues(
    db: Session,
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    add_listen(db, user=user, artist_name="Seed Two", artist_mbids=["seed-2"])

    class FlakySource:
        name = "listenbrainz"

        def __init__(self) -> None:
            self.seen: list[str] = []

        def similar(
            self, seed: SeedArtist, limit: int = 50
        ) -> list[SimilarArtist]:
            del limit
            self.seen.append(seed.key)
            if seed.key == "mbid:seed-1":
                raise RuntimeError("boom")
            return [SimilarArtist("Recovered", "rec-1", None, 0.8, "listenbrainz")]

    flaky = FlakySource()
    result = refresh(
        db,
        DiscoveryProviders(similar=[flaky]),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )
    assert [row.name for row in result] == ["Recovered"]
    assert flaky.seen == ["mbid:seed-1", "mbid:seed-2"]


def test_refresh_replaces_scope_atomically(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    first_source = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:seed-1": [
                SimilarArtist("First Pick", "first-1", None, 0.8, "listenbrainz")
            ]
        },
    )
    refresh(
        db,
        DiscoveryProviders(similar=[first_source]),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )
    db.commit()
    assert [
        row.name
        for row in db.scalars(
            select(Recommendation).where(Recommendation.user_id == user.id)
        ).all()
    ] == ["First Pick"]

    second_source = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:seed-1": [
                SimilarArtist("Second Pick", "second-1", None, 0.8, "listenbrainz")
            ]
        },
    )
    original_flush = db.flush

    def failing_flush(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise RuntimeError("insert failed")

    with monkeypatch.context() as patch:
        patch.setattr(db, "flush", failing_flush)
        with pytest.raises(RuntimeError, match="insert failed"):
            refresh(
                db,
                DiscoveryProviders(similar=[second_source]),
                DiscoverySettings(),
                NOW,
                int(user.id),
            )
    db.rollback()
    assert [
        row.name
        for row in db.scalars(
            select(Recommendation).where(Recommendation.user_id == user.id)
        ).all()
    ] == ["First Pick"]

    monkeypatch.setattr(db, "flush", original_flush)
    refresh(
        db,
        DiscoveryProviders(similar=[second_source]),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )
    db.commit()
    rows = db.scalars(
        select(Recommendation).where(Recommendation.user_id == user.id)
    ).all()
    assert [row.name for row in rows] == ["Second Pick"]


def test_visible_filters_feedback_library_and_monitored(db: Session) -> None:
    user = add_user(db)
    library = Artist(name="Owned Artist", mbid="owned-mbid")
    monitored = Artist(name="Watched Artist", mbid="watched-mbid", monitored=True)
    db.add_all([library, monitored])
    db.flush()
    db.add(Album(artist_id=library.id, title="Owned"))
    db.add_all(
        [
            DiscoveryFeedback(
                user_id=user.id,
                artist_key="mbid:dismissed",
                artist_mbid="dismissed",
                name="Dismissed Artist",
                kind="dismissed",
            ),
            DiscoveryFeedback(
                user_id=user.id,
                artist_key="mbid:snoozed",
                artist_mbid="snoozed",
                name="Snoozed Artist",
                kind="snoozed",
                until=NOW + timedelta(days=2),
            ),
            DiscoveryFeedback(
                user_id=user.id,
                artist_key="mbid:expired",
                artist_mbid="expired",
                name="Expired Artist",
                kind="snoozed",
                until=NOW - timedelta(days=2),
            ),
        ]
    )
    db.commit()

    rows = [
        make_rec("mbid:dismissed", "Dismissed Artist", "dismissed"),
        make_rec("mbid:snoozed", "Snoozed Artist", "snoozed"),
        make_rec("mbid:owned", "Owned Artist", "owned-mbid"),
        make_rec("mbid:watched", "Watched Artist", "watched-mbid"),
        make_rec("mbid:expired", "Expired Artist", "expired"),
        make_rec(
            artist_key(None, None, "Allowed Artist"),
            "Allowed Artist",
        ),
    ]
    shown = visible(db, int(user.id), rows, now=NOW)
    assert [row.name for row in shown] == ["Expired Artist", "Allowed Artist"]


def test_refresh_uses_enricher_popularity_and_catalog_defaults(db: Session) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    source = FakeSimilarSource(
        "tidal",
        {
            "mbid:seed-1": [
                SimilarArtist("Popular Pick", "pop-1", "t-pop", 0.9, "tidal")
            ]
        },
    )
    providers = DiscoveryProviders(
        similar=[source],
        enricher=FakeEnricher(
            {
                "pop-1": ArtistInfo(
                    name="Popular Pick",
                    mbid="pop-1",
                    tidal_id="t-pop",
                    image=None,
                    genres=[],
                    top_tracks=[],
                    listeners=50_000_000,
                    tidal_url=None,
                )
            }
        ),
        catalog=FakeCatalog(
            albums={
                "t-pop": [
                    {"tidal_id": "a-1", "title": "Album", "popularity": 9}
                ]
            }
        ),
    )
    rows = refresh(db, providers, DiscoverySettings(), NOW, int(user.id))
    assert len(rows) == 1
    assert rows[0].score < 100
    assert rows[0].tidal_id == "t-pop"

def test_refresh_preserves_feed_when_all_sources_unavailable(db: Session) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    good = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:seed-1": [
                SimilarArtist("Good Pick", "good-1", None, 0.8, "listenbrainz")
            ]
        },
    )
    refresh(
        db,
        DiscoveryProviders(similar=[good]),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )
    db.commit()

    class BlockedSource:
        name = "listenbrainz"

        def similar(
            self, seed: SeedArtist, limit: int = 50
        ) -> list[SimilarArtist]:
            del seed, limit
            raise ProviderBlocked("listenbrainz", NOW + timedelta(hours=1))

    result = refresh(
        db,
        DiscoveryProviders(similar=[BlockedSource()]),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )
    db.commit()

    assert "sources_unavailable" in result.warnings
    assert [row.name for row in result] == ["Good Pick"]
    stored = db.scalars(
        select(Recommendation).where(Recommendation.user_id == user.id)
    ).all()
    assert [row.name for row in stored] == ["Good Pick"]


def test_refresh_preserves_feed_when_no_sources_configured(db: Session) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    good = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:seed-1": [
                SimilarArtist("Existing Pick", "existing-1", None, 0.8, "listenbrainz")
            ]
        },
    )
    refresh(
        db,
        DiscoveryProviders(similar=[good]),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )
    db.commit()

    result = refresh(
        db, DiscoveryProviders(similar=[]), DiscoverySettings(), NOW, int(user.id)
    )
    db.commit()

    assert "sources_unavailable" in result.warnings
    stored = db.scalars(
        select(Recommendation).where(Recommendation.user_id == user.id)
    ).all()
    assert [row.name for row in stored] == ["Existing Pick"]


def test_refresh_successful_empty_run_replaces_feed(db: Session) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    good = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:seed-1": [
                SimilarArtist("Existing Pick", "existing-1", None, 0.8, "listenbrainz")
            ]
        },
    )
    refresh(
        db,
        DiscoveryProviders(similar=[good]),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )
    db.commit()

    empty = FakeSimilarSource("listenbrainz", {})
    result = refresh(
        db,
        DiscoveryProviders(similar=[empty]),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )
    db.commit()

    assert "sources_unavailable" not in result.warnings
    assert list(result) == []
    stored = db.scalars(
        select(Recommendation).where(Recommendation.user_id == user.id)
    ).all()
    assert stored == []


def test_refresh_self_excludes_every_seed_identity_without_results(
    db: Session,
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    add_listen(db, user=user, artist_name="Seed Two", artist_mbids=["seed-2"])
    source = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:seed-2": [
                SimilarArtist("Seed One", "seed-1", None, 0.9, "listenbrainz"),
                SimilarArtist("Seed One!", None, None, 0.9, "listenbrainz"),
                SimilarArtist("Fav Clone", None, "t-fav", 0.9, "listenbrainz"),
                SimilarArtist("Allowed", "allowed-1", None, 0.7, "listenbrainz"),
            ]
        },
    )
    providers = DiscoveryProviders(
        similar=[source],
        favorites=FakeFavorites({int(user.id): [("Fav Seed", None, "t-fav")]}),
    )

    rows = refresh(db, providers, DiscoverySettings(), NOW, int(user.id))

    assert [row.name for row in rows] == ["Allowed"]


def test_refresh_remerges_alias_collisions_after_enrichment(db: Session) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    source = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:seed-1": [
                SimilarArtist("Name Only", None, None, 0.5, "listenbrainz"),
                SimilarArtist(
                    "Canonical", "shared-mbid", "shared-tidal", 0.8, "listenbrainz"
                ),
            ]
        },
    )
    enricher = FakeEnricher(
        {
            "name only": ArtistInfo(
                name="Name Only",
                mbid="shared-mbid",
                tidal_id="shared-tidal",
                image=None,
                genres=[],
                top_tracks=[],
                listeners=None,
                tidal_url=None,
            )
        }
    )
    providers = DiscoveryProviders(similar=[source], enricher=enricher)

    rows = refresh(db, providers, DiscoverySettings(), NOW, int(user.id))
    db.commit()

    assert len(rows) == 1
    assert rows[0].artist_key == "mbid:shared-mbid"
    assert len(rows[0].reasons) == 2
    stored = db.scalars(
        select(Recommendation).where(Recommendation.user_id == user.id)
    ).all()
    assert len(stored) == 1


def test_refresh_refilters_exclusions_after_enrichment(db: Session) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    library = Artist(name="Library Real", mbid="lib-mbid", tidal_id="lib-tidal")
    db.add(library)
    db.flush()
    db.add(Album(artist_id=library.id, title="Owned"))
    source = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:seed-1": [
                SimilarArtist("Alias Name", None, None, 0.9, "listenbrainz"),
                SimilarArtist("Allowed", "allowed-1", None, 0.6, "listenbrainz"),
            ]
        },
    )
    enricher = FakeEnricher(
        {
            "alias name": ArtistInfo(
                name="Alias Name",
                mbid="lib-mbid",
                tidal_id="lib-tidal",
                image=None,
                genres=[],
                top_tracks=[],
                listeners=None,
                tidal_url=None,
            )
        }
    )

    rows = refresh(
        db,
        DiscoveryProviders(similar=[source], enricher=enricher),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )

    assert [row.name for row in rows] == ["Allowed"]


@pytest.mark.parametrize(
    "exc",
    [JobStopped("cancelled"), ShutdownRequested()],
)
def test_refresh_propagates_job_stopped_from_provider(
    db: Session, exc: Exception
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])

    class StoppedSource:
        name = "listenbrainz"

        def similar(
            self, seed: SeedArtist, limit: int = 50
        ) -> list[SimilarArtist]:
            del seed, limit
            raise exc

    with pytest.raises(type(exc)):
        refresh(
            db,
            DiscoveryProviders(similar=[StoppedSource()]),
            DiscoverySettings(),
            NOW,
            int(user.id),
        )


def test_refresh_calls_heartbeat_around_phases(db: Session) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    source = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:seed-1": [
                SimilarArtist("Pick", "pick-1", None, 0.8, "listenbrainz")
            ]
        },
    )
    heartbeats: list[int] = []
    refresh(
        db,
        DiscoveryProviders(
            similar=[source],
            enricher=FakeEnricher({"pick-1": None}),
        ),
        DiscoverySettings(),
        NOW,
        int(user.id),
        heartbeat=lambda: heartbeats.append(1),
    )
    assert len(heartbeats) >= 4


def test_refresh_serializes_publication_across_sessions(
    db: Session, database_url: str
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    db.commit()

    engine_a = create_engine_from_url(database_url)
    engine_b = create_engine_from_url(database_url)
    factory_a = make_session_factory(engine_a)
    factory_b = make_session_factory(engine_b)
    session_a = factory_a()
    try:
        source_a = FakeSimilarSource(
            "listenbrainz",
            {
                "mbid:seed-1": [
                    SimilarArtist("Shared", "shared", None, 0.9, "listenbrainz"),
                    SimilarArtist("A Only", "a-only", None, 0.8, "listenbrainz"),
                ]
            },
        )
        refresh(
            session_a,
            DiscoveryProviders(similar=[source_a]),
            DiscoverySettings(),
            NOW,
            int(user.id),
        )

        source_b_called = threading.Event()
        errors: list[BaseException] = []
        finished = threading.Event()

        class NotifyingSource(FakeSimilarSource):
            def similar(
                self, seed: SeedArtist, limit: int = 50
            ) -> list[SimilarArtist]:
                source_b_called.set()
                return super().similar(seed, limit)

        def run_b() -> None:
            session_b = factory_b()
            try:
                source_b = NotifyingSource(
                    "listenbrainz",
                    {
                        "mbid:seed-1": [
                            SimilarArtist(
                                "Shared", "shared", None, 0.9, "listenbrainz"
                            ),
                            SimilarArtist(
                                "B Only", "b-only", None, 0.8, "listenbrainz"
                            ),
                        ]
                    },
                )
                refresh(
                    session_b,
                    DiscoveryProviders(similar=[source_b]),
                    DiscoverySettings(),
                    NOW,
                    int(user.id),
                )
                session_b.commit()
            except BaseException as exc:
                errors.append(exc)
            finally:
                session_b.close()
                finished.set()

        thread = threading.Thread(target=run_b)
        thread.start()
        assert source_b_called.wait(timeout=10)
        time.sleep(0.4)
        assert not finished.is_set()
        session_a.commit()
        thread.join(timeout=30)
        assert not thread.is_alive()
        assert errors == []

        stored = session_a.scalars(
            select(Recommendation).where(Recommendation.user_id == user.id)
        ).all()
        assert {row.name for row in stored} == {"Shared", "B Only"}
        assert len(stored) == 2
    finally:
        session_a.close()
        engine_a.dispose()
        engine_b.dispose()



def test_refresh_skips_mbid_less_seed_for_requires_mbid_source(
    db: Session,
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="No Mbid Seed")
    db.add(
        Recommendation(
            user_id=user.id,
            artist_key="mbid:existing",
            name="Existing Pick",
            artist_mbid="existing",
            aliases=["mbid:existing", "name:existing pick"],
            score=70,
            raw_score=1.0,
            explanation="Because you played No Mbid Seed",
        )
    )
    db.flush()

    class RequiresMbidSource:
        name = "listenbrainz"
        requires_mbid = True

        def __init__(self) -> None:
            self.calls = 0

        def similar(
            self, seed: SeedArtist, limit: int = 50
        ) -> list[SimilarArtist]:
            del seed, limit
            self.calls += 1
            return [
                SimilarArtist("Should Not Run", "should-not", None, 0.9, "listenbrainz")
            ]

    source = RequiresMbidSource()
    result = refresh(
        db,
        DiscoveryProviders(similar=[source]),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )

    assert source.calls == 0
    assert isinstance(result, RefreshResult)
    assert result.published is False
    assert "sources_unavailable" in result.warnings
    assert [row.name for row in result] == ["Existing Pick"]


def test_refresh_runs_requires_mbid_source_only_for_seeds_with_mbid(
    db: Session,
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="With Mbid", artist_mbids=["seed-1"])
    add_listen(db, user=user, artist_name="No Mbid")

    class RequiresMbidSource:
        name = "listenbrainz"
        requires_mbid = True

        def __init__(self) -> None:
            self.seen: list[str] = []

        def similar(
            self, seed: SeedArtist, limit: int = 50
        ) -> list[SimilarArtist]:
            del limit
            self.seen.append(seed.key)
            return [
                SimilarArtist("Allowed Pick", "allowed", None, 0.7, "listenbrainz")
            ]

    source = RequiresMbidSource()
    result = refresh(
        db,
        DiscoveryProviders(similar=[source]),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )

    assert source.seen == ["mbid:seed-1"]
    assert [row.name for row in result] == ["Allowed Pick"]
    assert "sources_unavailable" not in result.warnings


def test_refresh_persists_all_candidate_aliases(db: Session) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    source = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:seed-1": [
                SimilarArtist("Alias One", None, None, 0.8, "listenbrainz")
            ]
        },
    )
    enricher = FakeEnricher(
        {
            "alias one": ArtistInfo(
                name="Canonical Name",
                mbid="mbid-real",
                tidal_id="t-real",
                image=None,
                genres=[],
                top_tracks=[],
                listeners=None,
                tidal_url=None,
            )
        }
    )

    rows = refresh(
        db,
        DiscoveryProviders(similar=[source], enricher=enricher),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )
    db.commit()

    assert len(rows) == 1
    assert rows[0].artist_key == "mbid:mbid-real"
    aliases = set(rows[0].aliases)
    assert {
        "mbid:mbid-real",
        "tidal:t-real",
        "name:alias one",
        "name:canonical name",
    } <= aliases


def test_visible_matches_row_aliases_for_feedback_and_owner(db: Session) -> None:
    user = add_user(db)
    owner = add_user(db, "Owner")
    db.add_all(
        [
            DiscoveryFeedback(
                user_id=user.id,
                artist_key="name:alias one",
                artist_mbid=None,
                name="Alias One",
                kind="dismissed",
            ),
            DiscoveryFeedback(
                user_id=user.id,
                artist_key="tidal:t-secondary",
                artist_mbid=None,
                name="Different Display",
                kind="dismissed",
            ),
            DiscoveryFeedback(
                user_id=owner.id,
                artist_key="name:owner alias",
                artist_mbid=None,
                name="Owner Alias",
                kind="dismissed",
            ),
        ]
    )
    db.commit()

    alias_row = Recommendation(
        user_id=None,
        artist_key="mbid:canon",
        name="Canonical",
        artist_mbid="canon",
        tidal_id="t-main",
        aliases=["mbid:canon", "tidal:t-main", "name:alias one", "name:canonical"],
        score=70,
        raw_score=1.0,
    )
    tidal_row = Recommendation(
        user_id=None,
        artist_key="mbid:tidal-canon",
        name="Tidal Canon",
        artist_mbid="tidal-canon",
        tidal_id="t-primary",
        aliases=[
            "mbid:tidal-canon",
            "tidal:t-primary",
            "tidal:t-secondary",
            "name:tidal canon",
        ],
        score=70,
        raw_score=1.0,
    )
    owner_row = Recommendation(
        user_id=owner.id,
        artist_key="mbid:owner-canon",
        name="Owner Canon",
        artist_mbid="owner-canon",
        aliases=["mbid:owner-canon", "name:owner alias", "name:owner canon"],
        score=70,
        raw_score=1.0,
    )
    allowed_row = Recommendation(
        user_id=None,
        artist_key="mbid:allowed",
        name="Allowed",
        artist_mbid="allowed",
        aliases=["mbid:allowed", "name:allowed"],
        score=70,
        raw_score=1.0,
    )

    shown = visible(
        db,
        int(user.id),
        [alias_row, tidal_row, owner_row, allowed_row],
        now=NOW,
    )

    assert [row.name for row in shown] == ["Allowed"]


def test_refresh_logs_sanitized_provider_error_without_traceback(
    db: Session, caplog: pytest.LogCaptureFixture
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])

    class ProviderBoom(RuntimeError):
        status_code = 503

    class FailingSource:
        name = "listenbrainz"

        def similar(
            self, seed: SeedArtist, limit: int = 50
        ) -> list[SimilarArtist]:
            del seed, limit
            raise ProviderBoom("secret token abc")

    with caplog.at_level(logging.WARNING, logger="musicbuddy.discovery.engine"):
        refresh(
            db,
            DiscoveryProviders(similar=[FailingSource()]),
            DiscoverySettings(),
            NOW,
            int(user.id),
        )

    assert "ProviderBoom status=503" in caplog.text
    assert "secret token" not in caplog.text
    assert "Traceback" not in caplog.text


def test_refresh_passes_heartbeat_as_favorites_on_page(db: Session) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])

    class RecordingFavorites:
        def __init__(self) -> None:
            self.on_page = None
            self.called = 0

        def favorites(
            self,
            user_id: int,
            on_page: object = None,
        ) -> list[tuple[str, str | None, str | None]]:
            del user_id
            self.called += 1
            self.on_page = on_page
            if callable(on_page):
                on_page()
            return []

    favorites = RecordingFavorites()
    heartbeats: list[int] = []
    refresh(
        db,
        DiscoveryProviders(
            similar=[FakeSimilarSource("listenbrainz", {"mbid:seed-1": []})],
            favorites=favorites,  # type: ignore[arg-type]
        ),
        DiscoverySettings(),
        NOW,
        int(user.id),
        heartbeat=lambda: heartbeats.append(1),
    )

    assert favorites.called >= 1
    assert callable(favorites.on_page)
    assert heartbeats


def test_refresh_preserves_feed_when_favorites_unavailable_for_favorites_only_user(
    db: Session,
) -> None:
    user = add_user(db)
    db.add(
        Recommendation(
            user_id=user.id,
            artist_key="tidal:fav-existing",
            name="Fav Existing",
            tidal_id="fav-existing",
            aliases=["tidal:fav-existing", "name:fav existing"],
            score=75,
            raw_score=1.2,
            explanation="Because Fav Existing is in your TIDAL favorites",
        )
    )
    db.commit()

    class FailingFavorites:
        def favorites(
            self,
            user_id: int,
            on_page: object = None,
        ) -> list[tuple[str, str | None, str | None]]:
            del user_id
            if callable(on_page):
                on_page()
            raise ProviderBlocked("tidal", NOW + timedelta(hours=1))

    result = refresh(
        db,
        DiscoveryProviders(
            similar=[FakeSimilarSource("lastfm", {})],
            favorites=FailingFavorites(),  # type: ignore[arg-type]
        ),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )
    db.commit()

    assert isinstance(result, RefreshResult)
    assert result.published is False
    assert "sources_unavailable" in result.warnings
    assert [row.name for row in result] == ["Fav Existing"]
    stored = db.scalars(
        select(Recommendation).where(Recommendation.user_id == user.id)
    ).all()
    assert [row.name for row in stored] == ["Fav Existing"]


def test_refresh_keeps_idless_same_name_candidate_separate_from_conflicting_mbids(
    db: Session,
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    source = FakeSimilarSource(
        "lastfm",
        {
            "mbid:seed-1": [
                SimilarArtist("Low", None, None, 0.4, "lastfm"),
                SimilarArtist("Low", "mbid-a", None, 0.8, "lastfm"),
                SimilarArtist("Low", "mbid-b", None, 0.6, "lastfm"),
            ]
        },
    )

    rows = refresh(
        db,
        DiscoveryProviders(similar=[source]),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )

    assert {row.artist_key for row in rows} == {
        "mbid:mbid-a",
        "mbid:mbid-b",
        "name:low",
    }


def test_refresh_exact_mbid_merges_conflicting_tidal_ids_and_drops_tidals(
    db: Session,
) -> None:
    user = add_user(db)
    add_listen(db, user=user, artist_name="Seed One", artist_mbids=["seed-1"])
    source = FakeSimilarSource(
        "listenbrainz",
        {
            "mbid:seed-1": [
                SimilarArtist("Shared", "mbid-x", "t-1", 0.6, "listenbrainz"),
                SimilarArtist("Shared", "mbid-x", "t-2", 0.8, "listenbrainz"),
            ]
        },
    )

    rows = refresh(
        db,
        DiscoveryProviders(similar=[source]),
        DiscoverySettings(),
        NOW,
        int(user.id),
    )
    db.commit()

    assert len(rows) == 1
    row = rows[0]
    assert row.artist_key == "mbid:mbid-x"
    assert row.artist_mbid == "mbid-x"
    assert row.tidal_id is None
    assert "tidal:t-1" not in row.aliases
    assert "tidal:t-2" not in row.aliases
    assert len(row.reasons) == 2
