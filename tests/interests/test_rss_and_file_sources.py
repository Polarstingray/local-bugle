import httpx
import pytest
import respx

from local_bugle.interests import InterestSourceError, RssSource, StaticFileSource
from local_bugle.interests.rss import parse_feed_values
from local_bugle.interests.static_file import parse_topics

RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>Feed</title>
<item><title>Fusion power milestone</title><category>Energy</category>
  <category>Physics</category></item>
<item><title>fusion POWER milestone</title></item>
<item><title>Rust 2.0 released</title><category>energy</category></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>A</title>
<entry><title>Webb telescope images</title><category term="Astronomy"/></entry>
</feed>"""


def test_parse_feed_values_titles_and_categories():
    assert parse_feed_values(RSS) == [
        "Fusion power milestone",
        "Energy",
        "Physics",
        "fusion POWER milestone",
        "Rust 2.0 released",
        "energy",
    ]
    assert parse_feed_values(RSS, max_entries=1, include_categories=False) == [
        "Fusion power milestone"
    ]
    assert parse_feed_values(ATOM) == ["Webb telescope images", "Astronomy"]


def test_parse_feed_values_garbage_raises():
    with pytest.raises(InterestSourceError):
        parse_feed_values(b"<x")


@respx.mock
def test_rss_source_polls_all_feeds_and_dedupes():
    respx.get("https://a.example/feed.xml").mock(return_value=httpx.Response(200, content=RSS))
    respx.get("https://b.example/atom").mock(return_value=httpx.Response(200, content=ATOM))
    src = RssSource("rss-1", feed_urls=["https://a.example/feed.xml", "https://b.example/atom"])
    values = [i.value for i in src.fetch()]
    assert values == [
        "Fusion power milestone",
        "Energy",
        "Physics",
        "Rust 2.0 released",
        "Webb telescope images",
        "Astronomy",
    ]
    assert all(c.request.method == "GET" for c in respx.calls)


@respx.mock
def test_rss_one_feed_failing_does_not_block_other():
    respx.get("https://a.example/feed.xml").mock(return_value=httpx.Response(503))
    respx.get("https://b.example/atom").mock(return_value=httpx.Response(200, content=ATOM))
    src = RssSource("rss-1", feed_urls=["https://a.example/feed.xml", "https://b.example/atom"])
    assert [i.value for i in src.fetch()] == ["Webb telescope images", "Astronomy"]


@respx.mock
def test_rss_all_feeds_failing_raises():
    respx.get("https://a.example/feed.xml").mock(side_effect=httpx.ConnectError("x"))
    respx.get("https://b.example/bad").mock(return_value=httpx.Response(200, content=b"<x"))
    src = RssSource("rss-1", feed_urls=["https://a.example/feed.xml", "https://b.example/bad"])
    with pytest.raises(InterestSourceError, match="all feeds failed"):
        src.fetch()


def test_rss_requires_url():
    with pytest.raises(ValueError):
        RssSource("r", feed_urls=["", "  "])


def test_parse_topics():
    text = "# my topics\n\nMachine learning\n  #not a topic\n  Sourdough baking  \n"
    assert parse_topics(text) == ["Machine learning", "Sourdough baking"]


def test_static_file_reads_and_rereads(tmp_path):
    path = tmp_path / "topics.txt"
    path.write_text("﻿# header\nAstronomy\nastronomy\n\nCycling\n", encoding="utf-8")
    src = StaticFileSource("file-1", path=path, retention_days=7)
    assert [i.value for i in src.fetch()] == ["Astronomy", "Cycling"]
    path.write_text("Chess\n", encoding="utf-8")  # live reload: re-read on next fetch
    assert [i.value for i in src.fetch()] == ["Chess"]
    assert src.retention_days == 7


def test_static_file_missing_raises(tmp_path):
    src = StaticFileSource("file-1", path=tmp_path / "missing.txt")
    with pytest.raises(InterestSourceError, match="cannot read topic file"):
        src.fetch()


def test_source_validation():
    with pytest.raises(ValueError):
        StaticFileSource("", path="x")
    with pytest.raises(ValueError):
        StaticFileSource("f", path="x", retention_days=-1)
