"""MusicBrainz release lookup normalization and fake tests."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

from musicbuddy.core import settings_store
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.providers.musicbrainz import (
    FakeMusicBrainzProvider,
    MusicBrainzClient,
    MusicBrainzProviderError,
)


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def test_release_requests_isrcs_and_preserves_recording_isrcs(
    db: Session, settings_factory: Any
) -> None:
    settings = settings_factory(musicbrainz_url="https://musicbrainz.test")
    settings_store.update(db, {"musicbrainz_rps": 100.0})
    requests: list[httpx.Request] = []
    clock = {"now": 1000.0}

    def fake_sleep(seconds: float) -> None:
        clock["now"] += float(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "rel-1",
                "title": "Album",
                "media": [
                    {
                        "position": 1,
                        "tracks": [
                            {
                                "position": 1,
                                "number": "1",
                                "title": "Track One",
                                "recording": {
                                    "id": "rec-1",
                                    "title": "Track One",
                                    "length": 180000,
                                    "isrcs": [
                                        "USAAA2400001",
                                        "USAAA2400002",
                                    ],
                                },
                            }
                        ],
                    }
                ],
            },
        )

    client = MusicBrainzClient(
        db,
        settings,
        transport=httpx.MockTransport(handler),
        sleep=fake_sleep,
        now=lambda: clock["now"],
    )
    try:
        release = client.release("rel-1")
    finally:
        client.close()

    assert release is not None
    assert len(requests) == 1
    request = requests[0]
    assert request.url.path == "/ws/2/release/rel-1"
    incs = set(str(request.url.params.get("inc", "")).split("+"))
    assert {"recordings", "artist-credits", "isrcs"} <= incs
    media = release["media"]
    assert media[0]["position"] == 1
    track = media[0]["tracks"][0]
    assert track["position"] == 1
    assert track["number"] == "1"
    assert track["title"] == "Track One"
    assert track["mbid"] == "rec-1"
    assert track["isrcs"] == ["USAAA2400001", "USAAA2400002"]
    assert track["length"] == 180.0


def test_fake_release_preserves_recording_isrcs() -> None:
    fixture_isrcs = ["USAAA2400001", "USAAA2400002"]
    nested_isrcs = ["USAAA2400003"]
    fake = FakeMusicBrainzProvider(
        releases_by_mbid={
            "rel-1": {
                "title": "Album",
                "media": [
                    {
                        "position": 1,
                        "tracks": [
                            {
                                "position": 1,
                                "number": "1",
                                "title": "Track One",
                                "mbid": "rec-1",
                                "isrcs": fixture_isrcs,
                                "recording": {
                                    "id": "rec-1",
                                    "title": "Track One",
                                    "isrcs": nested_isrcs,
                                },
                            }
                        ],
                    }
                ],
            }
        }
    )

    release = fake.release("rel-1")
    assert release is not None
    track = release["media"][0]["tracks"][0]
    assert track["isrcs"] == ["USAAA2400001", "USAAA2400002"]
    assert track["recording"]["isrcs"] == ["USAAA2400003"]

    track["isrcs"].append("MUTATED")
    track["recording"]["isrcs"].append("MUTATED")
    assert fixture_isrcs == ["USAAA2400001", "USAAA2400002"]
    assert nested_isrcs == ["USAAA2400003"]


def test_client_retries_503_then_succeeds_with_backoff(
    db: Session, settings_factory: Any
) -> None:
    settings = settings_factory(musicbrainz_url="https://musicbrainz.test")
    settings_store.update(db, {"musicbrainz_rps": 100.0})
    requests: list[httpx.Request] = []
    sleeps: list[float] = []
    clock = {"now": 1000.0}

    def fake_sleep(seconds: float) -> None:
        sleeps.append(float(seconds))
        clock["now"] += float(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(503, text="busy")
        return httpx.Response(
            200,
            json={
                "recordings": [
                    {
                        "id": "rec-1",
                        "title": "Track",
                        "artist-credit": [{"name": "Artist"}],
                    }
                ]
            },
        )

    client = MusicBrainzClient(
        db,
        settings,
        transport=httpx.MockTransport(handler),
        sleep=fake_sleep,
        now=lambda: clock["now"],
    )
    try:
        match = client.match_recording(
            isrc="USAAA2400001",
            title="Track",
            artist="Artist",
            duration=200.0,
        )
    finally:
        client.close()

    assert match.mbid == "rec-1"
    assert len(requests) == 2
    assert len(sleeps) == 1
    assert 2.0 <= sleeps[0] <= 2.5


def test_client_honors_retry_after_and_caps_it(
    db: Session, settings_factory: Any
) -> None:
    settings = settings_factory(musicbrainz_url="https://musicbrainz.test")
    settings_store.update(db, {"musicbrainz_rps": 100.0})
    calls: dict[str, int] = {}
    sleeps: list[float] = []
    clock = {"now": 1000.0}

    def fake_sleep(seconds: float) -> None:
        sleeps.append(float(seconds))
        clock["now"] += float(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        query = str(request.url.params.get("query", ""))
        calls[query] = calls.get(query, 0) + 1
        if calls[query] == 1:
            if "USAAA2400010" in query:
                return httpx.Response(429, headers={"Retry-After": "7"})
            return httpx.Response(429, headers={"Retry-After": "120"})
        return httpx.Response(
            200,
            json={
                "recordings": [
                    {
                        "id": "rec-retry-after",
                        "title": "Track",
                        "artist-credit": [{"name": "Artist"}],
                    }
                ]
            },
        )

    client = MusicBrainzClient(
        db,
        settings,
        transport=httpx.MockTransport(handler),
        sleep=fake_sleep,
        now=lambda: clock["now"],
    )
    try:
        first = client.match_recording(
            isrc="USAAA2400010",
            title="Track",
            artist="Artist",
            duration=None,
        )
        second = client.match_recording(
            isrc="USAAA2400011",
            title="Track",
            artist="Artist",
            duration=None,
        )
    finally:
        client.close()

    assert first.mbid == "rec-retry-after"
    assert second.mbid == "rec-retry-after"
    retry_waits = [sleep for sleep in sleeps if sleep >= 1.0]
    assert len(retry_waits) == 2
    assert 7.0 <= retry_waits[0] <= 7.5
    assert 60.0 <= retry_waits[1] <= 60.5


def test_client_raises_after_four_retries_of_503(
    db: Session, settings_factory: Any
) -> None:
    settings = settings_factory(musicbrainz_url="https://musicbrainz.test")
    settings_store.update(db, {"musicbrainz_rps": 100.0})
    requests: list[httpx.Request] = []
    sleeps: list[float] = []
    clock = {"now": 1000.0}

    def fake_sleep(seconds: float) -> None:
        sleeps.append(float(seconds))
        clock["now"] += float(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503, text="unavailable")

    client = MusicBrainzClient(
        db,
        settings,
        transport=httpx.MockTransport(handler),
        sleep=fake_sleep,
        now=lambda: clock["now"],
    )
    try:
        with pytest.raises(MusicBrainzProviderError) as excinfo:
            client.match_recording(
                isrc="USAAA2400020",
                title="Track",
                artist="Artist",
                duration=None,
            )
    finally:
        client.close()

    assert "503" in str(excinfo.value)
    assert "after 5 attempts" in str(excinfo.value)
    assert len(requests) == 5
    assert len(sleeps) == 4
    for sleep, expected in zip(sleeps, (2.0, 4.0, 8.0, 16.0), strict=True):
        assert expected <= sleep <= expected + 0.5


def test_client_retries_timeout_and_connect_errors(
    db: Session, settings_factory: Any
) -> None:
    settings = settings_factory(musicbrainz_url="https://musicbrainz.test")
    settings_store.update(db, {"musicbrainz_rps": 100.0})
    requests: list[httpx.Request] = []
    sleeps: list[float] = []
    clock = {"now": 1000.0}

    def fake_sleep(seconds: float) -> None:
        sleeps.append(float(seconds))
        clock["now"] += float(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            raise httpx.ConnectError("unreachable", request=request)
        if len(requests) == 2:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(
            200,
            json={
                "recordings": [
                    {
                        "id": "rec-network-retry",
                        "title": "Track",
                        "artist-credit": [{"name": "Artist"}],
                    }
                ]
            },
        )

    client = MusicBrainzClient(
        db,
        settings,
        transport=httpx.MockTransport(handler),
        sleep=fake_sleep,
        now=lambda: clock["now"],
    )
    try:
        match = client.match_recording(
            isrc="USAAA2400030",
            title="Track",
            artist="Artist",
            duration=None,
        )
    finally:
        client.close()

    assert match.mbid == "rec-network-retry"
    assert len(requests) == 3
    assert len(sleeps) == 2
    assert 2.0 <= sleeps[0] <= 2.5
    assert 4.0 <= sleeps[1] <= 4.5
