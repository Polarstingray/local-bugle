"""Article search providers (Strategy + Adapter, design §4.1 "Article Discovery Interface").

:class:`SearchProvider` is the narrow interface the :class:`ArticleDiscoverer`
depends on. Two adapters are provided and selected entirely by configuration
(Req. §9):

* :class:`SearxngProvider` — a self-hosted SearXNG instance
  (``GET {base_url}/search?q=...&format=json&categories=news``), no per-query cost.
* :class:`BraveSearchProvider` — the hosted Brave Search news API, authenticated
  with an ``X-Subscription-Token`` read from an environment secret (NFR-04).

Only the query string (the interest text) is sent; requests carry a generic
User-Agent and no host or run metadata.
"""

from __future__ import annotations

import html
import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from local_bugle.config import ConfigError, SearchSettings, Settings, resolve_secret
from local_bugle.models import Article

__all__ = [
    "BRAVE_DEFAULT_KEY_ENV",
    "BRAVE_NEWS_URL",
    "USER_AGENT",
    "BraveSearchProvider",
    "SearchProvider",
    "SearchProviderError",
    "SearxngProvider",
    "build_search_provider",
]

log = logging.getLogger(__name__)

#: Generic client name; never includes user/host details (privacy constraint).
USER_AGENT = "LocalBugle/0.1 (+self-hosted)"
BRAVE_NEWS_URL = "https://api.search.brave.com/res/v1/news/search"
#: Env var consulted for the Brave key when ``search.api_key_env`` is unset.
BRAVE_DEFAULT_KEY_ENV = "BRAVE_SEARCH_API_KEY"

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


class SearchProviderError(RuntimeError):
    """The search backend could not be queried or returned an unusable response."""


def clean_text(value: Any) -> str:
    """Strip HTML tags/entities (Brave highlights with ``<strong>``) and collapse whitespace."""
    if not isinstance(value, str):
        return ""
    return _WS.sub(" ", html.unescape(_TAG.sub("", value))).strip()


def _host(url: str) -> str:
    host = urlsplit(url).hostname or ""
    return host.removeprefix("www.")


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _is_http_url(url: Any) -> bool:
    return isinstance(url, str) and urlsplit(url).scheme in ("http", "https")


class SearchProvider(ABC):
    """Abstract search backend: ``search(query) -> list[Article]`` (unscored candidates)."""

    name: str = "search"

    @abstractmethod
    def search(self, query: str) -> list[Article]:
        """Return article candidates for ``query``.

        Raises :class:`SearchProviderError` on transport, HTTP or parse failure.
        """

    def close(self) -> None:  # noqa: B027  # pragma: no cover - optional hook
        """Release resources (owned HTTP clients)."""


class _HttpSearchProvider(SearchProvider):
    """Shared httpx plumbing; a caller-supplied client is used as-is and not closed."""

    def __init__(
        self,
        *,
        max_results: int = 10,
        timeout_seconds: float = 20.0,
        client: httpx.Client | None = None,
    ) -> None:
        if max_results < 1:
            raise ValueError("max_results must be >= 1")
        self.max_results = int(max_results)
        self.timeout_seconds = float(timeout_seconds)
        self._client = client
        self._owned: httpx.Client | None = None

    def _http(self) -> httpx.Client:
        if self._client is not None:
            return self._client
        if self._owned is None:
            self._owned = httpx.Client(
                timeout=self.timeout_seconds,
                follow_redirects=True,
                headers={"User-Agent": USER_AGENT},
            )
        return self._owned

    def _get_json(
        self, url: str, params: Mapping[str, Any], headers: Mapping[str, str] | None = None
    ) -> Any:
        try:
            response = self._http().get(url, params=dict(params), headers=dict(headers or {}))
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            raise SearchProviderError(
                f"{self.name} returned HTTP {exc.response.status_code}"
            ) from exc
        except httpx.HTTPError as exc:
            raise SearchProviderError(f"{self.name} request failed: {exc}") from exc
        except ValueError as exc:  # JSON decode
            raise SearchProviderError(f"{self.name} returned invalid JSON") from exc

    def close(self) -> None:
        if self._owned is not None:
            self._owned.close()
            self._owned = None


class SearxngProvider(_HttpSearchProvider):
    """Queries a self-hosted SearXNG instance's JSON API (news category)."""

    name = "searxng"

    def __init__(self, base_url: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if not base_url:
            raise ValueError("SearXNG base_url is required")
        self.base_url = base_url.rstrip("/")

    def search(self, query: str) -> list[Article]:
        query = query.strip()
        if not query:
            return []
        data = self._get_json(
            f"{self.base_url}/search",
            {"q": query, "format": "json", "categories": "news"},
            {"Accept": "application/json"},
        )
        if not isinstance(data, dict):
            raise SearchProviderError("searxng response is not a JSON object")
        results = data.get("results") or []
        articles: list[Article] = []
        for item in results if isinstance(results, list) else []:
            if not isinstance(item, dict) or not _is_http_url(item.get("url")):
                continue
            url = item["url"]
            title = clean_text(item.get("title")) or url
            articles.append(
                Article(
                    url=url,
                    title=title,
                    snippet=clean_text(item.get("content")),
                    source_name=_host(url),
                    published_at=_parse_datetime(item.get("publishedDate")),
                )
            )
            if len(articles) >= self.max_results:
                break
        return articles

    def __repr__(self) -> str:
        return f"SearxngProvider(base_url={self.base_url!r})"


class BraveSearchProvider(_HttpSearchProvider):
    """Queries the Brave Search news API (hosted; per-query cost)."""

    name = "brave"

    def __init__(self, api_key: str, *, endpoint: str = BRAVE_NEWS_URL, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if not api_key:
            raise ValueError("Brave Search API key is required")
        self._api_key = api_key
        self.endpoint = endpoint

    def search(self, query: str) -> list[Article]:
        query = query.strip()
        if not query:
            return []
        data = self._get_json(
            self.endpoint,
            {"q": query, "count": min(self.max_results, 50)},
            {"Accept": "application/json", "X-Subscription-Token": self._api_key},
        )
        if not isinstance(data, dict):
            raise SearchProviderError("brave response is not a JSON object")
        results = data.get("results") or []
        articles: list[Article] = []
        for item in results if isinstance(results, list) else []:
            if not isinstance(item, dict) or not _is_http_url(item.get("url")):
                continue
            url = item["url"]
            meta = item.get("meta_url") if isinstance(item.get("meta_url"), dict) else {}
            source = clean_text(meta.get("hostname")).removeprefix("www.") or _host(url)
            articles.append(
                Article(
                    url=url,
                    title=clean_text(item.get("title")) or url,
                    snippet=clean_text(item.get("description")),
                    source_name=source,
                    published_at=_parse_datetime(item.get("page_age")),
                )
            )
            if len(articles) >= self.max_results:
                break
        return articles

    def __repr__(self) -> str:  # never include the key
        return "BraveSearchProvider()"


def build_search_provider(
    settings: Settings | SearchSettings,
    *,
    environ: Mapping[str, str] | None = None,
    client: httpx.Client | None = None,
) -> SearchProvider:
    """Build the configured provider. Raises :class:`ConfigError` if a secret is missing."""
    env_file = settings.env_file if isinstance(settings, Settings) else None
    search = settings.search if isinstance(settings, Settings) else settings
    common: dict[str, Any] = {
        "max_results": search.max_results,
        "timeout_seconds": search.timeout_seconds,
        "client": client,
    }
    if search.provider == "searxng":
        return SearxngProvider(search.base_url, **common)
    if search.provider == "brave":
        key_env = search.api_key_env or BRAVE_DEFAULT_KEY_ENV
        key = resolve_secret(key_env, env_file=env_file, environ=environ)
        if not key:
            raise ConfigError(f"Brave Search needs an API key in env var {key_env}")
        return BraveSearchProvider(key, **common)
    raise ConfigError(f"unknown search provider {search.provider!r}")  # pragma: no cover
