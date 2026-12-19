"""Tests for one-off listening history imports (SCR-01)."""

from __future__ import annotations

import hashlib
import json
import os
import zipfile
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import bootstrap_login, get_csrf, mutation_headers
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.datastructures import Headers

from musicbuddy.api import stats as stats_api
from musicbuddy.core import limiter
from musicbuddy.core.config import Settings
from musicbuddy.core.security import utcnow
from musicbuddy.db.listening import Listen, ListenObservation, RelayOutbox
from musicbuddy.db.models import User
from musicbuddy.db.music import Job, Link
from musicbuddy.db.session import create_engine_from_url, make_session_factory
from musicbuddy.jobs import control, dispatch
from musicbuddy.jobs import relay as relay_jobs
from musicbuddy.listening import imports as imports_mod
from musicbuddy.listening import rules
from musicbuddy.listening.imports import ListenImportError, import_file
from musicbuddy.main import create_app


@pytest.fixture
def db(database_url: str) -> Iterator[Session]:
    engine = create_engine_from_url(database_url)
    try:
        factory = make_session_factory(engine)
        with factory() as session:
            yield session
    finally:
        engine.dispose()


def add_user(db: Session, name: str = "Importer") -> User:
    user = User(
        name=name,
        role="member",
        theme="system",
        auth_source="bootstrap",
        username=name.lower(),
    )
    db.add(user)
    db.flush()
    return user


def add_relay_links(db: Session, user_id: int) -> None:
    db.add_all(
        [
            Link(
                key=f"relay:lastfm:{user_id}",
                user_id=user_id,
                secret="encrypted-lastfm",
                extra={"username": "lastfm-user"},
            ),
            Link(
                key=f"relay:listenbrainz:{user_id}",
                user_id=user_id,
                secret="encrypted-lb",
                extra={"username": "lb-user"},
            ),
        ]
    )
    db.flush()


def write_zip(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


def lb_listen(
    listened_at: int,
    *,
    artist: str = "Artist",
    track: str = "Track",
    release: str | None = "Album",
    additional: dict[str, Any] | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {"artist_name": artist, "track_name": track}
    if release is not None:
        metadata["release_name"] = release
    if additional:
        metadata["additional_info"] = additional
    return {"listened_at": listened_at, "track_metadata": metadata}


def test_import_listenbrainz_zip_members_and_fields(db: Session, tmp_path: Path) -> None:
    user = add_user(db)
    add_relay_links(db, int(user.id))
    lines = [
        json.dumps(
            lb_listen(
                1_700_000_000,
                artist="Artist One",
                track="Track One",
                release="Album One",
                additional={
                    "duration_ms": 123_456,
                    "recording_mbid": "rec-1",
                    "release_mbid": "rel-1",
                    "artist_mbids": ["art-1"],
                    "isrc": "ISRC1",
                },
            )
        ),
        json.dumps(
            lb_listen(
                1_700_000_100,
                artist="Artist Two",
                track="Track Two",
                release="Album Two",
            )
        ),
        "{not json",
        json.dumps(
            {
                "listened_at": 1_700_000_200,
                "track_metadata": {"artist_name": "Missing Track"},
            }
        ),
    ]
    archive = write_zip(
        tmp_path / "export.zip",
        {
            "listens/2023/11.jsonl": "\n".join(lines).encode("utf-8"),
            "metadata.json": b'{"export": true}',
            "README.txt": b"ignored",
        },
    )

    result = import_file(db, archive, int(user.id), "listenbrainz_zip")
    assert result == {"imported": 2, "skipped": 2, "duplicates": 0}

    rows = db.scalars(select(Listen).order_by(Listen.listened_at)).all()
    assert len(rows) == 2
    first, second = rows
    assert first.user_id == user.id
    assert first.source == "import_listenbrainz"
    assert first.client == "other"
    assert first.played_ms is None
    assert first.listened_at == datetime.fromtimestamp(1_700_000_000, tz=UTC)
    assert first.artist_name == "Artist One"
    assert first.track_name == "Track One"
    assert first.release_name == "Album One"
    assert first.duration_ms == 123_456
    assert first.recording_mbid == "rec-1"
    assert first.release_mbid == "rel-1"
    assert first.artist_mbids == ["art-1"]
    assert first.isrc == "ISRC1"
    assert second.source == "import_listenbrainz"
    assert second.duration_ms is None
    assert db.scalar(select(func.count(RelayOutbox.id))) == 0
    assert sorted(path.name for path in tmp_path.iterdir()) == ["export.zip"]


def test_import_listenbrainz_single_json_and_jsonl(db: Session, tmp_path: Path) -> None:
    user = add_user(db)
    json_path = tmp_path / "export.json"
    json_path.write_text(
        json.dumps(
            {
                "payload": {
                    "listens": [
                        lb_listen(1_700_100_000, artist="Json Artist", track="Json Track")
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    jsonl_path = tmp_path / "export.jsonl"
    jsonl_path.write_text(
        "\n".join(
            [
                json.dumps(
                    lb_listen(
                        1_700_200_000, artist="Jsonl Artist", track="Jsonl Track"
                    )
                ),
                json.dumps(
                    lb_listen(
                        1_700_300_000, artist="Jsonl Artist Two", track="Track Two"
                    )
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert import_file(db, json_path, int(user.id), "listenbrainz_zip") == {
        "imported": 1,
        "skipped": 0,
        "duplicates": 0,
    }
    assert import_file(db, jsonl_path, int(user.id), "listenbrainz_zip") == {
        "imported": 2,
        "skipped": 0,
        "duplicates": 0,
    }
    assert db.scalar(select(func.count(Listen.id))) == 3


def test_import_zip_rejects_bombs_and_path_traversal(
    db: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    valid = json.dumps(lb_listen(1_700_000_000)).encode("utf-8")

    monkeypatch.setattr(imports_mod, "MAX_ZIP_MEMBER_UNCOMPRESSED", 100)
    huge_member = write_zip(
        tmp_path / "member-too-big.zip",
        {"listens/2023/11.jsonl": b"x" * 101},
    )
    with pytest.raises(ListenImportError):
        import_file(db, huge_member, int(user.id), "listenbrainz_zip")

    monkeypatch.setattr(imports_mod, "MAX_ZIP_MEMBER_UNCOMPRESSED", 1024)
    monkeypatch.setattr(imports_mod, "MAX_ZIP_TOTAL_UNCOMPRESSED", 10)
    huge_total = write_zip(
        tmp_path / "total-too-big.zip",
        {"listens/2023/11.jsonl": valid, "listens/2023/12.jsonl": valid},
    )
    with pytest.raises(ListenImportError):
        import_file(db, huge_total, int(user.id), "listenbrainz_zip")

    monkeypatch.setattr(imports_mod, "MAX_ZIP_TOTAL_UNCOMPRESSED", 1024 * 1024)
    monkeypatch.setattr(imports_mod, "MAX_ZIP_MEMBERS", 2)
    too_many = write_zip(
        tmp_path / "too-many.zip",
        {
            "listens/2023/10.jsonl": valid,
            "listens/2023/11.jsonl": valid,
            "listens/2023/12.jsonl": valid,
        },
    )
    with pytest.raises(ListenImportError):
        import_file(db, too_many, int(user.id), "listenbrainz_zip")

    for name in (
        "../evil.jsonl",
        "/absolute.jsonl",
        "listens/../../evil.jsonl",
        "listens\\evil.jsonl",
    ):
        traversal = write_zip(
            tmp_path / f"traversal-{abs(hash(name))}.zip",
            {name: valid, "listens/2023/11.jsonl": valid},
        )
        with pytest.raises(ListenImportError):
            import_file(db, traversal, int(user.id), "listenbrainz_zip")


def test_import_lastfm_csv_headerless_dedupe_and_not_relayed(
    db: Session, tmp_path: Path
) -> None:
    user = add_user(db)
    add_relay_links(db, int(user.id))
    path = tmp_path / "lastfm.csv"
    path.write_text(
        'Artist One,Album One,Track One,"31 Jan 2020 12:34"\n'
        'Artist Two,,Track Two,"01 Feb 2020 00:05"\n'
        "bad row\n",
        encoding="utf-8",
    )

    first = import_file(db, path, int(user.id), "lastfm_csv")
    assert first == {"imported": 2, "skipped": 1, "duplicates": 0}
    rows = db.scalars(select(Listen).order_by(Listen.listened_at)).all()
    assert len(rows) == 2
    assert rows[0].source == "import_lastfm"
    assert rows[0].client == "other"
    assert rows[0].played_ms is None
    assert rows[0].user_id == user.id
    assert rows[0].artist_name == "Artist One"
    assert rows[0].track_name == "Track One"
    assert rows[0].release_name == "Album One"
    assert rows[0].listened_at == datetime(2020, 1, 31, 12, 34, tzinfo=UTC)
    assert rows[1].release_name is None
    assert rows[1].listened_at == datetime(2020, 2, 1, 0, 5, tzinfo=UTC)
    assert db.scalar(select(func.count(RelayOutbox.id))) == 0

    second = import_file(db, path, int(user.id), "lastfm_csv")
    assert second == {"imported": 0, "skipped": 1, "duplicates": 2}
    assert db.scalar(select(func.count(Listen.id))) == 2
    assert db.scalar(select(func.count(RelayOutbox.id))) == 0


def test_import_lastfm_csv_headered_with_mbids(db: Session, tmp_path: Path) -> None:
    user = add_user(db)
    path = tmp_path / "lastfm-headed.csv"
    path.write_text(
        "uts,artist,album,track,track_mbid,album_mbid,artist_mbid,isrc\n"
        "1700000000,Artist One,Album One,Track One,rec-1,rel-1,art-1,ISRC1\n"
        "not-a-date,Artist Two,Album Two,Track Two,,,,\n",
        encoding="utf-8",
    )

    result = import_file(db, path, int(user.id), "lastfm_csv")
    assert result == {"imported": 1, "skipped": 1, "duplicates": 0}
    row = db.scalar(select(Listen))
    assert row is not None
    assert row.source == "import_lastfm"
    assert row.client == "other"
    assert row.artist_name == "Artist One"
    assert row.track_name == "Track One"
    assert row.release_name == "Album One"
    assert row.listened_at == datetime.fromtimestamp(1_700_000_000, tz=UTC)
    assert row.recording_mbid == "rec-1"
    assert row.release_mbid == "rel-1"
    assert row.artist_mbids == ["art-1"]
    assert row.isrc == "ISRC1"


def test_import_api_upload_validation_and_staging(
    database_url: str,
    settings_factory: Any,
    fake_provider: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    staging = tmp_path / "staging"
    app = create_app(
        settings_factory(staging_path=str(staging)),
        plex_provider=fake_provider,
    )
    content = b'Artist One,Album One,Track One,"31 Jan 2020 12:34"\n'
    with TestClient(app) as client:
        login = bootstrap_login(client)
        assert login.status_code == 200, login.text
        csrf = get_csrf(client)
        headers = mutation_headers(csrf)

        no_csrf = client.post(
            "/api/listens/import",
            data={"format": "lastfm_csv"},
            files={"file": ("history.csv", content, "text/csv")},
        )
        assert no_csrf.status_code == 403

        valid = client.post(
            "/api/listens/import",
            data={"format": "lastfm_csv"},
            files={"file": ("history.csv", content, "text/csv")},
            headers=headers,
        )
        assert valid.status_code == 202, valid.text
        body = valid.json()
        assert set(body) == {"id"}
        job_id = int(body["id"])
        with app.state.session_factory() as db:
            job = db.get(Job, job_id)
            assert job is not None
            assert job.kind == "listen_import"
            assert job.status == "queued"
            assert job.user_id is not None
            payload = job.payload
            assert payload["format"] == "lastfm_csv"
            assert payload["user_id"] == job.user_id
            staged = Path(payload["path"])
            assert staged.parent == staging / "imports"
            assert staged.suffix == ".csv"
            assert staged.read_bytes() == content

        bad_format = client.post(
            "/api/listens/import",
            data={"format": "mp3"},
            files={"file": ("history.bin", b"data", "application/octet-stream")},
            headers=headers,
        )
        assert bad_format.status_code == 422
        assert (
            bad_format.json()["detail"]
            == "format must be listenbrainz_zip or lastfm_csv"
        )

        empty = client.post(
            "/api/listens/import",
            data={"format": "listenbrainz_zip"},
            files={"file": ("empty.zip", b"", "application/zip")},
            headers=headers,
        )
        assert empty.status_code == 422
        assert empty.json()["detail"] == "That file is empty"

        monkeypatch.setattr(stats_api, "IMPORT_MAX_BYTES", 10)
        too_big = client.post(
            "/api/listens/import",
            data={"format": "lastfm_csv"},
            files={"file": ("big.csv", b"0123456789X", "text/csv")},
            headers=headers,
        )
        assert too_big.status_code == 413
        assert too_big.json()["detail"] == "That file is over 200 MiB"

        staged_files = sorted((staging / "imports").iterdir())
        assert len(staged_files) == 1
        assert staged_files[0].name == staged.name


class _FakeRequest:
    def __init__(
        self,
        headers: dict[str, str],
        chunks: list[bytes],
        settings: Settings,
    ) -> None:
        self.headers = Headers(headers)
        self._chunks = chunks
        self.app = SimpleNamespace(state=SimpleNamespace(settings=settings))
        self.consumed = 0

    async def stream(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.consumed += 1
            yield chunk


def make_import_job(
    db: Session,
    path: Path,
    user_id: int,
    *,
    attempts: int = 0,
) -> Job:
    job = Job(
        kind="listen_import",
        user_id=None,
        status="running",
        priority=0,
        payload={
            "path": str(path),
            "user_id": user_id,
            "format": "listenbrainz_zip",
        },
        extra={},
        progress=0,
        attempts=attempts,
        claim_token="claim-1",
        started_at=utcnow(),
        heartbeat_at=utcnow(),
        next_run=utcnow(),
    )
    db.add(job)
    db.commit()
    return job


def test_import_jsonl_skips_oversize_lines(
    db: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    monkeypatch.setattr(imports_mod, "MAX_JSONL_LINE_BYTES", 300)
    small_one = json.dumps(
        lb_listen(1_700_000_000, track="Small One")
    )
    oversize = json.dumps(
        lb_listen(1_700_000_100, track="X" * 400)
    )
    small_two = json.dumps(
        lb_listen(1_700_000_200, track="Small Two")
    )
    assert len(small_one.encode("utf-8")) <= 300
    assert len(oversize.encode("utf-8")) > 300
    content = "\n".join([small_one, oversize, small_two]) + "\n"

    archive = write_zip(
        tmp_path / "export.zip",
        {"listens/2023/11.jsonl": content.encode("utf-8")},
    )
    result = import_file(db, archive, int(user.id), "listenbrainz_zip")
    assert result == {"imported": 2, "skipped": 1, "duplicates": 0}
    tracks = db.scalars(select(Listen.track_name).order_by(Listen.listened_at)).all()
    assert tracks == ["Small One", "Small Two"]

    other = add_user(db, "Other Importer")
    plain_one = json.dumps(
        lb_listen(1_710_000_000, track="Plain One")
    )
    plain_oversize = json.dumps(
        lb_listen(1_710_000_100, track="Y" * 400)
    )
    plain_two = json.dumps(
        lb_listen(1_710_000_200, track="Plain Two")
    )
    plain_content = "\n".join([plain_one, plain_oversize, plain_two]) + "\n"
    plain = tmp_path / "export.jsonl"
    plain.write_text(plain_content, encoding="utf-8")
    plain_result = import_file(db, plain, int(other.id), "listenbrainz_zip")
    assert plain_result == {"imported": 2, "skipped": 1, "duplicates": 0}


def test_import_single_json_over_cap_rejected_with_zip_hint(
    db: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    monkeypatch.setattr(imports_mod, "MAX_SINGLE_JSON_BYTES", 256)
    payload = json.dumps(
        [lb_listen(1_700_000_000, track="T" * 200)]
    )
    assert len(payload.encode("utf-8")) > 256

    json_path = tmp_path / "export.json"
    json_path.write_text(payload, encoding="utf-8")
    with pytest.raises(ListenImportError) as exc:
        import_file(db, json_path, int(user.id), "listenbrainz_zip")
    assert "zip export" in str(exc.value)

    archive = write_zip(
        tmp_path / "export.zip",
        {"listens/2023/11.json": payload.encode("utf-8")},
    )
    with pytest.raises(ListenImportError) as zipped:
        import_file(db, archive, int(user.id), "listenbrainz_zip")
    assert "zip export" in str(zipped.value)

    jsonl_path = tmp_path / "export.jsonl"
    jsonl_path.write_text(payload, encoding="utf-8")
    jsonl_result = import_file(db, jsonl_path, int(user.id), "listenbrainz_zip")
    assert jsonl_result == {"imported": 1, "skipped": 0, "duplicates": 0}


async def test_import_upload_rejects_over_cap_while_streaming(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    staging = tmp_path / "staging"
    settings = settings_factory(staging_path=str(staging))
    user = add_user(db)
    monkeypatch.setattr(stats_api, "IMPORT_MAX_BYTES", 100)
    monkeypatch.setattr(stats_api, "IMPORT_MULTIPART_OVERHEAD", 250)

    declared = _FakeRequest(
        {
            "content-type": "multipart/form-data; boundary=b",
            "content-length": "351",
        },
        [b"unused"],
        settings,
    )
    with pytest.raises(HTTPException) as declared_exc:
        await stats_api.import_listens(declared, db, user)
    assert declared_exc.value.status_code == 413
    assert declared.consumed == 0
    assert not (staging / "imports").exists()

    prefix = (
        b"--b\r\n"
        b'Content-Disposition: form-data; name="format"\r\n\r\n'
        b"lastfm_csv\r\n"
        b"--b\r\n"
        b'Content-Disposition: form-data; name="file"; '
        b'filename="history.csv"\r\n'
        b"Content-Type: text/csv\r\n\r\n"
    )
    chunks = [prefix] + [b"x" * 10 for _ in range(12)] + [b"\r\n--b--\r\n"]
    chunked = _FakeRequest(
        {"content-type": "multipart/form-data; boundary=b"},
        chunks,
        settings,
    )
    with pytest.raises(HTTPException) as chunked_exc:
        await stats_api.import_listens(chunked, db, user)
    assert chunked_exc.value.status_code == 413
    assert chunked.consumed < len(chunks)
    imports_dir = staging / "imports"
    assert imports_dir.is_dir()
    assert list(imports_dir.iterdir()) == []

    monkeypatch.setattr(stats_api, "IMPORT_MAX_BYTES", 1000)
    monkeypatch.setattr(stats_api, "IMPORT_MULTIPART_OVERHEAD", 50)
    total_chunks = [prefix] + [b"x" * 100 for _ in range(10)] + [b"\r\n--b--\r\n"]
    total_capped = _FakeRequest(
        {"content-type": "multipart/form-data; boundary=b"},
        total_chunks,
        settings,
    )
    with pytest.raises(HTTPException) as total_exc:
        await stats_api.import_listens(total_capped, db, user)
    assert total_exc.value.status_code == 413
    assert total_capped.consumed < len(total_chunks)
    assert list(imports_dir.iterdir()) == []


@pytest.mark.parametrize(
    "body",
    [
        b"--b\r\n"
        b'Content-Disposition: form-data; name="format"\r\n\r\n'
        b"lastfm_csv\r\n"
        b"--b\r\n"
        b'Content-Disposition: form-data; name="file"; filename="a.csv"\r\n'
        b"Content-Type: text/csv\r\n\r\n"
        b"a\r\n"
        b"--b\r\n"
        b'Content-Disposition: form-data; name="file"; filename="b.csv"\r\n'
        b"Content-Type: text/csv\r\n\r\n"
        b"b\r\n--b--\r\n",
        b"--b\r\n"
        b'Content-Disposition: form-data; name="format"\r\n\r\n'
        b"lastfm_csv\r\n"
        b"--b\r\n"
        b'Content-Disposition: form-data; name="format"\r\n\r\n'
        b"lastfm_csv\r\n"
        b"--b\r\n"
        b'Content-Disposition: form-data; name="format"\r\n\r\n'
        b"lastfm_csv\r\n"
        b"--b\r\n"
        b'Content-Disposition: form-data; name="format"\r\n\r\n'
        b"lastfm_csv\r\n"
        b"--b\r\n"
        b'Content-Disposition: form-data; name="file"; filename="a.csv"\r\n'
        b"Content-Type: text/csv\r\n\r\n"
        b"a\r\n--b--\r\n",
        b"--b\r\n"
        b'Content-Disposition: form-data; name="format"\r\n'
        b"X-Large: " + b"a" * 20000 + b"\r\n\r\n"
        b"lastfm_csv\r\n--b--\r\n",
    ],
    ids=["second-file", "too-many-parts", "large-header"],
)
async def test_import_upload_bounds_malformed_multipart(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
    body: bytes,
) -> None:
    staging = tmp_path / "staging"
    settings = settings_factory(staging_path=str(staging))
    user = add_user(db)
    request = _FakeRequest(
        {"content-type": "multipart/form-data; boundary=b"},
        [body],
        settings,
    )
    with pytest.raises(HTTPException) as exc:
        await stats_api.import_listens(request, db, user)
    assert exc.value.status_code == 422
    assert exc.value.detail == "Invalid multipart form"
    assert list((staging / "imports").iterdir()) == []


def test_listen_import_handler_keeps_file_on_any_failure(
    db: Session,
    settings: Settings,
    tmp_path: Path,
) -> None:
    user = add_user(db)
    retry_path = tmp_path / "retry.zip"
    retry_path.write_bytes(b"not a zip")
    retry_job = make_import_job(db, retry_path, int(user.id), attempts=1)
    with pytest.raises(ListenImportError):
        relay_jobs.handle(db, retry_job, settings)
    assert retry_path.exists()

    terminal_path = tmp_path / "terminal.zip"
    terminal_path.write_bytes(b"not a zip")
    terminal_job = make_import_job(
        db,
        terminal_path,
        int(user.id),
        attempts=dispatch.MAX_ATTEMPTS,
    )
    with pytest.raises(ListenImportError):
        relay_jobs.handle(db, terminal_job, settings)
    assert terminal_path.exists()


def test_listen_import_job_keeps_file_on_defer_pause_and_shutdown(
    db: Session,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)

    def blocked(*args: Any, **kwargs: Any) -> None:
        raise limiter.ProviderBlocked(
            "listenbrainz", utcnow() + timedelta(minutes=1)
        )

    monkeypatch.setattr(relay_jobs, "import_file", blocked)
    blocked_path = tmp_path / "blocked.zip"
    blocked_path.write_bytes(b"data")
    blocked_job = make_import_job(
        db,
        blocked_path,
        int(user.id),
        attempts=dispatch.MAX_ATTEMPTS,
    )
    with pytest.raises(limiter.ProviderBlocked):
        relay_jobs.handle(db, blocked_job, settings)
    assert blocked_path.exists()

    def paused(*args: Any, **kwargs: Any) -> None:
        raise control.JobStopped("paused")

    monkeypatch.setattr(relay_jobs, "import_file", paused)
    paused_path = tmp_path / "paused.zip"
    paused_path.write_bytes(b"data")
    paused_job = make_import_job(db, paused_path, int(user.id), attempts=1)
    with pytest.raises(control.JobStopped):
        relay_jobs.handle(db, paused_job, settings)
    assert paused_path.exists()

    def shutdown(*args: Any, **kwargs: Any) -> None:
        raise control.ShutdownRequested()

    monkeypatch.setattr(relay_jobs, "import_file", shutdown)
    shutdown_path = tmp_path / "shutdown.zip"
    shutdown_path.write_bytes(b"data")
    shutdown_job = make_import_job(db, shutdown_path, int(user.id), attempts=1)
    with pytest.raises(control.ShutdownRequested):
        relay_jobs.handle(db, shutdown_job, settings)
    assert shutdown_path.exists()


def test_listen_import_handler_keeps_file_when_cancelled(
    db: Session,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)

    def cancelled(*args: Any, **kwargs: Any) -> None:
        raise control.JobStopped("cancelled")

    monkeypatch.setattr(relay_jobs, "import_file", cancelled)
    path = tmp_path / "cancelled.zip"
    path.write_bytes(b"data")
    job = make_import_job(db, path, int(user.id), attempts=1)
    with pytest.raises(control.JobStopped):
        relay_jobs.handle(db, job, settings)
    assert path.exists()


def test_import_event_keys_are_user_scoped_and_hashed(
    db: Session, tmp_path: Path
) -> None:
    first = add_user(db, "First")
    second = add_user(db, "Second")
    path = tmp_path / "history.csv"
    path.write_text(
        'Artist One,Album One,Track One,"31 Jan 2020 12:34"\n',
        encoding="utf-8",
    )
    assert import_file(db, path, int(first.id), "lastfm_csv") == {
        "imported": 1,
        "skipped": 0,
        "duplicates": 0,
    }
    assert import_file(db, path, int(first.id), "lastfm_csv") == {
        "imported": 0,
        "skipped": 0,
        "duplicates": 1,
    }
    assert import_file(db, path, int(second.id), "lastfm_csv") == {
        "imported": 1,
        "skipped": 0,
        "duplicates": 0,
    }
    digest = hashlib.sha256(
        f"{rules.normalize_text('Artist One')}|"
        f"{rules.normalize_text('Track One')}".encode()
    ).hexdigest()[:32]
    epoch = int(datetime(2020, 1, 31, 12, 34, tzinfo=UTC).timestamp())
    expected = {
        f"import:{first.id}:lastfm_csv:{epoch}:{digest}",
        f"import:{second.id}:lastfm_csv:{epoch}:{digest}",
    }
    keys = set(db.scalars(select(ListenObservation.event_key)).all())
    assert keys == expected
    assert all(len(key) < 100 for key in keys)


def test_listen_import_file_is_removed_by_dispatch_after_done_commit(
    db: Session,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = add_user(db)
    path = tmp_path / "history.jsonl"
    path.write_text(
        json.dumps(lb_listen(1_700_000_000, track="Commit Track")) + "\n",
        encoding="utf-8",
    )
    job = make_import_job(db, path, int(user.id), attempts=0)
    job.status = "queued"
    job.claim_token = None
    job.started_at = None
    job.next_run = utcnow()
    db.commit()
    job_id = int(job.id)
    original_cleanup = relay_jobs.cleanup_import_file
    observed: list[tuple[bool, str | None]] = []

    def cleanup_after_done(job_arg: Job) -> None:
        db.expire_all()
        row = db.get(Job, int(job_arg.id))
        observed.append((path.exists(), row.status if row is not None else None))
        original_cleanup(job_arg)

    monkeypatch.setattr(relay_jobs, "cleanup_import_file", cleanup_after_done)

    assert dispatch.run_next(settings) is True

    assert observed == [(True, "done")]
    assert not path.exists()
    db.expire_all()
    stored = db.get(Job, job_id)
    assert stored is not None
    assert stored.status == "done"
    assert stored.extra["imported"] == 1


def test_relay_handler_sweeps_old_staged_import_files(
    db: Session,
    settings_factory: Any,
    tmp_path: Path,
) -> None:
    staging = tmp_path / "staging"
    imports_dir = staging / "imports"
    imports_dir.mkdir(parents=True)
    settings = settings_factory(staging_path=str(staging))
    user = add_user(db)

    terminal_path = imports_dir / "terminal.csv"
    missing_path = imports_dir / "missing.csv"
    active_path = imports_dir / "active.csv"
    paused_path = imports_dir / "paused.csv"
    recent_path = imports_dir / "recent.csv"
    for path in (terminal_path, missing_path, active_path, paused_path, recent_path):
        path.write_bytes(b"data")
    old = (utcnow() - timedelta(hours=2)).timestamp()
    for path in (terminal_path, missing_path, active_path, paused_path):
        os.utime(path, (old, old))

    db.add_all(
        [
            Job(
                kind="listen_import",
                user_id=int(user.id),
                status="done",
                priority=0,
                payload={"path": str(terminal_path)},
                extra={},
                progress=100,
                attempts=1,
            ),
            Job(
                kind="listen_import",
                user_id=int(user.id),
                status="queued",
                priority=0,
                payload={"path": str(active_path)},
                extra={},
                progress=0,
                attempts=0,
            ),
            Job(
                kind="listen_import",
                user_id=int(user.id),
                status="paused",
                priority=0,
                payload={"path": str(paused_path)},
                extra={},
                progress=0,
                attempts=0,
            ),
            Job(
                kind="listen_import",
                user_id=int(user.id),
                status="done",
                priority=0,
                payload={"path": str(recent_path)},
                extra={},
                progress=100,
                attempts=1,
            ),
        ]
    )
    relay_job = Job(
        kind="relay_listens",
        user_id=int(user.id),
        status="running",
        priority=0,
        payload={},
        extra={},
        progress=0,
        attempts=1,
        claim_token="sweep-claim",
        started_at=utcnow(),
        heartbeat_at=utcnow(),
        next_run=utcnow(),
    )
    db.add(relay_job)
    db.commit()

    relay_jobs.handle(db, relay_job, settings)

    assert not terminal_path.exists()
    assert not missing_path.exists()
    assert active_path.exists()
    assert paused_path.exists()
    assert recent_path.exists()


@pytest.mark.parametrize("initial_status", ["queued", "paused"])
def test_api_cancel_listen_import_deletes_staged_file(
    database_url: str,
    settings_factory: Any,
    fake_provider: Any,
    tmp_path: Path,
    initial_status: str,
) -> None:
    staging = tmp_path / "staging"
    imports_dir = staging / "imports"
    imports_dir.mkdir(parents=True)
    staged = imports_dir / "upload.csv"
    staged.write_text(
        'Artist One,Album One,Track One,"31 Jan 2020 12:34"\n',
        encoding="utf-8",
    )
    app = create_app(
        settings_factory(staging_path=str(staging)),
        plex_provider=fake_provider,
    )
    with TestClient(app) as client:
        login = bootstrap_login(client)
        assert login.status_code == 200, login.text
        csrf = get_csrf(client)
        headers = mutation_headers(csrf)
        with app.state.session_factory() as db:
            admin = db.scalar(select(User))
            assert admin is not None
            job = Job(
                kind="listen_import",
                user_id=int(admin.id),
                status=initial_status,
                priority=0,
                payload={
                    "path": str(staged),
                    "user_id": int(admin.id),
                    "format": "lastfm_csv",
                },
                extra={},
                progress=0,
                attempts=0,
            )
            db.add(job)
            db.flush()
            job_id = int(job.id)
            db.commit()
        response = client.post(f"/api/jobs/{job_id}/cancel", headers=headers)
        assert response.status_code == 200, response.text
        assert response.json() == {"id": job_id}
        assert not staged.exists()
        with app.state.session_factory() as db:
            row = db.get(Job, job_id)
            assert row is not None
            assert row.status == "cancelled"
            assert row.finished_at is not None


@pytest.mark.parametrize("initial_status", ["failed", "cancelled", "done"])
def test_api_retry_terminal_listen_import_is_rejected_without_staged_file(
    database_url: str,
    settings_factory: Any,
    fake_provider: Any,
    tmp_path: Path,
    initial_status: str,
) -> None:
    staging = tmp_path / "staging"
    missing = staging / "imports" / "missing.csv"
    app = create_app(
        settings_factory(staging_path=str(staging)),
        plex_provider=fake_provider,
    )
    with TestClient(app) as client:
        login = bootstrap_login(client)
        assert login.status_code == 200, login.text
        csrf = get_csrf(client)
        headers = mutation_headers(csrf)
        with app.state.session_factory() as db:
            admin = db.scalar(select(User))
            assert admin is not None
            job = Job(
                kind="listen_import",
                user_id=int(admin.id),
                status=initial_status,
                priority=0,
                payload={
                    "path": str(missing),
                    "user_id": int(admin.id),
                    "format": "lastfm_csv",
                },
                extra={},
                progress=42,
                attempts=2,
                error="Import failed",
                finished_at=utcnow(),
            )
            db.add(job)
            db.flush()
            job_id = int(job.id)
            db.commit()
        response = client.post(f"/api/jobs/{job_id}/retry", headers=headers)
        assert response.status_code == 409
        assert response.json() == {
            "detail": "Upload the file again to retry this import."
        }
        with app.state.session_factory() as db:
            row = db.get(Job, job_id)
            assert row is not None
            assert row.status == initial_status
            assert row.progress == 42
            assert row.attempts == 2
            assert row.error == "Import failed"
            assert row.finished_at is not None


@pytest.mark.parametrize("initial_status", ["failed", "cancelled", "done"])
def test_api_retry_terminal_listen_import_is_rejected_with_staged_file(
    database_url: str,
    settings_factory: Any,
    fake_provider: Any,
    tmp_path: Path,
    initial_status: str,
) -> None:
    staging = tmp_path / "staging"
    imports_dir = staging / "imports"
    imports_dir.mkdir(parents=True)
    staged = imports_dir / "upload.csv"
    staged.write_text(
        'Artist One,Album One,Track One,"31 Jan 2020 12:34"\n',
        encoding="utf-8",
    )
    app = create_app(
        settings_factory(staging_path=str(staging)),
        plex_provider=fake_provider,
    )
    with TestClient(app) as client:
        login = bootstrap_login(client)
        assert login.status_code == 200, login.text
        csrf = get_csrf(client)
        headers = mutation_headers(csrf)
        with app.state.session_factory() as db:
            admin = db.scalar(select(User))
            assert admin is not None
            job = Job(
                kind="listen_import",
                user_id=int(admin.id),
                status=initial_status,
                priority=0,
                payload={
                    "path": str(staged),
                    "user_id": int(admin.id),
                    "format": "lastfm_csv",
                },
                extra={},
                progress=42,
                attempts=2,
                error="Import failed",
                finished_at=utcnow(),
            )
            db.add(job)
            db.flush()
            job_id = int(job.id)
            db.commit()
        response = client.post(f"/api/jobs/{job_id}/retry", headers=headers)
        assert response.status_code == 409
        assert response.json() == {
            "detail": "Upload the file again to retry this import."
        }
        with app.state.session_factory() as db:
            row = db.get(Job, job_id)
            assert row is not None
            assert row.status == initial_status
            assert row.progress == 42
            assert row.attempts == 2
            assert row.error == "Import failed"
            assert row.finished_at is not None
            assert staged.exists()


def test_api_retry_between_terminal_commit_and_cleanup_is_rejected(
    database_url: str,
    settings_factory: Any,
    fake_provider: Any,
    tmp_path: Path,
) -> None:
    staging = tmp_path / "staging"
    imports_dir = staging / "imports"
    imports_dir.mkdir(parents=True)
    staged = imports_dir / "upload.csv"
    staged.write_text(
        'Artist One,Album One,Track One,"31 Jan 2020 12:34"\n',
        encoding="utf-8",
    )
    app = create_app(
        settings_factory(staging_path=str(staging)),
        plex_provider=fake_provider,
    )
    with TestClient(app) as client:
        login = bootstrap_login(client)
        assert login.status_code == 200, login.text
        csrf = get_csrf(client)
        headers = mutation_headers(csrf)
        with app.state.session_factory() as db:
            admin = db.scalar(select(User))
            assert admin is not None
            job = Job(
                kind="listen_import",
                user_id=int(admin.id),
                status="failed",
                priority=0,
                payload={
                    "path": str(staged),
                    "user_id": int(admin.id),
                    "format": "lastfm_csv",
                },
                extra={},
                progress=100,
                attempts=dispatch.MAX_ATTEMPTS,
                error="Import failed",
                finished_at=utcnow(),
            )
            db.add(job)
            db.flush()
            job_id = int(job.id)
            db.commit()
        assert staged.exists()
        response = client.post(f"/api/jobs/{job_id}/retry", headers=headers)
        assert response.status_code == 409
        assert response.json() == {
            "detail": "Upload the file again to retry this import."
        }
        assert staged.exists()
        with app.state.session_factory() as db:
            row = db.get(Job, job_id)
            assert row is not None
            assert row.status == "failed"
            assert row.attempts == dispatch.MAX_ATTEMPTS
            dispatch._run_terminal_hook(row)
        assert not staged.exists()
