import threading

import pytest

from local_bugle.discovery.discoverer import (
    ArticleDiscoverer,
    DiscoveryCancelled,
    build_query,
    normalize_url,
)
from local_bugle.discovery.search import SearchProvider, SearchProviderError
from local_bugle.models import Article, Interest


class FakeProvider(SearchProvider):
    def __init__(self, results=None, error=None, hook=None):
        self.results = results or {}
        self.error = error
        self.hook = hook
        self.queries = []

    def search(self, query):
        self.queries.append(query)
        if self.hook:
            self.hook()
        if self.error:
            raise self.error
        return [Article(url=u, title=t) for u, t in self.results.get(query, [])]


def _interest(value):
    return Interest(source_id="src", value=value)


def test_query_is_only_the_interest_value():
    assert build_query(_interest("  Brandon   Sanderson ")) == "Brandon Sanderson"


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("https://www.Example.com/a/", "http://example.com/a"),
        ("https://example.com/a?utm_source=x&id=1#frag", "https://example.com/a?id=1"),
        ("https://example.com:443/a?b=2&a=1", "https://example.com/a?a=1&b=2"),
    ],
)
def test_normalize_url_equivalences(a, b):
    assert normalize_url(a) == normalize_url(b)


def test_normalize_url_keeps_distinct_pages():
    assert normalize_url("https://e.com/a?id=1") != normalize_url("https://e.com/a?id=2")
    assert normalize_url("https://e.com:8080/a") != normalize_url("https://e.com/a")


def test_discover_dedupes_caps_and_tags_interest():
    provider = FakeProvider(
        {
            "dune": [
                ("https://e.com/1", "one"),
                ("https://www.e.com/1/", "one again"),
                ("", "no url"),
                ("https://e.com/2", "two"),
                ("https://e.com/3", "three"),
            ]
        }
    )
    interest = _interest("dune")
    articles = ArticleDiscoverer(provider, max_results_per_interest=2).discover(interest)
    assert [a.title for a in articles] == ["one", "two"]
    assert all(a.interest_id == interest.interest_id for a in articles)


def test_dedupe_across_interests_until_reset():
    provider = FakeProvider(
        {"a": [("https://e.com/1", "x"), ("https://e.com/2", "y")], "b": [("https://e.com/1", "x")]}
    )
    d = ArticleDiscoverer(provider)
    result = d.discover_all([_interest("a"), _interest("b")])
    assert [len(v) for v in result.values()] == [2, 0]
    d.reset()
    assert len(d.discover(_interest("b"))) == 1
    # Opt-out keeps per-interest dedupe only.
    d2 = ArticleDiscoverer(provider, dedupe_across_interests=False)
    d2.discover(_interest("a"))
    assert len(d2.discover(_interest("b"))) == 1


def test_provider_error_yields_empty_list():
    d = ArticleDiscoverer(FakeProvider(error=SearchProviderError("down")))
    assert d.discover(_interest("a")) == []


def test_blank_interest_skips_search():
    provider = FakeProvider()
    assert ArticleDiscoverer(provider).discover(_interest("   ")) == []
    assert provider.queries == []


def test_cancel_before_and_during_discovery():
    d = ArticleDiscoverer(FakeProvider({"a": [("https://e.com/1", "x")]}))
    d.cancel()
    assert d.cancelled
    with pytest.raises(DiscoveryCancelled):
        d.discover(_interest("a"))
    d.reset()
    assert not d.cancelled

    # Cancelled from another thread while the provider call is in flight.
    holder = {}

    def hook():
        t = threading.Thread(target=holder["d"].cancel)
        t.start()
        t.join()

    d2 = ArticleDiscoverer(FakeProvider({"a": [("https://e.com/1", "x")]}, hook=hook))
    holder["d"] = d2
    with pytest.raises(DiscoveryCancelled):
        d2.discover(_interest("a"))


def test_from_settings_and_validation():
    from local_bugle.config import Settings

    d = ArticleDiscoverer.from_settings(FakeProvider(), Settings(search={"max_results": 4}))
    assert d.max_results_per_interest == 4
    with pytest.raises(ValueError):
        ArticleDiscoverer(FakeProvider(), max_results_per_interest=0)
