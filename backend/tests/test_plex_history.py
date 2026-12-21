"""Tests for the Plex history provider and its fake (INT-08, INT-10, USR-01)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from musicbuddy.providers.plex.fake_history import FakePlexHistoryProvider
from musicbuddy.providers.plex.history import (
    PlexApiHistoryProvider,
    PlexHistoryProvider,
    history_provider_for,
)

EARLIER = datetime(2026, 2, 1, 11, 0, tzinfo=UTC)
LATER = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)


def _track(
    *,
    rating_key: int,
    account_id: int = 2,
    viewed_at: datetime = EARLIER,
    title: str = "History Song",
    album: str = "History Album",
    artist: str = "History Artist",
    duration: int = 180_000,
    guids: list[str] | None = None,
    section_id: int = 5,
    kind: str = "track",
    history_key: str | None = None,
) -> Any:
    return SimpleNamespace(
        type=kind,
        accountID=account_id,
        viewedAt=viewed_at,
        ratingKey=rating_key,
        historyKey=history_key,
        title=title,
        parentTitle=album,
        grandparentTitle=artist,
        originalTitle=artist,
        duration=duration,
        guids=[SimpleNamespace(id=guid) for guid in (guids or [])],
        guid=None,
        librarySectionID=section_id,
    )


def _provider(server: Any) -> PlexApiHistoryProvider:
    provider = PlexApiHistoryProvider(
        url="http://plex.test:32400",
        token="secret-token",
        section="5",
    )
    provider._server = server
    return provider


def test_history_maps_tracks_oldest_first_and_pages_by_section() -> None:
    calls: list[dict[str, Any]] = []
    newer = _track(
        rating_key=101,
        account_id=3,
        viewed_at=LATER,
        title="Newer",
        guids=["mbid://recording-new", "isrc://USNEW0000001"],
        history_key="/status/sessions/history/202",
    )
    older = _track(
        rating_key=100,
        account_id=2,
        viewed_at=EARLIER,
        title="Older",
        guids=["mbid://recording-old"],
        history_key="/status/sessions/history/101",
    )
    movie = _track(rating_key=999, viewed_at=LATER, kind="movie")

    class FakeServer:
        def history(self, **kwargs: Any) -> list[Any]:
            calls.append(kwargs)
            return [newer, movie, older]

    since = EARLIER - timedelta(hours=1)
    items = _provider(FakeServer()).history(since)

    assert calls == [{"mindate": since, "librarySectionID": "5"}]
    assert [item["rating_key"] for item in items] == ["100", "101"]
    assert items[0] == {
        "account_id": 2,
        "viewed_at": EARLIER,
        "rating_key": "100",
        "history_key": "/status/sessions/history/101",
        "title": "Older",
        "album": "History Album",
        "artist": "History Artist",
        "duration_ms": 180_000,
        "guids": ["mbid://recording-old"],
        "library_section_id": 5,
    }
    assert items[1]["guids"] == ["mbid://recording-new", "isrc://USNEW0000001"]
    assert items[1]["history_key"] == "/status/sessions/history/202"
    assert items[1]["viewed_at"] == LATER


def test_history_includes_server_machine_identifier() -> None:
    class FakeServer:
        machineIdentifier = "server-abc"

        def history(self, **kwargs: Any) -> list[Any]:
            del kwargs
            return [
                _track(
                    rating_key=100,
                    history_key="/status/sessions/history/100",
                )
            ]

    items = _provider(FakeServer()).history(None)
    assert items[0]["machine_identifier"] == "server-abc"
    assert items[0]["history_key"] == "/status/sessions/history/100"


def test_history_without_since_omits_mindate() -> None:
    calls: list[dict[str, Any]] = []

    class FakeServer:
        def history(self, **kwargs: Any) -> list[Any]:
            calls.append(kwargs)
            return []

    assert _provider(FakeServer()).history(None) == []
    assert calls == [{"librarySectionID": "5"}]


def test_system_accounts_and_users_include_home_and_shared_with_server_access() -> None:
    class FakeServer:
        machineIdentifier = "server-1"

        def systemAccounts(self) -> list[Any]:
            return [
                SimpleNamespace(id=1, name="Owner"),
                SimpleNamespace(id=2, name="Alice"),
            ]

        def myPlexAccount(self) -> Any:
            def users() -> list[Any]:
                return [
                    SimpleNamespace(id=20, title="Alice", username="alice"),
                    SimpleNamespace(
                        id=30,
                        title="Friend",
                        username="friend",
                        home=False,
                        servers=[SimpleNamespace(machineIdentifier="server-1")],
                    ),
                    SimpleNamespace(
                        id=40,
                        title="Other Friend",
                        username="other_friend",
                        home=False,
                        servers=[SimpleNamespace(machineIdentifier="other-server")],
                    ),
                    SimpleNamespace(id=10, title="Owner", username="owner"),
                ]

            def resources() -> list[Any]:
                return [
                    SimpleNamespace(
                        machineIdentifier="server-1", owned=True, name="My Plex"
                    )
                ]

            return SimpleNamespace(
                id=10,
                title="Owner",
                username="owner",
                users=users,
                resources=resources,
            )

    provider = _provider(FakeServer())
    assert provider.system_accounts() == [
        {"id": 1, "name": "Owner"},
        {"id": 2, "name": "Alice"},
    ]
    assert provider.home_users() == [
        {"plex_account_id": 10, "name": "Owner", "username": "owner", "thumb": None},
        {"plex_account_id": 20, "name": "Alice", "username": "alice", "thumb": None},
        {"plex_account_id": 30, "name": "Friend", "username": "friend", "thumb": None},
    ]
    assert provider.owner() == {
        "plex_account_id": 10,
        "name": "Owner",
        "thumb": None,
    }


def test_owner_is_unmapped_when_server_resource_is_not_owned() -> None:
    class FakeServer:
        machineIdentifier = "server-1"

        def myPlexAccount(self) -> Any:
            def resources() -> list[Any]:
                return [
                    SimpleNamespace(
                        machineIdentifier="server-1", owned=False, ownerId=55
                    )
                ]

            return SimpleNamespace(id=10, title="Shared Viewer", resources=resources)

    provider = _provider(FakeServer())
    assert provider.owner() is None


def test_owner_matches_resource_by_client_identifier() -> None:
    class FakeServer:
        machineIdentifier = "server-1"

        def myPlexAccount(self) -> Any:
            def resources() -> list[Any]:
                return [
                    SimpleNamespace(clientIdentifier="server-1", owned=True),
                ]

            return SimpleNamespace(id=10, title="Owner", resources=resources)

    provider = _provider(FakeServer())
    assert provider.owner() == {
        "plex_account_id": 10,
        "name": "Owner",
        "thumb": None,
    }


def test_history_provider_for_requires_configuration(settings_factory: Any) -> None:
    assert history_provider_for(settings_factory()) is None
    configured = history_provider_for(
        settings_factory(
            plex_url="http://plex.test:32400",
            plex_token="secret-token",
            plex_section="5",
        )
    )
    assert configured is not None
    assert isinstance(configured, PlexHistoryProvider)


def test_fake_history_filters_since_and_sorts() -> None:
    fake = FakePlexHistoryProvider()
    fake.add_history(rating_key="2", viewed_at=LATER)
    fake.add_history(rating_key="1", viewed_at=EARLIER)
    fake.add_history(rating_key="0", viewed_at=EARLIER - timedelta(hours=2))
    fake.add_account(1, "Owner")
    fake.add_home_user(10, "Owner", username="owner")
    fake.set_owner(10, "Owner")

    items = fake.history(EARLIER - timedelta(minutes=30))
    assert [item["rating_key"] for item in items] == ["1", "2"]
    assert items[0]["history_key"] == f"1:{int(EARLIER.timestamp())}"
    assert items[1]["history_key"] == f"2:{int(LATER.timestamp())}"
    assert fake.history_calls == [EARLIER - timedelta(minutes=30)]
    assert fake.system_accounts() == [{"id": 1, "name": "Owner"}]
    assert fake.home_users() == [
        {"plex_account_id": 10, "name": "Owner", "username": "owner", "thumb": None}
    ]
    assert fake.owner() == {
        "plex_account_id": 10,
        "name": "Owner",
        "thumb": None,
    }
