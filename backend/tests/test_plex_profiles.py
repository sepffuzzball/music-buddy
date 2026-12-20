"""Tests for automatic listening-profile provisioning during Plex account sync."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from musicbuddy.db.listening import Listen, PlexAccount
from musicbuddy.db.models import User
from musicbuddy.db.music import Job
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.jobs import listening
from musicbuddy.providers.plex.fake_history import FakePlexHistoryProvider

BASE_TIME = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def listening_settings(settings_factory: Any, **overrides: Any) -> Any:
    values: dict[str, Any] = {
        "plex_url": "http://plex.test:32400",
        "plex_token": "secret-token",
        "plex_section": "1",
        "library_path": "/library",
        "plex_library_path": "/data/media",
    }
    values.update(overrides)
    return settings_factory(**values)


def make_job(db: Session) -> Job:
    job = Job(
        kind="plex_accounts_sync",
        user_id=None,
        status="running",
        priority=0,
        payload={},
        extra={},
        progress=0,
        attempts=1,
        claim_token="test-token",
    )
    db.add(job)
    db.commit()
    return job


def add_listen(db: Session, server_account_id: int) -> Listen:
    row = Listen(
        user_id=None,
        server_account_id=server_account_id,
        listened_at=BASE_TIME,
        source="plex_history",
        client="plex",
        artist_name="Artist",
        track_name="Track",
        release_name=None,
        recording_mbid=None,
        artist_mbids=[],
        release_mbid=None,
        isrc=None,
        tidal_id=None,
        plex_rating_key="1",
        track_id=None,
        artist_id=None,
        match_status="pending",
        sources=["plex_history"],
        extra={},
    )
    db.add(row)
    db.flush()
    return row


def users_by_plex_id(db: Session) -> dict[int, User]:
    rows = db.scalars(select(User).order_by(User.id)).all()
    return {
        int(row.plex_account_id): row
        for row in rows
        if row.plex_account_id is not None
    }


def test_first_sync_provisions_home_users_and_verified_owner_without_history(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    fake = FakePlexHistoryProvider()
    fake.add_home_user(20, "Alice", username="alice")
    fake.add_home_user(30, "", username="bobby")
    fake.add_home_user(50, "", username="")
    fake.set_owner(10, "Owner Name")
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db)

    listening.handle(db, job, settings)

    profiles = users_by_plex_id(db)
    assert set(profiles) == {10, 20, 30, 50}
    assert profiles[10].name == "Owner Name"
    assert profiles[20].name == "Alice"
    assert profiles[30].name == "bobby"
    assert profiles[50].name == "50"
    for profile in profiles.values():
        assert profile.role == "member"
        assert profile.auth_source == "plex"
        assert profile.theme == "system"
        assert profile.disabled is False
        assert profile.username is None
        assert profile.password_hash is None
        assert profile.plex_token_encrypted is None
        assert profile.plex_login_granted is False
    assert db.scalars(select(PlexAccount)).all() == []


def test_resync_is_idempotent_and_preserves_existing_provisioned_rows(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    fake = FakePlexHistoryProvider()
    fake.add_home_user(20, "Alice", username="alice")
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    listening.handle(db, make_job(db), settings)

    profiles = users_by_plex_id(db)
    first = profiles[20]
    first_id = first.id
    first.name = "Custom Name"
    first.role = "admin"
    first.theme = "dark"
    first.username = "custom"
    db.commit()

    fake.users = []
    fake.add_home_user(20, "Renamed Alice", username="renamed")
    listening.handle(db, make_job(db), settings)

    rows = db.scalars(select(User).order_by(User.id)).all()
    assert len(rows) == 1
    profile = rows[0]
    assert profile.id == first_id
    assert profile.plex_account_id == 20
    assert profile.name == "Custom Name"
    assert profile.role == "admin"
    assert profile.theme == "dark"
    assert profile.username == "custom"


def test_duplicate_home_users_and_same_display_names_are_not_duplicated_by_name(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    fake = FakePlexHistoryProvider()
    fake.add_home_user(20, "Alice", username="alice-one")
    fake.add_home_user(20, "Alice Duplicate", username="alice-two")
    fake.add_home_user(21, "Alice", username="alice-three")
    fake.set_owner(20, "Alice Owner")
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db)

    listening.handle(db, job, settings)

    profiles = users_by_plex_id(db)
    assert set(profiles) == {20, 21}
    assert profiles[20].name == "Alice"
    assert profiles[21].name == "Alice"
    assert len(db.scalars(select(User)).all()) == 2


def test_owner_guest_mapping_and_unresolved_server_accounts(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    fake = FakePlexHistoryProvider()
    fake.add_account(1, "Server Owner")
    fake.add_account(2, "alice")
    fake.add_account(3, "Nobody")
    fake.add_home_user(10, "Owner", username="owner")
    fake.add_home_user(20, "Alice", username="alice")
    fake.set_owner(10, "Owner")
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db)

    listening.handle(db, job, settings)

    profiles = users_by_plex_id(db)
    assert set(profiles) == {10, 20}
    accounts = {
        account.server_account_id: account
        for account in db.scalars(select(PlexAccount)).all()
    }
    assert set(accounts) == {1, 2, 3}
    assert accounts[1].plex_account_id == 10
    assert accounts[1].user_id == profiles[10].id
    assert accounts[2].plex_account_id == 20
    assert accounts[2].user_id == profiles[20].id
    assert accounts[3].plex_account_id is None
    assert accounts[3].user_id is None
    warnings = job.extra.get("warnings")
    assert isinstance(warnings, list)
    assert any("No plex.tv user matched" in text for text in warnings)


def test_owner_verification_is_required_even_when_home_name_matches(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    fake = FakePlexHistoryProvider()
    fake.add_account(1, "Owner")
    fake.add_account(2, "viewer")
    fake.add_home_user(10, "Owner", username="owner")
    fake.add_home_user(20, "Viewer", username="viewer")
    fake.set_owner(None)
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db)

    listening.handle(db, job, settings)

    accounts = {
        account.server_account_id: account
        for account in db.scalars(select(PlexAccount)).all()
    }
    assert accounts[1].plex_account_id is None
    assert accounts[1].user_id is None
    assert accounts[2].plex_account_id == 20
    assert accounts[2].user_id is not None


def test_manual_mapping_manual_unmap_and_ambiguous_mapping_are_preserved(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    manual_user = User(
        id=None,
        name="Manual",
        role="member",
        theme="system",
        auth_source="bootstrap",
        username="manual",
    )
    db.add(manual_user)
    db.flush()
    db.add_all(
        [
            PlexAccount(
                server_account_id=2,
                name="Wrong Name",
                plex_account_id=999,
                user_id=manual_user.id,
                mapping="manual",
            ),
            PlexAccount(
                server_account_id=3,
                name="Manual Unmap",
                plex_account_id=None,
                user_id=None,
                mapping="manual",
            ),
        ]
    )
    ambiguous_listen = add_listen(db, 4)
    db.commit()

    fake = FakePlexHistoryProvider()
    fake.add_account(2, "Alice")
    fake.add_account(3, "Bob")
    fake.add_account(4, "dup")
    fake.add_account(5, "dup-b")
    fake.add_home_user(20, "Alice", username="alice")
    fake.add_home_user(21, "First", username="dup")
    fake.add_home_user(22, "Second", username="DUP")
    fake.add_home_user(23, "Unique", username="dup-b")
    fake.set_owner(None)
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db)

    listening.handle(db, job, settings)

    profiles = users_by_plex_id(db)
    assert set(profiles) == {20, 21, 22, 23}
    accounts = {
        account.server_account_id: account
        for account in db.scalars(select(PlexAccount)).all()
    }
    assert accounts[2].mapping == "manual"
    assert accounts[2].name == "Wrong Name"
    assert accounts[2].plex_account_id == 999
    assert accounts[2].user_id == manual_user.id
    assert accounts[3].mapping == "manual"
    assert accounts[3].plex_account_id is None
    assert accounts[3].user_id is None
    assert accounts[4].plex_account_id is None
    assert accounts[4].user_id is None
    assert accounts[5].plex_account_id == 23
    assert accounts[5].user_id == profiles[23].id
    db.refresh(ambiguous_listen)
    assert ambiguous_listen.user_id is None
    warnings = job.extra.get("warnings")
    assert isinstance(warnings, list)
    assert any("Ambiguous" in text for text in warnings)


def test_prior_unattributed_listens_are_attributed_to_provisioned_profile(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    prior_listen = add_listen(db, 2)
    db.commit()

    fake = FakePlexHistoryProvider()
    fake.add_account(1, "Server Owner")
    fake.add_account(2, "Alice")
    fake.add_home_user(10, "Owner", username="owner")
    fake.add_home_user(20, "Alice", username="alice")
    fake.set_owner(10, "Owner")
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db)

    listening.handle(db, job, settings)

    profiles = users_by_plex_id(db)
    account = db.scalar(
        select(PlexAccount).where(PlexAccount.server_account_id == 2)
    )
    assert account is not None
    assert account.user_id == profiles[20].id
    db.refresh(prior_listen)
    assert prior_listen.user_id == profiles[20].id


def test_existing_granted_and_disabled_users_are_unchanged_and_disabled_not_attributed(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    granted = User(
        name="Granted Owner",
        role="admin",
        theme="tokyo-night",
        auth_source="plex",
        username="granted",
        password_hash="hash-value",
        plex_account_id=10,
        plex_token_encrypted="encrypted-token",
        disabled=False,
    )
    granted.plex_login_granted = True
    disabled = User(
        name="Disabled Alice",
        role="member",
        theme="light",
        auth_source="plex",
        username="disabled",
        plex_account_id=20,
        disabled=True,
    )
    disabled.plex_login_granted = True
    db.add_all([granted, disabled])
    db.flush()
    disabled_listen = add_listen(db, 2)
    db.commit()

    fake = FakePlexHistoryProvider()
    fake.add_account(1, "Server Owner")
    fake.add_account(2, "Alice")
    fake.add_home_user(10, "New Owner Name", username="new-owner")
    fake.add_home_user(20, "New Alice Name", username="alice")
    fake.set_owner(10, "New Owner Name")
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db)

    listening.handle(db, job, settings)

    db.refresh(granted)
    assert granted.name == "Granted Owner"
    assert granted.role == "admin"
    assert granted.theme == "tokyo-night"
    assert granted.username == "granted"
    assert granted.password_hash == "hash-value"
    assert granted.plex_token_encrypted == "encrypted-token"
    assert granted.disabled is False
    assert granted.plex_login_granted is True

    db.refresh(disabled)
    assert disabled.name == "Disabled Alice"
    assert disabled.theme == "light"
    assert disabled.username == "disabled"
    assert disabled.disabled is True
    assert disabled.plex_login_granted is True

    profiles = users_by_plex_id(db)
    assert set(profiles) == {10, 20}
    accounts = {
        account.server_account_id: account
        for account in db.scalars(select(PlexAccount)).all()
    }
    assert accounts[1].user_id == granted.id
    assert accounts[2].plex_account_id == 20
    assert accounts[2].user_id is None
    db.refresh(disabled_listen)
    assert disabled_listen.user_id is None


def test_invalid_plex_ids_are_ignored_and_server_account_zero_is_unmapped(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    fake = FakePlexHistoryProvider()
    fake.add_account(0, "System")
    fake.add_account(1, "Owner")
    fake.accounts.append({"id": True, "name": "Boolean"})
    fake.users.extend(
        [
            {"plex_account_id": True, "name": "Bool", "username": "bool"},
            {"plex_account_id": 20.5, "name": "Fraction", "username": "fraction"},
            {"plex_account_id": -5, "name": "Negative", "username": "negative"},
            {"plex_account_id": 0, "name": "Zero", "username": "zero"},
            {"plex_account_id": "12", "name": "String Id", "username": "string"},
            {"plex_account_id": 13.0, "name": "Whole Float", "username": "float"},
            {"plex_account_id": "abc", "name": "Not Numeric", "username": "abc"},
        ]
    )
    fake.owner_info = {"plex_account_id": 0, "name": "Owner Zero"}
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db)

    listening.handle(db, job, settings)

    profiles = users_by_plex_id(db)
    assert set(profiles) == {12, 13}
    accounts = {
        account.server_account_id: account
        for account in db.scalars(select(PlexAccount)).all()
    }
    assert set(accounts) == {0, 1}
    assert accounts[0].plex_account_id is None
    assert accounts[0].user_id is None
    assert accounts[1].plex_account_id is None
    assert accounts[1].user_id is None


def test_server_account_zero_does_not_auto_map_by_name_but_preserves_manual(
    db: Session, settings_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = listening_settings(settings_factory)
    manual_user = User(
        name="Manual Zero",
        role="member",
        theme="system",
        auth_source="bootstrap",
        username="manual-zero",
    )
    db.add(manual_user)
    db.flush()
    db.add(
        PlexAccount(
            server_account_id=0,
            name="System",
            plex_account_id=77,
            user_id=manual_user.id,
            mapping="manual",
        )
    )
    db.commit()

    fake = FakePlexHistoryProvider()
    fake.add_account(0, "Alice")
    fake.add_account(2, "Alice")
    fake.add_home_user(20, "Alice", username="alice")
    fake.set_owner(None)
    monkeypatch.setattr(listening, "history_provider_for", lambda settings_arg: fake)
    job = make_job(db)

    listening.handle(db, job, settings)

    profiles = users_by_plex_id(db)
    assert set(profiles) == {20}
    accounts = {
        account.server_account_id: account
        for account in db.scalars(select(PlexAccount)).all()
    }
    assert accounts[0].mapping == "manual"
    assert accounts[0].plex_account_id == 77
    assert accounts[0].user_id == manual_user.id
    assert accounts[2].plex_account_id == 20
    assert accounts[2].user_id == profiles[20].id
