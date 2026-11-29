from datetime import UTC, datetime

import httpx
import pytest
import respx

from local_bugle.config import ConfigError, Settings
from local_bugle.discovery.search import (
    BRAVE_NEWS_URL,
    BraveSearchProvider,
    SearchProviderError,
    SearxngProvider,
    build_search_provider,
)

SEARX = "http://searx.local:8080"


def _searx_payload():
    return {
        "query": "severance",
        "results": [
            {
                "url": "https://www.example.com/news/severance-s2",
                "title": "Severance <b>season two</b> review",
                "content": "The Apple TV+ drama &amp; its   cast return.",
                "publishedDate": "2025-01-17T10:00:00",
                "engine": "bing news",
            },
            {"url": "ftp://bad.example/x", "title": "not http"},
            {"title": "no url"},
            "garbage",
            {"url": "https://news.example.org/a", "title": "", "content": None,
             "publishedDate": "not a date"},
        ],
    }  # fmt: skip


@respx.mock
def test_searxng_request_and_parsing():
    route = respx.get(f"{SEARX}/search").mock(
        return_value=httpx.Response(200, json=_searx_payload())
    )
    articles = SearxngProvider(SEARX + "/").search("  severance ")
    params = route.calls.last.request.url.params
    assert params["q"] == "severance"
    assert params["format"] == "json"
    assert params["categories"] == "news"
    assert route.calls.last.request.headers["User-Agent"].startswith("LocalBugle")
    assert [a.url for a in articles] == [
        "https://www.example.com/news/severance-s2",
        "https://news.example.org/a",
    ]
    first, second = articles
    assert first.title == "Severance season two review"
    assert first.snippet == "The Apple TV+ drama & its cast return."
    assert first.source_name == "example.com"
    assert first.published_at == datetime(2025, 1, 17, 10, tzinfo=UTC)
    assert first.relevance_score is None and first.decision is None
    assert second.title == second.url  # empty title falls back to the URL
    assert second.snippet == "" and second.published_at is None


@respx.mock
def test_searxng_caps_results_and_empty_query():
    route = respx.get(f"{SEARX}/search").mock(
        return_value=httpx.Response(200, json=_searx_payload())
    )
    assert len(SearxngProvider(SEARX, max_results=1).search("x")) == 1
    assert SearxngProvider(SEARX).search("   ") == []
    assert route.call_count == 1


@respx.mock
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=["a", "list"]),
    ],
)
def test_searxng_errors(response):
    respx.get(f"{SEARX}/search").mock(return_value=response)
    with pytest.raises(SearchProviderError):
        SearxngProvider(SEARX).search("x")


@respx.mock
def test_searxng_transport_error():
    respx.get(f"{SEARX}/search").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(SearchProviderError):
        SearxngProvider(SEARX).search("x")


@respx.mock
def test_brave_request_and_parsing():
    payload = {
        "type": "news",
        "results": [
            {
                "title": "Dune <strong>Part Two</strong> box office",
                "url": "https://variety.example/dune",
                "description": "Denis Villeneuve&#x27;s epic.",
                "age": "2 hours ago",
                "page_age": "2024-03-03T08:00:00Z",
                "meta_url": {"hostname": "www.variety.example"},
            },
            {"title": "x", "url": "javascript:alert(1)"},
            {"title": "No meta", "url": "https://other.example/p"},
        ],
    }
    route = respx.get(BRAVE_NEWS_URL).mock(return_value=httpx.Response(200, json=payload))
    articles = BraveSearchProvider("brave-key", max_results=5).search("Dune")
    req = route.calls.last.request
    assert req.headers["X-Subscription-Token"] == "brave-key"
    assert req.url.params["q"] == "Dune"
    assert req.url.params["count"] == "5"
    assert len(articles) == 2
    assert articles[0].title == "Dune Part Two box office"
    assert articles[0].snippet == "Denis Villeneuve's epic."
    assert articles[0].source_name == "variety.example"
    assert articles[0].published_at == datetime(2024, 3, 3, 8, tzinfo=UTC)
    assert articles[1].source_name == "other.example"
    assert "brave-key" not in repr(BraveSearchProvider("brave-key"))


@respx.mock
def test_brave_http_error():
    respx.get(BRAVE_NEWS_URL).mock(return_value=httpx.Response(401))
    with pytest.raises(SearchProviderError, match="401"):
        BraveSearchProvider("k").search("x")


def test_factory_selects_provider():
    s = Settings(search={"provider": "searxng", "base_url": SEARX})
    p = build_search_provider(s)
    assert isinstance(p, SearxngProvider) and p.base_url == SEARX
    p.close()

    s = Settings(search={"provider": "brave", "api_key_env": "MY_BRAVE"})
    p = build_search_provider(s, environ={"MY_BRAVE": "secret"})
    assert isinstance(p, BraveSearchProvider)
    # Default env var name when api_key_env is unset; works on the section too.
    p = build_search_provider(Settings(search={"provider": "brave"}).search,
                              environ={"BRAVE_SEARCH_API_KEY": "k"})  # fmt: skip
    assert isinstance(p, BraveSearchProvider)


def test_factory_brave_requires_key():
    with pytest.raises(ConfigError, match="BRAVE_SEARCH_API_KEY"):
        build_search_provider(Settings(search={"provider": "brave"}), environ={})


def test_constructor_validation():
    with pytest.raises(ValueError):
        SearxngProvider("")
    with pytest.raises(ValueError):
        BraveSearchProvider("")
    with pytest.raises(ValueError):
        SearxngProvider(SEARX, max_results=0)
