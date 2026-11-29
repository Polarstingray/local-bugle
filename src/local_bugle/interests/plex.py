"""Plex interest source (Req. 8.1).

Reads the watch history of the single configured account from the Plex Media
Server API (``GET /status/sessions/history/all``, newest first) and derives:

* **recently watched** titles: the first ``recent_limit`` distinct titles by
  ``viewedAt`` descending, and
* **most watched** titles: the ``most_watched_limit`` titles with the highest
  play count across the fetched history window.

For episodes the show (``grandparentTitle``) is the interest; for tracks the
artist (``grandparentTitle``). Episode/track titles themselves are rarely
useful search topics and are only emitted when ``include_item_titles`` is set.
Requests are GET-only and authenticated with the account's ``X-Plex-Token``.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

import httpx

from local_bugle.interests.base import (
    DEFAULT_TIMEOUT_SECONDS,
    HttpInterestSource,
    InterestSourceError,
    normalize_value,
    strip_trailing_slash,
)
from local_bugle.models import Interest, SourceType, utcnow

__all__ = ["HISTORY_PATH", "PlexSource"]

HISTORY_PATH = "/status/sessions/history/all"
_GROUPED_TYPES = {"episode", "season", "track", "album"}


class PlexSource(HttpInterestSource):
    """Recently-watched and most-watched titles for one Plex account."""

    source_type = SourceType.PLEX

    def __init__(
        self,
        source_id: str,
        *,
        base_url: str,
        token: str,
        account_id: int | str | None = None,
        retention_days: int = 30,
        recent_limit: int = 20,
        most_watched_limit: int = 10,
        history_size: int = 200,
        include_item_titles: bool = False,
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
        if not base_url:
            raise ValueError("Plex base_url is required")
        if not token:
            raise ValueError("Plex token is required")
        self.base_url = strip_trailing_slash(base_url)
        self._token = token  # held only by this instance (SRS-BU-UBR-04)
        self.account_id = account_id
        self.recent_limit = max(0, int(recent_limit))
        self.most_watched_limit = max(0, int(most_watched_limit))
        self.history_size = max(1, int(history_size))
        self.include_item_titles = bool(include_item_titles)

    # -- HTTP -------------------------------------------------------------------

    def _fetch_history(self) -> list[Mapping[str, Any]]:
        params: dict[str, Any] = {
            "sort": "viewedAt:desc",
            "X-Plex-Container-Start": 0,
            "X-Plex-Container-Size": self.history_size,
        }
        if self.account_id is not None and str(self.account_id) != "":
            params["accountID"] = self.account_id
        headers = {"X-Plex-Token": self._token, "Accept": "application/json"}
        client, owned = self._open_client()
        try:
            response = client.get(f"{self.base_url}{HISTORY_PATH}", params=params, headers=headers)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            raise InterestSourceError(
                f"Plex history request failed: HTTP {exc.response.status_code}"
            ) from exc
        except httpx.HTTPError as exc:
            raise InterestSourceError(f"Plex history request failed: {type(exc).__name__}") from exc
        except ValueError as exc:
            raise InterestSourceError("Plex returned a non-JSON response") from exc
        finally:
            if owned:
                client.close()
        container = payload.get("MediaContainer") if isinstance(payload, dict) else None
        if not isinstance(container, dict):
            raise InterestSourceError("Plex response has no MediaContainer")
        items = container.get("Metadata") or []
        if not isinstance(items, list):
            raise InterestSourceError("Plex MediaContainer.Metadata is not a list")
        return [i for i in items if isinstance(i, dict)]

    # -- parsing ----------------------------------------------------------------

    @staticmethod
    def primary_title(item: Mapping[str, Any]) -> str:
        """The interest-worthy title of one history entry (show/artist for episodes/tracks)."""
        kind = str(item.get("type") or "").lower()
        if kind in _GROUPED_TYPES:
            title = normalize_value(item.get("grandparentTitle")) or normalize_value(
                item.get("parentTitle")
            )
            if title:
                return title
        return normalize_value(item.get("title"))

    def _titles_for(self, item: Mapping[str, Any]) -> list[str]:
        titles = [self.primary_title(item)]
        kind = str(item.get("type") or "").lower()
        if self.include_item_titles and kind in _GROUPED_TYPES:
            titles.append(normalize_value(item.get("title")))
        return [t for t in titles if t]

    def recently_watched(self, history: Iterable[Mapping[str, Any]]) -> list[str]:
        ordered = sorted(history, key=lambda i: _as_int(i.get("viewedAt")), reverse=True)
        out: list[str] = []
        seen: set[str] = set()
        primaries: set[str] = set()
        for item in ordered:
            primary = self.primary_title(item)
            if not primary:
                continue
            if primary.casefold() not in primaries:
                if len(primaries) >= self.recent_limit:
                    break
                primaries.add(primary.casefold())
            for title in self._titles_for(item):
                key = title.casefold()
                if key not in seen:
                    seen.add(key)
                    out.append(title)
        return out

    def most_watched(self, history: Iterable[Mapping[str, Any]]) -> list[str]:
        counts: Counter[str] = Counter()
        display: dict[str, str] = {}
        last_seen: dict[str, int] = {}
        for item in history:
            title = self.primary_title(item)
            if not title:
                continue
            key = title.casefold()
            counts[key] += 1
            display.setdefault(key, title)
            last_seen[key] = max(last_seen.get(key, 0), _as_int(item.get("viewedAt")))
        ranked = sorted(counts, key=lambda k: (-counts[k], -last_seen[k], k))
        return [display[k] for k in ranked[: self.most_watched_limit]]

    def fetch(self) -> list[Interest]:
        now = utcnow()
        history = self._fetch_history()
        values = self.recently_watched(history) + self.most_watched(history)
        return self._make_interests(values, now)


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0
