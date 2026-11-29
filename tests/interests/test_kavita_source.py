import json

import httpx
import pytest
import respx

from local_bugle.interests import InterestSourceError, KavitaSource
from local_bugle.interests.kavita import (
    AUTH_PATH,
    FILTER_PATH,
    METADATA_PATH,
    ON_DECK_PATH,
    series_title,
)

BASE = "http://kavita.local:5000"


def _source(**kw):
    return KavitaSource("kav-1", base_url=BASE, api_key="key-xyz", **kw)


def _mock_all(*, metadata_status=200):
    respx.post(BASE + AUTH_PATH).mock(
        return_value=httpx.Response(200, json={"username": "me", "token": "jwt-abc"})
    )
    respx.post(BASE + ON_DECK_PATH).mock(
        return_value=httpx.Response(200, json=[{"id": 1, "name": "Dune"}])
    )

    def filtered(request):
        body = json.loads(request.content)
        stmt = body["statements"][0]
        assert stmt["field"] == 20
        if stmt["comparison"] == 0:  # completed (progress == 100)
            assert stmt["value"] == "100"
            return httpx.Response(200, json=[{"id": 3, "name": "Foundation"}])
        # recently read: includes the on-deck series again (dedupe by id)
        return httpx.Response(
            200,
            json=[
                {"id": 1, "name": "Dune"},
                {"id": 2, "localizedName": "Hyperion", "writers": [{"name": "Dan Simmons"}]},
                {"id": 4, "name": ""},
            ],
        )

    respx.post(BASE + FILTER_PATH).mock(side_effect=filtered)
    writers = {"1": ["Frank Herbert"], "3": ["Isaac Asimov", "frank herbert"]}

    def metadata(request):
        if metadata_status != 200:
            return httpx.Response(metadata_status)
        sid = request.url.params["seriesId"]
        return httpx.Response(
            200, json={"seriesId": int(sid), "writers": [{"name": n} for n in writers[sid]]}
        )

    return respx.get(BASE + METADATA_PATH).mock(side_effect=metadata)


@respx.mock
def test_emits_title_and_author_as_separate_interests():
    meta = _mock_all()
    interests = _source().fetch()
    values = [i.value for i in interests]
    assert values == ["Dune", "Frank Herbert", "Hyperion", "Dan Simmons", "Foundation",
                      "Isaac Asimov"]  # fmt: skip
    assert {i.source_id for i in interests} == {"kav-1"}
    # Hyperion carried inline writers, so only Dune and Foundation needed metadata.
    assert sorted(c.request.url.params["seriesId"] for c in meta.calls) == ["1", "3"]


@respx.mock
def test_authenticates_with_api_key_and_uses_jwt():
    _mock_all()
    _source().fetch()
    calls = respx.calls
    auth = calls[0].request
    assert auth.url.path == AUTH_PATH
    assert auth.url.params["apiKey"] == "key-xyz"
    assert auth.url.params["pluginName"] == "LocalBugle"
    for call in calls[1:]:
        assert call.request.headers["Authorization"] == "Bearer jwt-abc"
        assert "key-xyz" not in str(call.request.url)


@respx.mock
def test_authors_can_be_disabled_and_lists_toggled():
    _mock_all()
    values = [i.value for i in _source(include_authors=False, include_completed=False).fetch()]
    assert values == ["Dune", "Hyperion"]


@respx.mock
def test_metadata_failure_keeps_titles():
    _mock_all(metadata_status=500)
    values = [i.value for i in _source().fetch()]
    assert values == ["Dune", "Hyperion", "Dan Simmons", "Foundation"]


@respx.mock
@pytest.mark.parametrize(
    "response", [httpx.Response(401), httpx.Response(200, json={}), httpx.Response(200, text="x")]
)
def test_auth_failure_raises(response):
    respx.post(BASE + AUTH_PATH).mock(return_value=response)
    with pytest.raises(InterestSourceError) as info:
        _source().fetch()
    assert "key-xyz" not in str(info.value)


@respx.mock
def test_non_list_series_response_raises():
    respx.post(BASE + AUTH_PATH).mock(return_value=httpx.Response(200, json={"token": "t"}))
    respx.post(BASE + ON_DECK_PATH).mock(return_value=httpx.Response(200, json={"x": 1}))
    with pytest.raises(InterestSourceError, match="in-progress"):
        _source().fetch()


@respx.mock
def test_network_error_raises():
    respx.post(BASE + AUTH_PATH).mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(InterestSourceError, match="ReadTimeout"):
        _source().fetch()


def test_helpers_and_validation():
    assert series_title({"originalName": " X "}) == "X"
    assert series_title({}) == ""
    with pytest.raises(ValueError):
        KavitaSource("k", base_url="", api_key="a")
    with pytest.raises(ValueError):
        KavitaSource("k", base_url=BASE, api_key="")
    assert "key-xyz" not in repr(_source())
