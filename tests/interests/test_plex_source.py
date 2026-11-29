import httpx
import pytest
import respx

from local_bugle.interests import InterestSourceError, PlexSource
from local_bugle.interests.plex import HISTORY_PATH

BASE = "http://plex.local:32400"
URL = BASE + HISTORY_PATH


def _history():
    return {
        "MediaContainer": {
            "size": 6,
            "Metadata": [
                {"type": "episode", "title": "Pilot", "grandparentTitle": "Severance",
                 "viewedAt": 1700000600},
                {"type": "movie", "title": "Arrival", "viewedAt": 1700000500},
                {"type": "episode", "title": "Hello, Ms. Cobel", "grandparentTitle": "Severance",
                 "viewedAt": 1700000400},
                {"type": "episode", "title": "In Perpetuity", "grandparentTitle": "severance",
                 "viewedAt": 1700000300},
                {"type": "track", "title": "Song", "grandparentTitle": "Radiohead",
                 "viewedAt": 1700000200},
                {"type": "movie", "title": "  Dune   Part Two ", "viewedAt": 1700000100},
                {"type": "movie", "title": "", "viewedAt": 1700000000},
                "garbage",
            ],
        }
    }  # fmt: skip


def _source(**kw):
    return PlexSource("plex-1", base_url=BASE + "/", token="tok-123", **kw)


@respx.mock
def test_fetch_sends_token_and_sorts_by_viewed_at():
    route = respx.get(URL).mock(return_value=httpx.Response(200, json=_history()))
    interests = _source(account_id=1).fetch()
    request = route.calls.last.request
    assert request.headers["X-Plex-Token"] == "tok-123"
    assert request.headers["Accept"] == "application/json"
    assert request.method == "GET"
    assert request.url.params["sort"] == "viewedAt:desc"
    assert request.url.params["accountID"] == "1"
    values = [i.value for i in interests]
    # Episodes/tracks become their show/artist; deduped case-insensitively.
    assert values == ["Severance", "Arrival", "Radiohead", "Dune Part Two"]
    assert all(i.source_id == "plex-1" for i in interests)
    assert all(i.expires_at is None for i in interests)


@respx.mock
def test_most_watched_ranks_by_play_count():
    respx.get(URL).mock(return_value=httpx.Response(200, json=_history()))
    src = _source(recent_limit=0, most_watched_limit=1)
    assert [i.value for i in src.fetch()] == ["Severance"]


def test_recently_watched_respects_limit_and_item_titles():
    history = _history()["MediaContainer"]["Metadata"][:-1]
    src = _source(recent_limit=2, include_item_titles=True)
    assert src.recently_watched(history) == [
        "Severance",
        "Pilot",
        "Arrival",
        "Hello, Ms. Cobel",
        "In Perpetuity",
    ]
    assert _source(recent_limit=1).recently_watched(history) == ["Severance"]


@respx.mock
def test_no_account_id_param_when_unset():
    route = respx.get(URL).mock(
        return_value=httpx.Response(200, json={"MediaContainer": {"size": 0}})
    )
    assert _source().fetch() == []
    assert "accountID" not in route.calls.last.request.url.params


@respx.mock
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={"nope": 1}),
        httpx.Response(200, json={"MediaContainer": {"Metadata": {"a": 1}}}),
    ],
)
def test_errors_raise_source_error_without_leaking_token(response):
    respx.get(URL).mock(return_value=response)
    with pytest.raises(InterestSourceError) as info:
        _source().fetch()
    assert "tok-123" not in str(info.value)


@respx.mock
def test_network_error_wrapped():
    respx.get(URL).mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(InterestSourceError, match="ConnectError"):
        _source().fetch()


@respx.mock
def test_injected_client_is_used_and_not_closed():
    respx.get(URL).mock(return_value=httpx.Response(200, json=_history()))
    with httpx.Client() as client:
        _source(client=client).fetch()
        assert not client.is_closed


def test_requires_url_and_token():
    with pytest.raises(ValueError):
        PlexSource("p", base_url="", token="t")
    with pytest.raises(ValueError):
        PlexSource("p", base_url=BASE, token="")
    assert "tok" not in repr(_source())
