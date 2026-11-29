"""Abstract :class:`InterestSource` (Strategy pattern) and shared helpers.

Every concrete source is *read-only* with respect to the service it polls and
holds only its own credentials (credential scoping, SRS-BU-UBR-04): secrets are
resolved once by :mod:`local_bugle.interests.factory` and handed to exactly one
source instance, never stored in configuration or shared.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any, ClassVar

import httpx

from local_bugle.models import Interest, SourceType, ensure_utc, utcnow

__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "USER_AGENT",
    "HttpInterestSource",
    "InterestSource",
    "InterestSourceError",
    "normalize_value",
    "value_key",
]

#: Generic client name; never includes user/host details (privacy constraint).
USER_AGENT = "LocalBugle/0.1 (+self-hosted)"
DEFAULT_TIMEOUT_SECONDS = 20.0

_WHITESPACE = re.compile(r"\s+")


class InterestSourceError(RuntimeError):
    """A source could not be polled (network, auth, parse or configuration error)."""


def normalize_value(value: Any) -> str:
    """Trim and collapse internal whitespace; non-strings become ``""``."""
    if not isinstance(value, str):
        return ""
    return _WHITESPACE.sub(" ", value).strip()


def value_key(value: str) -> str:
    """Case-insensitive identity of an interest value within one source."""
    return normalize_value(value).casefold()


class InterestSource(ABC):
    """A read-only provider of interests (Strategy).

    ``fetch()`` returns the interests currently signalled by the source. The
    returned :class:`Interest` objects carry ``source_id`` and
    ``discovered_at``; ``expires_at`` is assigned by the
    :class:`~local_bugle.interests.store.InterestStore` from ``retention_days``.
    """

    source_type: ClassVar[SourceType]

    def __init__(self, source_id: str, retention_days: int = 30) -> None:
        if not source_id:
            raise ValueError("source_id is required")
        if retention_days < 0:
            raise ValueError("retention_days must be >= 0")
        self.source_id = source_id
        self.retention_days = int(retention_days)

    @abstractmethod
    def fetch(self) -> list[Interest]:
        """Poll the source and return its current interests.

        Raises :class:`InterestSourceError` (or any exception) on failure; the
        store isolates one source's failure from the others.
        """

    # -- helpers for subclasses -------------------------------------------------

    def expires_at(self, discovered_at: datetime) -> datetime:
        """``discovered_at + retention_days`` (SRS Req. 3.2)."""
        return ensure_utc(discovered_at) + timedelta(days=self.retention_days)

    def _make_interests(self, values: Iterable[Any], now: datetime | None = None) -> list[Interest]:
        """Build deduplicated (case-insensitive) interests, preserving first-seen order."""
        now = ensure_utc(now) if now is not None else utcnow()
        seen: set[str] = set()
        out: list[Interest] = []
        for raw in values:
            value = normalize_value(raw)
            key = value.casefold()
            if not value or key in seen:
                continue
            seen.add(key)
            out.append(Interest(source_id=self.source_id, value=value, discovered_at=now))
        return out

    def __repr__(self) -> str:  # never include credentials
        return f"{type(self).__name__}(source_id={self.source_id!r})"


class HttpInterestSource(InterestSource):
    """Base for sources that talk HTTP via :mod:`httpx`.

    A caller-supplied ``client`` is used as-is (and not closed); otherwise a
    short-lived client is created per ``fetch()``. Credentials are attached
    per request by the subclass, never to a shared client.
    """

    def __init__(
        self,
        source_id: str,
        retention_days: int = 30,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        verify_tls: bool = True,
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(source_id, retention_days)
        self.timeout_seconds = float(timeout_seconds)
        self.verify_tls = bool(verify_tls)
        self._client = client

    def _open_client(self) -> tuple[httpx.Client, bool]:
        """Return ``(client, owned)``; owned clients must be closed by the caller."""
        if self._client is not None:
            return self._client, False
        client = httpx.Client(
            timeout=self.timeout_seconds,
            verify=self.verify_tls,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )
        return client, True


def strip_trailing_slash(url: str) -> str:
    return url.rstrip("/")
