"""Calibre-Web export destination (Req. §7/§10, design §8 "Calibre export mechanism").

The design delivers to Calibre through **Calibre-Web/COPS** rather than writing
directly into a Calibre library folder. Direct writes would need write access
to Calibre's ``metadata.db`` and could corrupt it. As with Kavita, readers then
pull the paper over Calibre-Web's OPDS catalog (``/opds``).

Delivery uses Calibre-Web's normal web endpoints, the same ones its own upload
button uses. Uploads must be enabled in Calibre-Web, and the configured user
needs the "upload" permission:

1. ``GET /login`` to read the CSRF token, then ``POST /login`` (form fields
   ``username``, ``password``, ``csrf_token``) to start a session.
2. ``GET /`` to get a fresh CSRF token, then ``POST /upload`` as multipart
   with the file in the ``btn-upload`` field (the CSRF token goes in the
   ``X-CSRFToken`` header too).

COPS is read-only and cannot accept uploads. With a COPS front end, point a
Kavita-style ``library_path`` workflow at the Calibre library instead. That is
out of scope for v1.

**Pruning** (``per_destination_retention_days``): the OPDS search feed
(``/opds/search/<query>``, HTTP Basic auth) lists issues whose author is
"The Local Bugle" and whose title starts with "The Local Bugle". Any such issue
whose ``<updated>`` timestamp is older than the cutoff is deleted with
``POST /delete/<book_id>``. Books by other authors are never touched.
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import ClassVar
from urllib.parse import quote

import httpx

from local_bugle.assembly.assembler import MASTHEAD_TITLE
from local_bugle.export.base import ExportDestination, ExportError, paper_files
from local_bugle.export.http import HttpClientMixin, raise_for_status
from local_bugle.models import DeliveryResult, DestinationType, Paper, ensure_utc

__all__ = ["DELETE_PATH", "LOGIN_PATH", "OPDS_SEARCH_PATH", "UPLOAD_PATH", "CalibreExport"]

log = logging.getLogger(__name__)

LOGIN_PATH = "/login"
UPLOAD_PATH = "/upload"
DELETE_PATH = "/delete/{book_id}"
OPDS_SEARCH_PATH = "/opds/search/{query}"

_CSRF = re.compile(
    r"""<input[^>]*name=["']csrf_token["'][^>]*value=["']([^"']+)["']"""
    r"""|<input[^>]*value=["']([^"']+)["'][^>]*name=["']csrf_token["']""",
    re.IGNORECASE,
)
_CSRF_META = re.compile(
    r"""<meta[^>]*name=["']csrf-token["'][^>]*content=["']([^"']+)["']""", re.IGNORECASE
)
_BOOK_ID = re.compile(r"/opds/(?:download|cover)/(\d+)")
_ATOM = "{http://www.w3.org/2005/Atom}"


def _csrf_token(text: str) -> str | None:
    match = _CSRF.search(text) or _CSRF_META.search(text)
    if not match:
        return None
    return next(g for g in match.groups() if g)


class CalibreExport(HttpClientMixin, ExportDestination):
    """Upload the paper to Calibre-Web (login + ``POST /upload``)."""

    destination_type: ClassVar[DestinationType] = DestinationType.CALIBRE
    supports_pruning: ClassVar[bool] = True

    def __init__(
        self,
        destination_id: str,
        *,
        base_url: str,
        username: str,
        password: str,
        formats: list[str] | tuple[str, ...] = ("epub",),
        retention_days: int | None = None,
        timeout_seconds: float = 60.0,
        verify_tls: bool = True,
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(destination_id, retention_days)
        self._init_http(timeout_seconds, verify_tls, client)
        if not base_url:
            raise ValueError("base_url is required")
        if not username or not password:
            raise ValueError("username and password are required")
        self.base_url = base_url.rstrip("/")
        self.username = username
        self._password = password
        self.formats = tuple(formats) or ("epub",)

    # -- session ------------------------------------------------------------------

    def login(self, client: httpx.Client) -> None:
        """Start an authenticated Calibre-Web session on ``client``."""
        try:
            page = client.get(f"{self.base_url}{LOGIN_PATH}")
            raise_for_status(page, "Calibre-Web login page")
            data = {
                "username": self.username,
                "password": self._password,
                "remember_me": "on",
                "next": "/",
                "submit": "",
            }
            token = _csrf_token(page.text)
            if token:
                data["csrf_token"] = token
            response = client.post(f"{self.base_url}{LOGIN_PATH}", data=data)
        except httpx.HTTPError as exc:
            raise ExportError(f"Calibre-Web login failed: {type(exc).__name__}") from exc
        raise_for_status(response, "Calibre-Web login")
        # A failed login re-renders the login form (HTTP 200) instead of redirecting.
        if response.url.path.rstrip("/").endswith(LOGIN_PATH) or 'name="password"' in (
            response.text or ""
        ):
            raise ExportError("Calibre-Web login rejected (check username/password)")

    def _fresh_csrf(self, client: httpx.Client) -> str | None:
        page = client.get(f"{self.base_url}/")
        raise_for_status(page, "Calibre-Web index")
        return _csrf_token(page.text)

    # -- delivery -----------------------------------------------------------------

    def deliver(self, paper: Paper) -> DeliveryResult:
        files = paper_files(paper, self.formats)
        uploaded: list[str] = []
        with self._http() as client:
            self.login(client)
            for f in files:
                self._upload(client, f)
                uploaded.append(f.name)
        return self.ok(f"uploaded {', '.join(uploaded)} to Calibre-Web")

    def _upload(self, client: httpx.Client, path: Path) -> None:
        mime = "application/pdf" if path.suffix == ".pdf" else "application/epub+zip"
        try:
            token = self._fresh_csrf(client)
            headers = {"X-CSRFToken": token} if token else {}
            data = {"csrf_token": token} if token else {}
            with path.open("rb") as fh:
                response = client.post(
                    f"{self.base_url}{UPLOAD_PATH}",
                    files={"btn-upload": (path.name, fh, mime)},
                    data=data,
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            raise ExportError(f"Calibre-Web upload failed: {type(exc).__name__}") from exc
        raise_for_status(response, "Calibre-Web upload")
        if response.url.path.rstrip("/").endswith(LOGIN_PATH):
            raise ExportError("Calibre-Web upload redirected to login (no upload permission?)")

    # -- pruning ------------------------------------------------------------------

    def list_issues(self, client: httpx.Client) -> list[tuple[int, str, datetime | None]]:
        """``(book_id, title, updated)`` for every book this system uploaded."""
        url = f"{self.base_url}{OPDS_SEARCH_PATH.format(query=quote(MASTHEAD_TITLE))}"
        try:
            response = client.get(url, auth=(self.username, self._password))
        except httpx.HTTPError as exc:
            raise ExportError(f"Calibre-Web OPDS search failed: {type(exc).__name__}") from exc
        raise_for_status(response, "Calibre-Web OPDS search")
        try:
            root = ET.fromstring(response.content)
        except ET.ParseError as exc:
            raise ExportError("Calibre-Web OPDS search returned invalid XML") from exc
        issues: list[tuple[int, str, datetime | None]] = []
        for entry in root.iter(f"{_ATOM}entry"):
            title = (entry.findtext(f"{_ATOM}title") or "").strip()
            authors = [
                (a.findtext(f"{_ATOM}name") or "").strip() for a in entry.iter(f"{_ATOM}author")
            ]
            if not title.startswith(MASTHEAD_TITLE) or MASTHEAD_TITLE not in authors:
                continue
            book_id = None
            for link in entry.iter(f"{_ATOM}link"):
                match = _BOOK_ID.search(link.get("href", ""))
                if match:
                    book_id = int(match.group(1))
                    break
            if book_id is None:
                continue
            stamp = entry.findtext(f"{_ATOM}updated") or entry.findtext(f"{_ATOM}published")
            issues.append((book_id, title, _parse_ts(stamp)))
        return issues

    def prune(self, older_than: datetime) -> int:
        cutoff = ensure_utc(older_than)
        removed = 0
        with self._http() as client:
            stale = [
                (bid, t)
                for bid, t, ts in self.list_issues(client)
                if ts is not None and ts < cutoff
            ]
            if not stale:
                return 0
            self.login(client)
            for book_id, title in stale:
                token = self._fresh_csrf(client)
                try:
                    response = client.post(
                        f"{self.base_url}{DELETE_PATH.format(book_id=book_id)}",
                        data={"csrf_token": token} if token else {},
                        headers={"X-CSRFToken": token} if token else {},
                    )
                except httpx.HTTPError as exc:
                    raise ExportError(f"Calibre-Web delete failed: {type(exc).__name__}") from exc
                raise_for_status(response, f"Calibre-Web delete of book {book_id}")
                removed += 1
                log.info("Calibre destination %s pruned %r", self.destination_id, title)
        return removed


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return ensure_utc(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
    except ValueError:
        return None
