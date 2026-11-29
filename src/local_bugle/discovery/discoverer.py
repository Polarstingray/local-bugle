"""ArticleDiscoverer: interest -> article candidates via the configured SearchProvider."""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable, Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from local_bugle.config import Settings
from local_bugle.discovery.search import SearchProvider, SearchProviderError
from local_bugle.models import Article, Interest

__all__ = ["ArticleDiscoverer", "DiscoveryCancelled", "build_query", "normalize_url"]

log = logging.getLogger(__name__)

_WS = re.compile(r"\s+")
#: Query parameters that only track clicks; dropped when comparing URLs.
_TRACKING_PREFIXES = ("utm_", "fbclid", "gclid", "mc_cid", "mc_eid", "ref_src")


class DiscoveryCancelled(RuntimeError):
    """Raised by :meth:`ArticleDiscoverer.discover` after :meth:`~ArticleDiscoverer.cancel`."""


def build_query(interest: Interest) -> str:
    """The search query for an interest: its value only (no host/run metadata)."""
    return _WS.sub(" ", interest.value).strip()


def normalize_url(url: str) -> str:
    """Canonical form used for de-duplication.

    Lower-cases scheme/host, drops ``www.``, default ports, fragments, tracking
    parameters and a trailing slash; keeps the remaining query in sorted order.
    """
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    port = parts.port
    if port and not (
        (parts.scheme == "http" and port == 80) or (parts.scheme == "https" and port == 443)
    ):
        host = f"{host}:{port}"
    query = sorted(
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith(_TRACKING_PREFIXES)
    )
    path = parts.path.rstrip("/") or ""
    # http and https variants of the same page are the same article.
    return urlunsplit(("", host, path, urlencode(query), ""))


class ArticleDiscoverer:
    """Runs one interest against the :class:`SearchProvider` (design §5.3).

    * builds the query from the interest value only (SRS-BU-UBR-03);
    * de-duplicates by normalized URL (within one call, and across calls until
      :meth:`reset`, so one article is never a candidate for two interests);
    * caps candidates per interest (``max_results_per_interest``);
    * supports cooperative cancellation for the run timeout (Scenario 4):
      :meth:`cancel` makes the in-flight and every later :meth:`discover` raise
      :class:`DiscoveryCancelled` instead of returning results.

    A provider failure for one interest is logged and yields ``[]`` so the
    other interests still run.
    """

    def __init__(
        self,
        provider: SearchProvider,
        *,
        max_results_per_interest: int = 10,
        query_builder: Callable[[Interest], str] = build_query,
        dedupe_across_interests: bool = True,
    ) -> None:
        if max_results_per_interest < 1:
            raise ValueError("max_results_per_interest must be >= 1")
        self.provider = provider
        self.max_results_per_interest = int(max_results_per_interest)
        self.query_builder = query_builder
        self.dedupe_across_interests = dedupe_across_interests
        self._cancel = threading.Event()
        self._seen: set[str] = set()
        self._lock = threading.Lock()

    @classmethod
    def from_settings(cls, provider: SearchProvider, settings: Settings) -> ArticleDiscoverer:
        return cls(provider, max_results_per_interest=settings.search.max_results)

    # -- cancellation -------------------------------------------------------------

    def cancel(self) -> None:
        """Request cooperative cancellation (thread-safe; e.g. from the timeout monitor)."""
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def reset(self) -> None:
        """Clear cancellation and the cross-interest URL memory (start of a new run)."""
        self._cancel.clear()
        with self._lock:
            self._seen.clear()

    def _check_cancelled(self) -> None:
        if self._cancel.is_set():
            raise DiscoveryCancelled("article discovery cancelled")

    # -- discovery ----------------------------------------------------------------

    def discover(self, interest: Interest) -> list[Article]:
        """Return up to ``max_results_per_interest`` unique candidates for ``interest``."""
        self._check_cancelled()
        query = self.query_builder(interest)
        if not query:
            return []
        try:
            raw = self.provider.search(query)
        except SearchProviderError as exc:
            log.warning("search failed for interest %s: %s", interest.interest_id, exc)
            raw = []
        self._check_cancelled()

        results: list[Article] = []
        local_seen: set[str] = set()
        with self._lock:
            for article in raw:
                if not article.url:
                    continue
                key = normalize_url(article.url)
                if key in local_seen or (self.dedupe_across_interests and key in self._seen):
                    continue
                local_seen.add(key)
                article.interest_id = interest.interest_id
                results.append(article)
                if len(results) >= self.max_results_per_interest:
                    break
            if self.dedupe_across_interests:
                self._seen.update(local_seen)
        return results

    def discover_all(self, interests: Iterable[Interest]) -> dict[str, list[Article]]:
        """``{interest_id: candidates}`` for every interest (stops on cancellation)."""
        return {i.interest_id: self.discover(i) for i in interests}
