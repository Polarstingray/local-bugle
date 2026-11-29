"""Shared httpx plumbing for HTTP-based export destinations."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import httpx

from local_bugle.export.base import DEFAULT_TIMEOUT_SECONDS, USER_AGENT, ExportError

__all__ = ["HttpClientMixin", "raise_for_status"]


class HttpClientMixin:
    """Gives a destination a client: the injected one (kept open), or a short-lived own one.

    Credentials go on each request (or on the short-lived client), never on a
    client shared with other components.
    """

    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    verify_tls: bool = True
    _client: httpx.Client | None = None

    def _init_http(
        self,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        verify_tls: bool = True,
        client: httpx.Client | None = None,
    ) -> None:
        self.timeout_seconds = float(timeout_seconds)
        self.verify_tls = bool(verify_tls)
        self._client = client

    @contextmanager
    def _http(self) -> Iterator[httpx.Client]:
        if self._client is not None:
            yield self._client
            return
        client = httpx.Client(
            timeout=self.timeout_seconds,
            verify=self.verify_tls,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )
        try:
            yield client
        finally:
            client.close()


def raise_for_status(response: httpx.Response, what: str) -> httpx.Response:
    """Raise :class:`ExportError` (without echoing secrets) on a non-2xx response."""
    if response.is_success:
        return response
    raise ExportError(f"{what} failed: HTTP {response.status_code}")
