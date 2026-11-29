"""Kavita interest source (Req. 8.2).

Authenticates with the user's Kavita API key
(``POST /api/Plugin/authenticate?apiKey=...&pluginName=...`` returns a JWT) and
then reads, for that user only:

* **in progress** series: ``POST /api/Series/on-deck``;
* **recently read** series: ``POST /api/Series/all-v2`` filtered to read
  progress > 0 and sorted by read progress (last read) descending;
* **completed** series: ``POST /api/Series/all-v2`` filtered to read
  progress = 100.

For every series the title *and* each author (``writers`` from
``GET /api/Series/metadata?seriesId=...``) are emitted as **separate** interests
(Req. 8.2). The POST endpoints above are Kavita's query endpoints; nothing is
modified on the server. The JWT lives only for the duration of one ``fetch()``.
"""

from __future__ import annotations

import logging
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

__all__ = [
    "AUTH_PATH",
    "FILTER_PATH",
    "METADATA_PATH",
    "ON_DECK_PATH",
    "PLUGIN_NAME",
    "KavitaSource",
]

log = logging.getLogger(__name__)

AUTH_PATH = "/api/Plugin/authenticate"
ON_DECK_PATH = "/api/Series/on-deck"
FILTER_PATH = "/api/Series/all-v2"
METADATA_PATH = "/api/Series/metadata"
PLUGIN_NAME = "LocalBugle"

# Kavita FilterV2 enum values (Kavita >= 0.7.10).
_FIELD_READ_PROGRESS = 20
_CMP_EQUAL = 0
_CMP_GREATER_THAN = 1
_COMBINATION_AND = 1
_SORT_READ_PROGRESS = 7

AUTHOR_KEYS = ("writers", "authors")


def _filter_body(comparison: int, value: str, limit: int) -> dict[str, Any]:
    return {
        "id": 0,
        "name": None,
        "statements": [{"comparison": comparison, "field": _FIELD_READ_PROGRESS, "value": value}],
        "combination": _COMBINATION_AND,
        "sortOptions": {"sortField": _SORT_READ_PROGRESS, "isAscending": False},
        "limitTo": limit,
    }


class KavitaSource(HttpInterestSource):
    """In-progress, recently-read and completed series (titles and authors) from Kavita."""

    source_type = SourceType.KAVITA

    def __init__(
        self,
        source_id: str,
        *,
        base_url: str,
        api_key: str,
        retention_days: int = 30,
        max_series: int = 20,
        include_in_progress: bool = True,
        include_recently_read: bool = True,
        include_completed: bool = True,
        include_authors: bool = True,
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
            raise ValueError("Kavita base_url is required")
        if not api_key:
            raise ValueError("Kavita api_key is required")
        self.base_url = strip_trailing_slash(base_url)
        self._api_key = api_key  # held only by this instance (SRS-BU-UBR-04)
        self.max_series = max(1, int(max_series))
        self.include_in_progress = bool(include_in_progress)
        self.include_recently_read = bool(include_recently_read)
        self.include_completed = bool(include_completed)
        self.include_authors = bool(include_authors)

    # -- HTTP -------------------------------------------------------------------

    def _request(
        self, client: httpx.Client, method: str, path: str, what: str, **kwargs: Any
    ) -> Any:
        try:
            response = client.request(method, f"{self.base_url}{path}", **kwargs)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            raise InterestSourceError(
                f"Kavita {what} failed: HTTP {exc.response.status_code}"
            ) from exc
        except httpx.HTTPError as exc:
            raise InterestSourceError(f"Kavita {what} failed: {type(exc).__name__}") from exc
        except ValueError as exc:
            raise InterestSourceError(f"Kavita {what} returned a non-JSON response") from exc

    def authenticate(self, client: httpx.Client) -> str:
        """Exchange the API key for a JWT."""
        data = self._request(
            client,
            "POST",
            AUTH_PATH,
            "authentication",
            params={"apiKey": self._api_key, "pluginName": PLUGIN_NAME},
        )
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            raise InterestSourceError("Kavita authentication returned no token")
        return token

    def _series_list(
        self, client: httpx.Client, headers: Mapping[str, str], path: str, what: str, **kw: Any
    ) -> list[Mapping[str, Any]]:
        params = {"pageNumber": 1, "pageSize": self.max_series, **kw.pop("params", {})}
        data = self._request(client, "POST", path, what, headers=headers, params=params, **kw)
        if not isinstance(data, list):
            raise InterestSourceError(f"Kavita {what} did not return a list")
        return [s for s in data if isinstance(s, dict)][: self.max_series]

    def _authors(
        self, client: httpx.Client, headers: Mapping[str, str], series: Mapping[str, Any]
    ) -> list[str]:
        inline = _people(series)
        if inline:
            return inline
        series_id = series.get("id")
        if series_id is None:
            return []
        try:
            data = self._request(
                client,
                "GET",
                METADATA_PATH,
                "series metadata",
                headers=headers,
                params={"seriesId": series_id},
            )
        except InterestSourceError as exc:
            log.warning("Kavita source %s: no authors for one series: %s", self.source_id, exc)
            return []
        return _people(data) if isinstance(data, dict) else []

    def collect_series(self, client: httpx.Client, token: str) -> list[Mapping[str, Any]]:
        """In-progress, recently-read and completed series, deduplicated by id/name."""
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        lists: list[list[Mapping[str, Any]]] = []
        if self.include_in_progress:
            lists.append(
                self._series_list(
                    client, headers, ON_DECK_PATH, "in-progress query", params={"libraryId": 0}
                )
            )
        if self.include_recently_read:
            lists.append(
                self._series_list(
                    client,
                    headers,
                    FILTER_PATH,
                    "recently-read query",
                    json=_filter_body(_CMP_GREATER_THAN, "0", self.max_series),
                )
            )
        if self.include_completed:
            lists.append(
                self._series_list(
                    client,
                    headers,
                    FILTER_PATH,
                    "completed query",
                    json=_filter_body(_CMP_EQUAL, "100", self.max_series),
                )
            )
        seen: set[Any] = set()
        merged: list[Mapping[str, Any]] = []
        for series in (s for lst in lists for s in lst):
            key = series.get("id") if series.get("id") is not None else series_title(series)
            if key in seen or not series_title(series):
                continue
            seen.add(key)
            merged.append(series)
        return merged

    def fetch(self) -> list[Interest]:
        now = utcnow()
        client, owned = self._open_client()
        try:
            token = self.authenticate(client)
            series_list = self.collect_series(client, token)
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            values: list[str] = []
            for series in series_list:
                values.append(series_title(series))
                if self.include_authors:
                    values.extend(self._authors(client, headers, series))
        finally:
            if owned:
                client.close()
        return self._make_interests(values, now)


def series_title(series: Mapping[str, Any]) -> str:
    for key in ("localizedName", "name", "originalName", "seriesName", "title"):
        title = normalize_value(series.get(key))
        if title:
            return title
    return ""


def _people(data: Mapping[str, Any]) -> list[str]:
    names: list[str] = []
    for key in AUTHOR_KEYS:
        names.extend(_names(data.get(key)))
    return names


def _names(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        return [normalize_value(value)] if normalize_value(value) else []
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for person in value:
        name = normalize_value(person.get("name") if isinstance(person, dict) else person)
        if name:
            out.append(name)
    return out
