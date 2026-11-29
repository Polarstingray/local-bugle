"""RSS/Atom interest source (Req. 8.3).

Polls one or more user-supplied feed URLs with :mod:`httpx` and parses them
with :mod:`feedparser`. Each entry's title and its category/tag terms become
interests. One feed failing is logged and the others still count; the source
fails only when *every* feed fails.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

import feedparser
import httpx

from local_bugle.interests.base import (
    DEFAULT_TIMEOUT_SECONDS,
    HttpInterestSource,
    InterestSourceError,
    normalize_value,
)
from local_bugle.models import Interest, SourceType, utcnow

__all__ = ["RssSource", "parse_feed_values"]

log = logging.getLogger(__name__)

_ACCEPT = (
    "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.1"
)


def parse_feed_values(
    content: bytes | str, *, max_entries: int = 20, include_categories: bool = True
) -> list[str]:
    """Entry titles (then their category terms) from raw feed content, newest first."""
    parsed = feedparser.parse(content)
    entries = list(parsed.get("entries") or [])
    if not entries and parsed.get("bozo"):
        exc = parsed.get("bozo_exception")
        raise InterestSourceError(f"feed could not be parsed: {type(exc).__name__}")
    values: list[str] = []
    for entry in entries[: max(0, max_entries)]:
        title = normalize_value(entry.get("title"))
        if title:
            values.append(title)
        if include_categories:
            for tag in entry.get("tags") or []:
                term = normalize_value(_tag_term(tag))
                if term:
                    values.append(term)
    return values


def _tag_term(tag: Any) -> Any:
    if isinstance(tag, dict):
        return tag.get("term") or tag.get("label")
    return tag


class RssSource(HttpInterestSource):
    """Entry titles and category terms from one or more RSS/Atom feeds."""

    source_type = SourceType.RSS

    def __init__(
        self,
        source_id: str,
        *,
        feed_urls: Sequence[str],
        retention_days: int = 30,
        max_entries_per_feed: int = 20,
        include_categories: bool = True,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        verify_tls: bool = True,
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(
            source_id,
            retention_days,
            timeout_seconds=timeout_seconds,
            verify_tls=verify_tls,
            client=client,
        )
        urls = [u.strip() for u in feed_urls if isinstance(u, str) and u.strip()]
        if not urls:
            raise ValueError("RSS source needs at least one feed URL")
        self.feed_urls = urls
        self.max_entries_per_feed = max(0, int(max_entries_per_feed))
        self.include_categories = bool(include_categories)

    def _fetch_feed(self, client: httpx.Client, url: str) -> list[str]:
        try:
            response = client.get(url, headers={"Accept": _ACCEPT})
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise InterestSourceError(f"HTTP {exc.response.status_code}") from exc
        except httpx.HTTPError as exc:
            raise InterestSourceError(type(exc).__name__) from exc
        return parse_feed_values(
            response.content,
            max_entries=self.max_entries_per_feed,
            include_categories=self.include_categories,
        )

    def fetch(self) -> list[Interest]:
        now = utcnow()
        values: list[str] = []
        errors: list[str] = []
        client, owned = self._open_client()
        try:
            for url in self.feed_urls:
                try:
                    values.extend(self._fetch_feed(client, url))
                except InterestSourceError as exc:
                    log.warning("RSS source %s: feed %s failed: %s", self.source_id, url, exc)
                    errors.append(f"{url}: {exc}")
        finally:
            if owned:
                client.close()
        if errors and len(errors) == len(self.feed_urls):
            raise InterestSourceError("all feeds failed: " + "; ".join(errors))
        return self._make_interests(values, now)
