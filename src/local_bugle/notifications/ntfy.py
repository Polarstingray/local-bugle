"""ntfy notification backend (https://docs.ntfy.sh/publish/).

Publishes with ``POST {server_url}/{topic}``. The body is the message text and
these headers are set:

* ``Title``: the notice title (RFC 2047-encoded if it is not ASCII);
* ``Tags``: comma-separated tags (ntfy turns known names into emoji);
* ``Click``: the paper link, opened when the notification is tapped;
* ``Priority``: ``high`` for failures, ``default`` for successes;
* ``Authorization: Bearer <token>``, only if a token is configured
  (protected topics / self-hosted servers).
"""

from __future__ import annotations

import base64
from urllib.parse import quote

import httpx

from local_bugle.models import RunNotice
from local_bugle.notifications.base import NotificationBackend, NotificationError

__all__ = ["NtfyBackend", "encode_header"]

USER_AGENT = "LocalBugle/0.1 (+self-hosted)"


def encode_header(value: str) -> str:
    """Return ``value`` unchanged if ASCII, else as an RFC 2047 UTF-8 encoded-word.

    ntfy decodes encoded-words in headers such as ``Title`` and ``Tags``.
    """
    value = " ".join(value.split())
    try:
        value.encode("ascii")
        return value
    except UnicodeEncodeError:
        return "=?UTF-8?B?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


class NtfyBackend(NotificationBackend):
    """Publishes run notices to one ntfy topic (high priority for failures)."""

    def __init__(
        self,
        server_url: str,
        topic: str,
        *,
        token: str | None = None,
        timeout_seconds: float = 10.0,
        client: httpx.Client | None = None,
    ) -> None:
        if not server_url or not topic:
            raise ValueError("ntfy server_url and topic are required")
        self.server_url = server_url.rstrip("/")
        self.topic = topic.strip("/")
        self._token = token
        self.timeout_seconds = float(timeout_seconds)
        self._client = client

    @property
    def url(self) -> str:
        return f"{self.server_url}/{quote(self.topic, safe='')}"

    def headers_for(self, notice: RunNotice) -> dict[str, str]:
        headers = {
            "Title": encode_header(notice.title),
            "Priority": "default" if notice.success else "high",
            "User-Agent": USER_AGENT,
        }
        tags = list(notice.tags) or (["newspaper"] if notice.success else ["warning"])
        headers["Tags"] = encode_header(",".join(t.strip() for t in tags if t.strip()))
        if notice.link:
            headers["Click"] = notice.link
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def send(self, notice: RunNotice) -> None:
        body = notice.message.encode("utf-8")
        headers = self.headers_for(notice)
        try:
            if self._client is not None:
                response = self._client.post(self.url, content=body, headers=headers)
            else:
                with httpx.Client(timeout=self.timeout_seconds) as client:
                    response = client.post(self.url, content=body, headers=headers)
        except httpx.HTTPError as exc:
            raise NotificationError(f"ntfy publish failed: {type(exc).__name__}") from exc
        if not response.is_success:
            raise NotificationError(f"ntfy publish failed: HTTP {response.status_code}")
