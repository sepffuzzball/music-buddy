"""MusicBrainz release lookup normalization and fake tests."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

from musicbuddy.core import settings_store
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.providers.musicbrainz import FakeMusicBrainzProvider, MusicBrainzClient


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
