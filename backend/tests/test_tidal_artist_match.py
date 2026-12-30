"""Offline tests for safe TIDAL artist-only name matching (LIB-09)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tidalapi.artist import Artist
from tidalapi.exceptions import ObjectNotFound, TooManyRequests

from musicbuddy.core.limiter import ProviderBlocked
from musicbuddy.core.security import utcnow
from musicbuddy.providers.tidal import FakeSourceProvider, TidalSourceProvider
from musicbuddy.providers.tidal.matching import ArtistNameMatch, artist_name_key


class _SearchSession:
    def __init__(self, result: Any = None, *, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.calls: list[tuple[str, Any, int, int]] = []

    def search(
        self, query: str, models: Any = None, limit: int = 50, offset: int = 0
    ) -> Any:
        self.calls.append((query, models, limit, offset))
        if self._error is not None:
            raise self._error
        return self._result


class _MutatingSession(_SearchSession):
    def __init__(self, result: Any = None, *, error: Exception | None = None) -> None:
        super().__init__(result, error=error)
        self.token_type = "Bearer"
        self.access_token = "old-access"
        self.refresh_token = "refresh"
        self.expiry_time: Any = None
        self.is_pkce = True

    def search(
        self, query: str, models: Any = None, limit: int = 50, offset: int = 0
    ) -> Any:
        self.access_token = "new-access"
        return super().search(query, models=models, limit=limit, offset=offset)


class _JsonResponse:
    def __init__(self, payload: Any) -> None:
        self._payload = payload
        self.json_calls = 0

    def json(self) -> Any:
        self.json_calls += 1
        return self._payload


def _raw_artists(
    items: list[Any],
    *,
    total: Any = None,
    offset: Any = 0,
    **extra: Any,
) -> dict[str, Any]:
    page: dict[str, Any] = {"items": items, "offset": offset}
    if total is not None:
        page["totalNumberOfItems"] = total
    page.update(extra)
    return page


def _raw_artist(artist_id: Any, name: Any, mbid: Any = None) -> dict[str, Any]:
    return {"id": artist_id, "name": name, "mbid": mbid}


def _artist(artist_id: Any, name: Any, mbid: Any = None) -> SimpleNamespace:
    return SimpleNamespace(id=artist_id, name=name, mbid=mbid)


def test_artist_name_key_normalizes_nfc_case_and_whitespace_only() -> None:
    assert artist_name_key("  Sigur\tR\u00f3s \n") == "sigur r\u00f3s"
    assert artist_name_key("Cafe\u0301") == artist_name_key("Caf\u00e9")
    assert artist_name_key("Sigur R\u00f3s") != artist_name_key("Sigur Ros")
    assert artist_name_key("AC/DC") == "ac/dc"
    assert artist_name_key("AC DC") != artist_name_key("AC/DC")
    assert artist_name_key("Band (Live)") != artist_name_key("Band")
    assert artist_name_key("Band feat. X") == "band feat. x"


def test_match_artist_name_searches_all_artist_results_and_accepts_later_unique() -> None:
    rows = [_artist(str(index), f"Other {index}") for index in range(1, 61)]
    rows.append(_artist("7001", "Unique   Artist"))
    session = _SearchSession({"artists": rows})
    provider = TidalSourceProvider(session)
    assert provider.match_artist_name("  Unique\tArtist  ") == ArtistNameMatch(
        "7001", "matched"
    )
    assert session.calls == [("Unique Artist", [Artist], 300, 0)]


def test_real_session_raw_search_envelope_parameters_and_single_json_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tidalapi.session import Session as TidalSession

    session = TidalSession()
    envelope = {
        "artists": _raw_artists(
            [_raw_artist(77, "Raw Artist")], total=1
        ),
        "topHit": None,
    }
    response = _JsonResponse(envelope)
    calls: list[tuple[str, str, Any]] = []

    def fake_request(method: str, path: str, *, params: Any = None) -> _JsonResponse:
        calls.append((method, path, params))
        return response

    monkeypatch.setattr(session.request, "request", fake_request)
    provider = TidalSourceProvider(session)
    assert provider.match_artist_name("Raw Artist") == ArtistNameMatch("77", "matched")
    assert response.json_calls == 1
    assert calls == [
        (
            "GET",
            "search",
            {
                "query": "Raw Artist",
                "limit": 300,
                "offset": 0,
                "types": "artists",
            },
        )
    ]


def test_raw_search_partial_page_is_incomplete_before_top_hit() -> None:
    provider = TidalSourceProvider(
        _SearchSession(
            {
                "artists": _raw_artists(
                    [_raw_artist("1", "Target")], total=2
                ),
                "topHit": {"type": "ARTISTS", "value": _raw_artist("1", "Target")},
            }
        )
    )
    assert provider.match_artist_name("Target") == ArtistNameMatch(None, "incomplete")
    assert provider.resolve_artist("Target", None) is None

    nonzero_offset = TidalSourceProvider(
        _SearchSession(
            {
                "artists": _raw_artists(
                    [_raw_artist("1", "Target")], total=1, offset=1
                ),
                "topHit": None,
            }
        )
    )
    assert nonzero_offset.match_artist_name("Target") == ArtistNameMatch(
        None, "incomplete"
    )


def test_raw_search_top_hit_participates_in_ambiguity_and_conflict() -> None:
    ambiguous = TidalSourceProvider(
        _SearchSession(
            {
                "artists": _raw_artists(
                    [_raw_artist("1", "Target")], total=1
                ),
                "topHit": {
                    "type": "ARTIST",
                    "value": _raw_artist("2", " target "),
                },
            }
        )
    )
    assert ambiguous.match_artist_name("Target") == ArtistNameMatch(None, "ambiguous")

    conflict = TidalSourceProvider(
        _SearchSession(
            {
                "artists": _raw_artists(
                    [_raw_artist("1", "Target", "mb-1")], total=1
                ),
                "topHit": {
                    "type": "ARTISTS",
                    "value": _raw_artist("1", "Target", "mb-2"),
                },
            }
        )
    )
    assert conflict.match_artist_name("Target", "mb-1") == ArtistNameMatch(
        None, "conflict"
    )


def test_raw_search_top_hit_eligibility_ignores_nonartist_and_unrelated() -> None:
    for envelope in (
        {"artists": _raw_artists([_raw_artist("1", "Target")], total=1)},
        {
            "artists": _raw_artists([_raw_artist("1", "Target")], total=1),
            "topHit": None,
        },
        {
            "artists": _raw_artists([_raw_artist("1", "Target")], total=1),
            "topHit": {"type": "ARTISTS", "value": _raw_artist("2", "Other")},
        },
        {
            "artists": _raw_artists([_raw_artist("1", "Target")], total=1),
            "topHit": {"type": "ALBUMS", "value": _raw_artist("2", "Target")},
        },
        {
            "artists": _raw_artists([_raw_artist("1", "Target")], total=1),
            "topHit": {"type": "ARTISTS", "value": _raw_artist(1, "Target")},
        },
    ):
        assert TidalSourceProvider(
            _SearchSession(envelope)
        ).match_artist_name("Target") == ArtistNameMatch("1", "matched")

    top_only = TidalSourceProvider(
        _SearchSession(
            {
                "artists": _raw_artists([_raw_artist("2", "Other")], total=1),
                "topHit": {"type": "ARTISTS", "value": _raw_artist("1", "Target")},
            }
        )
    )
    assert top_only.match_artist_name("Target") == ArtistNameMatch(None, "no_match")


def test_raw_search_unwraps_item_rows_and_top_hit_does_not_fill_299_page() -> None:
    wrapped = TidalSourceProvider(
        _SearchSession(
            {
                "artists": _raw_artists(
                    [{"item": _raw_artist("5", "Wrapped")}], total=1
                ),
                "topHit": None,
            }
        )
    )
    assert wrapped.match_artist_name("Wrapped") == ArtistNameMatch("5", "matched")

    rows = [_raw_artist("1", "Target")] + [
        _raw_artist(str(index), f"Other {index}") for index in range(2, 300)
    ]
    assert len(rows) == 299
    near_cap = TidalSourceProvider(
        _SearchSession(
            {
                "artists": _raw_artists(rows, total=299),
                "topHit": {"type": "ARTISTS", "value": _raw_artist(1, "Target")},
            }
        )
    )
    assert near_cap.match_artist_name("Target") == ArtistNameMatch("1", "matched")


def test_mapped_top_hit_participates_in_mbid_conflict() -> None:
    provider = TidalSourceProvider(
        _SearchSession(
            {
                "artists": [_artist("1", "Target", "mb-1")],
                "top_hit": _artist("1", "Target", "mb-2"),
            }
        )
    )
    assert provider.match_artist_name("Target", "mb-1") == ArtistNameMatch(
        None, "conflict"
    )

    list_top_hit = TidalSourceProvider(
        _SearchSession(
            {
                "artists": [_artist("1", "Target")],
                "top_hit": [_artist("2", "Target")],
            }
        )
    )
    assert list_top_hit.match_artist_name("Target") == ArtistNameMatch(
        None, "ambiguous"
    )


def test_match_artist_name_dedupes_repeated_id_and_rejects_distinct_ids() -> None:
    repeated = TidalSourceProvider(
        _SearchSession(
            {
                "artists": [
                    _artist(1234, "Same Id"),
                    _artist("1234", "  Same   Id "),
                ]
            }
        )
    )
    assert repeated.match_artist_name("Same Id") == ArtistNameMatch("1234", "matched")

    ambiguous = TidalSourceProvider(
        _SearchSession(
            {
                "artists": [
                    _artist("11", "Dup", "mbid-a"),
                    _artist(22, "Dup", "mbid-b"),
                ]
            }
        )
    )
    assert ambiguous.match_artist_name("Dup", "mbid-a") == ArtistNameMatch(
        None, "ambiguous"
    )

    longest_valid = "9" * 32
    assert TidalSourceProvider(
        _SearchSession({"artists": [_artist(longest_valid, "Long Id")]})
    ).match_artist_name("Long Id") == ArtistNameMatch(longest_valid, "matched")


def test_match_artist_name_is_ambiguous_for_distinct_exact_hits_beyond_50() -> None:
    rows = [_artist("1001", "The Target")]
    rows.extend(_artist(str(index), f"Other {index}") for index in range(1, 61))
    rows.append(_artist("2002", "the   TARGET"))
    provider = TidalSourceProvider(_SearchSession({"artists": rows}))
    assert provider.match_artist_name("The Target") == ArtistNameMatch(
        None, "ambiguous"
    )


def test_match_artist_name_checks_mbid_conflict_only_after_unique_id() -> None:
    provider = TidalSourceProvider(
        _SearchSession(
            {"artists": [_artist("55", "Mbid Artist", "MBID-A")]}
        )
    )
    assert provider.match_artist_name("Mbid Artist", " mbid-a ") == ArtistNameMatch(
        "55", "matched"
    )
    assert provider.match_artist_name("Mbid Artist", "mbid-b") == ArtistNameMatch(
        None, "conflict"
    )
    assert provider.match_artist_name("Mbid Artist", None) == ArtistNameMatch(
        "55", "matched"
    )


@pytest.mark.parametrize(
    "bad_id",
    ["001", "0", "-5", "abc", "1" * 33, " 12", True, 0, -1, 1.5, None, ""],
)
def test_match_artist_name_invalid_matching_id_is_incomplete(bad_id: Any) -> None:
    provider = TidalSourceProvider(
        _SearchSession({"artists": [_artist(bad_id, "Artist")]})
    )
    assert provider.match_artist_name("Artist") == ArtistNameMatch(None, "incomplete")


def test_match_artist_name_incomplete_at_full_300_result_cap() -> None:
    with_needle = [_artist(str(index), f"Other {index}") for index in range(1, 300)]
    with_needle.append(_artist("999", "Needle"))
    assert len(with_needle) == 300
    assert TidalSourceProvider(
        _SearchSession({"artists": with_needle})
    ).match_artist_name("Needle") == ArtistNameMatch(None, "incomplete")

    without_needle = [_artist(str(index), f"Other {index}") for index in range(1, 301)]
    assert TidalSourceProvider(
        _SearchSession({"artists": without_needle})
    ).match_artist_name("Needle") == ArtistNameMatch(None, "incomplete")


def test_match_artist_name_fails_closed_on_malformed_rows_and_shapes() -> None:
    nameless = TidalSourceProvider(
        _SearchSession({"artists": [_artist("1", "Artist"), _artist("2", "  ")]})
    )
    assert nameless.match_artist_name("Artist") == ArtistNameMatch(None, "incomplete")

    malformed_row = TidalSourceProvider(
        _SearchSession({"artists": [_artist("1", "Artist"), None]})
    )
    assert malformed_row.match_artist_name("Artist") == ArtistNameMatch(
        None, "incomplete"
    )

    missing_id = TidalSourceProvider(_SearchSession({"artists": [{"name": "Artist"}]}))
    assert missing_id.match_artist_name("Artist") == ArtistNameMatch(
        None, "incomplete"
    )

    assert TidalSourceProvider(
        _SearchSession({"artists": "not-a-list"})
    ).match_artist_name("Artist") == ArtistNameMatch(None, "incomplete")
    assert TidalSourceProvider(_SearchSession({"artists": None})).match_artist_name(
        "Artist"
    ) == ArtistNameMatch(None, "incomplete")
    assert TidalSourceProvider(_SearchSession({})).match_artist_name(
        "Artist"
    ) == ArtistNameMatch(None, "incomplete")
    assert TidalSourceProvider(_SearchSession("not-a-response")).match_artist_name(
        "Artist"
    ) == ArtistNameMatch(None, "incomplete")

    title_only = TidalSourceProvider(
        _SearchSession({"artists": [{"id": "1", "title": "Artist"}]})
    )
    assert title_only.match_artist_name("Artist") == ArtistNameMatch(
        None, "incomplete"
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"totalNumberOfItems": 2},
        {"totalNumberOfItems": "2"},
        {"truncated": True},
        {"next": "https://api.tidal.com/v1/search?offset=1"},
        {"next": {"offset": 1}},
    ],
)
def test_match_artist_name_rejects_short_truncated_response(
    extra: dict[str, Any],
) -> None:
    provider = TidalSourceProvider(
        _SearchSession({"artists": [_artist("1", "Target")], **extra})
    )
    assert provider.match_artist_name("Target") == ArtistNameMatch(None, "incomplete")
    assert provider.resolve_artist("Target", None) is None


def test_match_artist_name_accepts_complete_response_metadata() -> None:
    provider = TidalSourceProvider(
        _SearchSession(
            {
                "artists": [_artist("1", "Target")],
                "totalNumberOfItems": 1,
                "truncated": False,
                "next": "",
            }
        )
    )
    assert provider.match_artist_name("Target") == ArtistNameMatch("1", "matched")


def test_match_artist_name_empty_blank_and_not_found_are_no_match() -> None:
    blank_session = _SearchSession({"artists": [_artist("1", "Artist")]})
    blank_provider = TidalSourceProvider(blank_session)
    assert blank_provider.match_artist_name("   ") == ArtistNameMatch(None, "no_match")
    assert blank_session.calls == []

    for result in ({"artists": []}, None):
        assert TidalSourceProvider(
            _SearchSession(result)
        ).match_artist_name("Artist") == ArtistNameMatch(None, "no_match")

    not_found = TidalSourceProvider(_SearchSession(error=ObjectNotFound("missing")))
    assert not_found.match_artist_name("Artist") == ArtistNameMatch(None, "no_match")


def test_match_artist_name_preserves_punctuation_accents_and_suffixes() -> None:
    provider = TidalSourceProvider(
        _SearchSession(
            {
                "artists": [
                    _artist("77", "Sigur R\u00f3s"),
                    _artist("88", "AC/DC"),
                    _artist("99", "Band (Live)"),
                ]
            }
        )
    )
    assert provider.match_artist_name("  SIGUR   R\u00f3s ") == ArtistNameMatch(
        "77", "matched"
    )
    assert provider.match_artist_name("Sigur Ros") == ArtistNameMatch(None, "no_match")
    assert provider.match_artist_name("AC/DC") == ArtistNameMatch("88", "matched")
    assert provider.match_artist_name("AC DC") == ArtistNameMatch(None, "no_match")
    assert provider.match_artist_name("Band") == ArtistNameMatch(None, "no_match")
    assert provider.match_artist_name("Band (Live)") == ArtistNameMatch(
        "99", "matched"
    )


def test_match_artist_name_rate_limit_and_persist_in_finally() -> None:
    limited = TidalSourceProvider(
        _SearchSession(error=TooManyRequests("limited", retry_after=30))
    )
    with pytest.raises(ProviderBlocked) as exc:
        limited.match_artist_name("Artist")
    assert exc.value.provider == "tidal"
    assert exc.value.until > utcnow()

    persisted: list[dict[str, Any]] = []
    mutated = TidalSourceProvider(
        _MutatingSession({"artists": [_artist("1", "Artist")]}),
        persist=persisted.append,
    )
    assert mutated.match_artist_name("Artist") == ArtistNameMatch("1", "matched")
    assert persisted and persisted[-1]["access_token"] == "new-access"

    persisted_on_not_found: list[dict[str, Any]] = []
    missing = TidalSourceProvider(
        _MutatingSession(error=ObjectNotFound("missing")),
        persist=persisted_on_not_found.append,
    )
    assert missing.match_artist_name("Artist") == ArtistNameMatch(None, "no_match")
    assert persisted_on_not_found
    assert persisted_on_not_found[-1]["access_token"] == "new-access"


def test_fake_match_artist_name_parity_ambiguity_and_resolve() -> None:
    repeated = FakeSourceProvider(
        artists=[
            {"id": 123, "name": "Same   Name"},
            {"id": "123", "name": "Same Name"},
        ]
    )
    assert repeated.match_artist_name("Same\tName") == ArtistNameMatch(
        "123", "matched"
    )
    assert repeated.resolve_artist("Same Name", None) == "123"

    duplicate = FakeSourceProvider(
        artists=[
            {"id": "1", "name": "Dup"},
            {"id": "2", "name": "  DUP "},
        ]
    )
    assert duplicate.match_artist_name("dup") == ArtistNameMatch(None, "ambiguous")
    assert duplicate.resolve_artist("Dup", None) is None
    assert duplicate.match_artist_name("   ") == ArtistNameMatch(None, "no_match")
    assert duplicate.match_artist_name("Missing") == ArtistNameMatch(
        None, "no_match"
    )

    malformed = FakeSourceProvider(artists=[{"id": "abc", "name": "Artist"}])
    assert malformed.match_artist_name("Artist") == ArtistNameMatch(
        None, "incomplete"
    )

    conflicting = FakeSourceProvider(
        artists=[{"id": "5", "name": "Artist", "mbid": "mb-1"}]
    )
    assert conflicting.match_artist_name("Artist", "mb-2") == ArtistNameMatch(
        None, "conflict"
    )
    assert conflicting.match_artist_name("Artist", "MB-1") == ArtistNameMatch(
        "5", "matched"
    )


def test_fake_match_artist_name_cap_ignores_unrelated_catalog_names() -> None:
    unrelated = [
        {"id": str(1000 + index), "name": f"Other {index}"} for index in range(400)
    ]
    under_cap = FakeSourceProvider(
        artists=[*unrelated, {"id": "9000", "name": "Target"}]
    )
    assert under_cap.match_artist_name("Target") == ArtistNameMatch(
        "9000", "matched"
    )

    matching_cap = FakeSourceProvider(
        artists=[{"id": "9000", "name": "Target"} for _ in range(300)]
    )
    assert matching_cap.match_artist_name("Target") == ArtistNameMatch(
        None, "incomplete"
    )

    just_under = FakeSourceProvider(
        artists=[
            *[{"id": "9000", "name": "Target"} for _ in range(299)],
            {"id": "1", "name": "Other"},
        ]
    )
    assert just_under.match_artist_name("Target") == ArtistNameMatch(
        "9000", "matched"
    )
