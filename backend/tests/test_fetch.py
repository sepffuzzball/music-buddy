from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

from musicbuddy.core import fetch
from musicbuddy.core.fetch import (
    ARTWORK_HOSTS,
    FetchRejected,
    fetch_bytes,
    stream_to_file,
)
from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.db.music import ProviderState
from musicbuddy.db.session import create_engine_from_url

PUBLIC_IP = "93.184.216.34"


@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch) -> Any:
    mapping: dict[str, tuple[str, ...]] = {}

    def resolve_host(host: str, port: int) -> tuple[str, ...]:
        return mapping.get(host, (PUBLIC_IP,))

    monkeypatch.setattr(fetch, "resolve_host", resolve_host)
    return mapping


class ChunkStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self) -> Any:
        yield from self._chunks

    def close(self) -> None:
        return None


def _client(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_fetch_rejects_redirect_to_private_ip_and_validates_before_request(
    resolver: dict[str, tuple[str, ...]],
) -> None:
    resolver["private.example.test"] = ("10.0.0.5",)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            302, headers={"Location": "https://private.example.test/secret"}
        )

    client = _client(handler)
    try:
        with pytest.raises(FetchRejected, match="non-public"):
            fetch_bytes(
                "https://cdn.example.test/start",
                allowed_hosts=("example.test",),
                max_bytes=1024,
                client=client,
            )
    finally:
        client.close()
    assert seen == ["https://cdn.example.test/start"]


def test_fetch_rejects_non_allowlisted_hosts_and_suffix_confusion(
    resolver: dict[str, tuple[str, ...]],
) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=b"ok")

    client = _client(handler)
    try:
        for url in (
            "https://other.example.test/file",
            "https://allowed.test.evil.example/file",
            "https://keyallowed.test/file",
        ):
            with pytest.raises(FetchRejected, match="not allowed"):
                fetch_bytes(
                    url,
                    allowed_hosts=("allowed.test",),
                    max_bytes=1024,
                    client=client,
                )
        assert seen == []
    finally:
        client.close()


def test_fetch_rejects_http_and_local_paths(
    resolver: dict[str, tuple[str, ...]],
) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=b"ok")

    client = _client(handler)
    try:
        for url in (
            "http://resources.tidal.com/images/a.jpg",
            "file:///etc/passwd",
            "/etc/passwd",
            "resources.tidal.com/images/a.jpg",
        ):
            with pytest.raises(FetchRejected, match="HTTPS"):
                fetch_bytes(
                    url,
                    allowed_hosts=ARTWORK_HOSTS,
                    max_bytes=1024,
                    client=client,
                )
        assert seen == []
    finally:
        client.close()


def test_fetch_accepts_allowlisted_subdomains_and_artwork_hosts(
    resolver: dict[str, tuple[str, ...]],
) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=b"art")

    client = _client(handler)
    try:
        assert ARTWORK_HOSTS == (
            "resources.tidal.com",
            "coverartarchive.org",
            "archive.org",
        )
        body = fetch_bytes(
            "https://resources.tidal.com/images/x/640.jpg",
            allowed_hosts=ARTWORK_HOSTS,
            max_bytes=16,
            client=client,
        )
        assert body == b"art"
        body = fetch_bytes(
            "https://ia800.archive.org/cover.jpg",
            allowed_hosts=ARTWORK_HOSTS,
            max_bytes=16,
            client=client,
        )
        assert body == b"art"
    finally:
        client.close()
    assert seen == [
        "https://resources.tidal.com/images/x/640.jpg",
        "https://ia800.archive.org/cover.jpg",
    ]


def test_fetch_rejects_oversize_content_length_and_streamed_body(
    resolver: dict[str, tuple[str, ...]],
) -> None:
    def length_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"12345")

    client = _client(length_handler)
    try:
        with pytest.raises(FetchRejected, match="size limit"):
            fetch_bytes(
                "https://resources.tidal.com/a.jpg",
                allowed_hosts=ARTWORK_HOSTS,
                max_bytes=4,
                client=client,
            )
    finally:
        client.close()

    def chunk_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=ChunkStream([b"abc", b"def"]))

    client = _client(chunk_handler)
    try:
        with pytest.raises(FetchRejected, match="size limit"):
            fetch_bytes(
                "https://resources.tidal.com/a.jpg",
                allowed_hosts=ARTWORK_HOSTS,
                max_bytes=5,
                client=client,
            )
    finally:
        client.close()


def test_fetch_follows_redirects_manually_with_hop_validation(
    resolver: dict[str, tuple[str, ...]],
) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if str(request.url) == "https://a.example.test/start":
            return httpx.Response(
                301, headers={"Location": "https://b.example.test/final"}
            )
        return httpx.Response(200, content=b"done")

    client = _client(handler)
    try:
        assert (
            fetch_bytes(
                "https://a.example.test/start",
                allowed_hosts=("example.test",),
                max_bytes=16,
                client=client,
            )
            == b"done"
        )
    finally:
        client.close()
    assert seen == [
        "https://a.example.test/start",
        "https://b.example.test/final",
    ]

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302, headers={"Location": "https://evil.example/out"}
        )

    client = _client(redirect_handler)
    try:
        with pytest.raises(FetchRejected, match="not allowed"):
            fetch_bytes(
                "https://a.example.test/start",
                allowed_hosts=("example.test",),
                max_bytes=16,
                client=client,
            )
    finally:
        client.close()


def test_fetch_admits_every_redirect_hop(
    tmp_path: Path, resolver: dict[str, tuple[str, ...]]
) -> None:
    seen: list[str] = []
    admissions: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        if url == "https://a.example.test/start":
            return httpx.Response(
                302, headers={"Location": "https://b.example.test/middle"}
            )
        if url == "https://b.example.test/middle":
            return httpx.Response(
                301, headers={"Location": "https://c.example.test/final"}
            )
        return httpx.Response(200, content=b"done")

    client = _client(handler)
    try:
        body = fetch_bytes(
            "https://a.example.test/start",
            allowed_hosts=("example.test",),
            max_bytes=16,
            client=client,
            admit=lambda: admissions.append("admit"),
        )
        assert body == b"done"
        assert seen == [
            "https://a.example.test/start",
            "https://b.example.test/middle",
            "https://c.example.test/final",
        ]
        assert admissions == ["admit", "admit", "admit"]

        admissions.clear()
        target = tmp_path / "hop.flac"
        seen.clear()
        identity = stream_to_file(
            "https://a.example.test/start",
            target,
            allowed_hosts=("example.test",),
            max_bytes=16,
            client=client,
            admit=lambda: admissions.append("admit"),
        )
        assert identity == ""
        assert target.read_bytes() == b"done"
        assert len(seen) == 3
        assert admissions == ["admit", "admit", "admit"]
    finally:
        client.close()


def test_fetch_rejects_too_many_redirects(
    resolver: dict[str, tuple[str, ...]],
) -> None:
    count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        return httpx.Response(
            302, headers={"Location": f"https://cdn.example.test/{count}"}
        )

    client = _client(handler)
    try:
        with pytest.raises(FetchRejected, match="Too many redirects"):
            fetch_bytes(
                "https://cdn.example.test/0",
                allowed_hosts=("example.test",),
                max_bytes=16,
                client=client,
            )
    finally:
        client.close()
    assert count == 6


def test_fetch_rejects_non_global_resolved_address_and_dns_failure(
    resolver: dict[str, tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver["mixed.example.test"] = (PUBLIC_IP, "192.168.1.2")
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(200, content=b"ok")

    client = _client(handler)
    try:
        with pytest.raises(FetchRejected, match="non-public"):
            fetch_bytes(
                "https://mixed.example.test/x",
                allowed_hosts=("example.test",),
                max_bytes=16,
                client=client,
            )
    finally:
        client.close()
    assert requested == []

    def broken_resolver(host: str, port: int) -> tuple[str, ...]:
        raise FetchRejected(f"Unable to resolve host {host}")

    monkeypatch.setattr(fetch, "resolve_host", broken_resolver)
    client = _client(handler)
    try:
        with pytest.raises(FetchRejected, match="Unable to resolve"):
            fetch_bytes(
                "https://cdn.example.test/x",
                allowed_hosts=("example.test",),
                max_bytes=16,
                client=client,
            )
    finally:
        client.close()


def test_stream_to_file_resumes_with_range_and_identity(
    tmp_path: Path, resolver: dict[str, tuple[str, ...]]
) -> None:
    url = "https://resources.tidal.com/track.flac"
    target = tmp_path / "track.flac"

    def initial(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"ETag": "etag-1"}, content=b"hello")

    client = _client(initial)
    try:
        identity = stream_to_file(
            url,
            target,
            allowed_hosts=ARTWORK_HOSTS,
            max_bytes=64,
            client=client,
        )
    finally:
        client.close()
    assert identity == "etag-1"
    assert target.read_bytes() == b"hello"

    seen: list[tuple[str | None, str]] = []

    def resume(request: httpx.Request) -> httpx.Response:
        seen.append((request.headers.get("range"), str(request.url)))
        return httpx.Response(
            206,
            headers={
                "ETag": "etag-1",
                "Content-Range": "bytes 5-9/10",
            },
            content=b"world",
        )

    client = _client(resume)
    try:
        identity = stream_to_file(
            url,
            target,
            allowed_hosts=ARTWORK_HOSTS,
            max_bytes=64,
            offset=5,
            expected_identity="etag-1",
            client=client,
        )
    finally:
        client.close()
    assert identity == "etag-1"
    assert seen == [("bytes=5-", url)]
    assert target.read_bytes() == b"helloworld"


def test_stream_to_file_rejects_resume_identity_mismatch_and_range_errors(
    tmp_path: Path, resolver: dict[str, tuple[str, ...]]
) -> None:
    url = "https://resources.tidal.com/track.flac"
    target = tmp_path / "track.flac"
    target.write_bytes(b"hello")

    def mismatch(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("range") == "bytes=5-"
        return httpx.Response(
            206,
            headers={
                "ETag": "etag-2",
                "Content-Range": "bytes 5-9/10",
            },
            content=b"world",
        )

    client = _client(mismatch)
    try:
        with pytest.raises(FetchRejected, match="identity changed"):
            stream_to_file(
                url,
                target,
                allowed_hosts=ARTWORK_HOSTS,
                max_bytes=64,
                offset=5,
                expected_identity="etag-1",
                client=client,
            )
        assert target.read_bytes() == b"hello"
        with pytest.raises(FetchRejected, match="missing"):
            stream_to_file(
                url,
                tmp_path / "missing.flac",
                allowed_hosts=ARTWORK_HOSTS,
                max_bytes=64,
                offset=5,
                expected_identity="etag-1",
                client=client,
            )
    finally:
        client.close()

    def bad_range(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            206,
            headers={"ETag": "etag-1", "Content-Range": "bytes 0-4/10"},
            content=b"world",
        )

    client = _client(bad_range)
    try:
        with pytest.raises(FetchRejected, match="Content-Range"):
            stream_to_file(
                url,
                target,
                allowed_hosts=ARTWORK_HOSTS,
                max_bytes=64,
                offset=5,
                expected_identity="etag-1",
                client=client,
            )
        assert target.read_bytes() == b"hello"
    finally:
        client.close()

    def wrong_status(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"ETag": "etag-1"}, content=b"world")

    client = _client(wrong_status)
    try:
        with pytest.raises(FetchRejected, match="range"):
            stream_to_file(
                url,
                target,
                allowed_hosts=ARTWORK_HOSTS,
                max_bytes=64,
                offset=5,
                expected_identity="etag-1",
                client=client,
            )
        assert target.read_bytes() == b"hello"
    finally:
        client.close()


def test_stream_to_file_uses_last_modified_and_content_length_identity(
    tmp_path: Path, resolver: dict[str, tuple[str, ...]]
) -> None:
    target = tmp_path / "track.flac"
    last_modified = "Wed, 21 Oct 2015 07:28:00 GMT"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Last-Modified": last_modified},
            content=b"hello",
        )

    client = _client(handler)
    try:
        identity = stream_to_file(
            "https://resources.tidal.com/track.flac",
            target,
            allowed_hosts=ARTWORK_HOSTS,
            max_bytes=64,
            client=client,
        )
    finally:
        client.close()
    assert identity == f"{last_modified}|5"


def test_stream_to_file_rejects_oversize_and_http(
    tmp_path: Path, resolver: dict[str, tuple[str, ...]]
) -> None:
    target = tmp_path / "track.flac"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"123456")

    client = _client(handler)
    try:
        with pytest.raises(FetchRejected, match="size limit"):
            stream_to_file(
                "https://resources.tidal.com/track.flac",
                target,
                allowed_hosts=ARTWORK_HOSTS,
                max_bytes=5,
                client=client,
            )
        with pytest.raises(FetchRejected, match="HTTPS"):
            stream_to_file(
                "http://resources.tidal.com/track.flac",
                target,
                allowed_hosts=ARTWORK_HOSTS,
                max_bytes=5,
                client=client,
            )
    finally:
        client.close()


class RecordingThrottle:
    def __init__(self) -> None:
        self.consumed: list[int] = []

    def consume(self, n: int) -> None:
        self.consumed.append(n)


def test_fetch_helpers_apply_throttle_per_chunk(
    tmp_path: Path, resolver: dict[str, tuple[str, ...]]
) -> None:
    def chunk_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=ChunkStream([b"ab", b"cd"]))

    throttle = RecordingThrottle()
    client = _client(chunk_handler)
    try:
        body = fetch_bytes(
            "https://resources.tidal.com/a.jpg",
            allowed_hosts=ARTWORK_HOSTS,
            max_bytes=16,
            client=client,
            throttle=throttle,  # type: ignore[arg-type]
        )
    finally:
        client.close()
    assert body == b"abcd"
    assert throttle.consumed == [2, 2]

    def file_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=ChunkStream([b"abc", b"de"]))

    throttle = RecordingThrottle()
    target = tmp_path / "track.flac"
    client = _client(file_handler)
    try:
        stream_to_file(
            "https://resources.tidal.com/track.flac",
            target,
            allowed_hosts=ARTWORK_HOSTS,
            max_bytes=16,
            client=client,
            throttle=throttle,  # type: ignore[arg-type]
        )
    finally:
        client.close()
    assert target.read_bytes() == b"abcde"
    assert throttle.consumed == [3, 2]


def test_fetch_helpers_call_on_bytes_and_abort_keeps_partial(
    tmp_path: Path, resolver: dict[str, tuple[str, ...]]
) -> None:
    class AbortTransfer(Exception):
        pass

    def chunk_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=ChunkStream([b"ab", b"cd"]))

    client = _client(chunk_handler)
    try:
        counts: list[int] = []
        body = fetch_bytes(
            "https://resources.tidal.com/a.jpg",
            allowed_hosts=ARTWORK_HOSTS,
            max_bytes=16,
            client=client,
            on_bytes=counts.append,
        )
        assert body == b"abcd"
        assert counts == [2, 2]

        aborted_counts: list[int] = []

        def abort_bytes(n: int) -> None:
            aborted_counts.append(n)
            raise AbortTransfer("stop fetch_bytes")

        with pytest.raises(AbortTransfer, match="stop fetch_bytes"):
            fetch_bytes(
                "https://resources.tidal.com/a.jpg",
                allowed_hosts=ARTWORK_HOSTS,
                max_bytes=16,
                client=client,
                on_bytes=abort_bytes,
            )
        assert aborted_counts == [2]

        target = tmp_path / "partial.flac"
        seen: list[int] = []

        def abort_file(n: int) -> None:
            seen.append(n)
            if len(seen) == 2:
                raise AbortTransfer("stop stream")

        with pytest.raises(AbortTransfer, match="stop stream"):
            stream_to_file(
                "https://resources.tidal.com/track.flac",
                target,
                allowed_hosts=ARTWORK_HOSTS,
                max_bytes=16,
                client=client,
                on_bytes=abort_file,
            )
        assert seen == [2, 2]
        assert target.read_bytes() == b"ab"
    finally:
        client.close()


def test_fetch_records_provider_429_and_blocks_while_paused(
    tmp_path: Path, resolver: dict[str, tuple[str, ...]], database_url: str
) -> None:
    engine = create_engine_from_url(database_url)
    target = tmp_path / "cdn.flac"
    try:
        def rate_limited(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, headers={"Retry-After": "120"}, content=b"slow")

        client = _client(rate_limited)
        try:
            with pytest.raises(ProviderBlocked) as excinfo:
                stream_to_file(
                    "https://resources.tidal.com/track.flac",
                    target,
                    allowed_hosts=ARTWORK_HOSTS,
                    max_bytes=64,
                    client=client,
                    engine=engine,
                )
            assert excinfo.value.provider == "tidal"
            assert excinfo.value.until > datetime.now(UTC)
        finally:
            client.close()
        with Session(engine) as db:
            state = db.get(ProviderState, "tidal")
            assert state is not None
            assert state.consecutive_429 == 1
            assert state.last_error == "HTTP 429"
            assert state.backoff_until is not None
            delay = (state.backoff_until - datetime.now(UTC)).total_seconds()
            assert 110 <= delay <= 125
            state.paused_until = datetime.now(UTC) + timedelta(hours=6)
            db.commit()

        seen: list[str] = []

        def ok(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(200, content=b"DATA")

        client = _client(ok)
        try:
            with pytest.raises(ProviderBlocked) as excinfo:
                fetch_bytes(
                    "https://resources.tidal.com/a.jpg",
                    allowed_hosts=ARTWORK_HOSTS,
                    max_bytes=16,
                    client=client,
                    engine=engine,
                )
            assert excinfo.value.provider == "tidal"
            assert excinfo.value.until > datetime.now(UTC)
        finally:
            client.close()
        client = _client(ok)
        try:
            assert (
                fetch_bytes(
                    "https://resources.tidal.com/a.jpg",
                    allowed_hosts=ARTWORK_HOSTS,
                    max_bytes=16,
                    client=client,
                )
                == b"DATA"
            )
            assert len(seen) == 1
        finally:
            client.close()
    finally:
        engine.dispose()
