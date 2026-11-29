"""Kavita export destination (Req. §10, design §4 "Kavita: delivered via OPDS").

**Implementation choice.** Kavita serves an OPDS *catalog* for readers to pull
from, but it has no standard OPDS endpoint (or any other API) for *pushing* a
new book. A library is simply a folder that Kavita scans. Delivery therefore
has two steps:

1. **Upload** the paper file(s) into the library, in one of two modes:

   * ``library_path`` (the usual one): a local or mounted folder that Kavita
     also sees, typically a shared docker volume. Files land in
     ``<library_path>/<series_folder>/`` (default series folder
     ``"The Local Bugle"``, because Kavita expects one folder per series).
     Each file is written to a temporary name and then moved into place.
   * ``upload_url``: an HTTP endpoint that stores files in that folder, such
     as a WebDAV share or a small upload sidecar. Each file is sent as
     ``PUT <upload_url>/<filename>`` (``upload_method: put``, the default) or
     as a multipart ``POST <upload_url>`` with a ``file`` field
     (``upload_method: post``). An optional bearer token comes from
     ``upload_token_env``.

2. **Scan**: authenticate with the Kavita API key
   (``POST /api/Plugin/authenticate``, which returns a JWT) and call
   ``POST /api/Library/scan?libraryId=<id>`` so the issue shows up in Kavita,
   and in its OPDS feed, right away instead of at the next scheduled scan. The
   scan needs a Kavita *admin* user's API key. If the scan fails, the delivery
   counts as failed and is retried. Re-uploading the same file name is
   idempotent.

Readers on the iPad then pull the paper over Kavita's OPDS feed. That is the
"delivered via OPDS" path the design calls for.

**Pruning** (``per_destination_retention_days``): only in ``library_path``
mode. It removes files in the series folder whose names match this system's
pattern (``local-bugle-YYYY-MM-DD-*.pdf|epub``) and whose date falls before the
cutoff, then triggers a scan. It never touches any other file
(SRS-BU-UBR-02). In ``upload_url`` mode the remote listing is unknown, so pruning
is skipped and the skip is logged.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import httpx

from local_bugle.export.base import (
    ExportDestination,
    ExportError,
    copy_into,
    is_within,
    paper_files,
)
from local_bugle.export.http import HttpClientMixin, raise_for_status
from local_bugle.models import DeliveryResult, DestinationType, Paper, ensure_utc

__all__ = [
    "AUTH_PATH",
    "DEFAULT_SERIES_FOLDER",
    "PAPER_FILE_PATTERN",
    "PLUGIN_NAME",
    "SCAN_PATH",
    "KavitaExport",
]

log = logging.getLogger(__name__)

AUTH_PATH = "/api/Plugin/authenticate"
SCAN_PATH = "/api/Library/scan"
PLUGIN_NAME = "LocalBugle"
DEFAULT_SERIES_FOLDER = "The Local Bugle"
#: Files this system produced (see PaperAssembler's naming scheme).
PAPER_FILE_PATTERN = re.compile(r"^local-bugle-(\d{4})-(\d{2})-(\d{2})-[A-Za-z0-9_-]+\.(pdf|epub)$")


class KavitaExport(HttpClientMixin, ExportDestination):
    """Upload into a Kavita library (folder or HTTP endpoint), then trigger a scan."""

    destination_type: ClassVar[DestinationType] = DestinationType.KAVITA
    supports_pruning: ClassVar[bool] = True

    def __init__(
        self,
        destination_id: str,
        *,
        base_url: str,
        api_key: str,
        library_id: int,
        library_path: str | Path | None = None,
        upload_url: str | None = None,
        upload_token: str | None = None,
        upload_method: str = "put",
        series_folder: str = DEFAULT_SERIES_FOLDER,
        formats: list[str] | tuple[str, ...] = ("pdf",),
        scan: bool = True,
        retention_days: int | None = None,
        timeout_seconds: float = 30.0,
        verify_tls: bool = True,
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(destination_id, retention_days)
        self._init_http(timeout_seconds, verify_tls, client)
        if (library_path is None) == (upload_url is None):
            raise ValueError("configure exactly one of library_path or upload_url")
        if not base_url:
            raise ValueError("base_url is required")
        if not api_key:
            raise ValueError("api_key is required")
        if upload_method.lower() not in ("put", "post"):
            raise ValueError("upload_method must be 'put' or 'post'")
        if not series_folder or Path(series_folder).name != series_folder:
            raise ValueError("series_folder must be a single folder name")
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.library_id = int(library_id)
        self.library_path = Path(library_path) if library_path is not None else None
        self.upload_url = upload_url.rstrip("/") if upload_url else None
        self._upload_token = upload_token
        self.upload_method = upload_method.lower()
        self.series_folder = series_folder
        self.formats = tuple(formats) or ("pdf",)
        self.scan = scan

    # -- delivery -----------------------------------------------------------------

    @property
    def series_dir(self) -> Path | None:
        return self.library_path / self.series_folder if self.library_path else None

    def deliver(self, paper: Paper) -> DeliveryResult:
        files = paper_files(paper, self.formats)
        with self._http() as client:
            if self.series_dir is not None:
                if not self.library_path or not self.library_path.is_dir():
                    raise ExportError(f"Kavita library folder not found: {self.library_path}")
                for f in files:
                    copy_into(f, self.series_dir)
                where = f"library folder {self.series_dir}"
            else:
                for f in files:
                    self._upload_http(client, f)
                where = "upload endpoint"
            if self.scan:
                self.trigger_scan(client)
        names = ", ".join(f.name for f in files)
        return self.ok(f"uploaded {names} to {where}" + (" and scanned" if self.scan else ""))

    def _upload_http(self, client: httpx.Client, path: Path) -> None:
        assert self.upload_url is not None
        headers = {}
        if self._upload_token:
            headers["Authorization"] = f"Bearer {self._upload_token}"
        mime = "application/pdf" if path.suffix == ".pdf" else "application/epub+zip"
        try:
            if self.upload_method == "put":
                response = client.put(
                    f"{self.upload_url}/{path.name}",
                    content=path.read_bytes(),
                    headers={**headers, "Content-Type": mime},
                )
            else:
                with path.open("rb") as fh:
                    response = client.post(
                        self.upload_url,
                        files={"file": (path.name, fh, mime)},
                        data={"folder": self.series_folder},
                        headers=headers,
                    )
        except httpx.HTTPError as exc:
            raise ExportError(f"Kavita upload failed: {type(exc).__name__}: {exc}") from exc
        raise_for_status(response, "Kavita upload")

    def authenticate(self, client: httpx.Client) -> str:
        """Exchange the API key for a JWT (``POST /api/Plugin/authenticate``)."""
        try:
            response = client.post(
                f"{self.base_url}{AUTH_PATH}",
                params={"apiKey": self._api_key, "pluginName": PLUGIN_NAME},
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise ExportError(f"Kavita authentication failed: {type(exc).__name__}") from exc
        raise_for_status(response, "Kavita authentication")
        try:
            data: Any = response.json()
        except ValueError as exc:
            raise ExportError("Kavita authentication returned invalid JSON") from exc
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            raise ExportError("Kavita authentication returned no token")
        return token

    def trigger_scan(self, client: httpx.Client) -> None:
        """``POST /api/Library/scan?libraryId=<id>`` so new or removed issues show up."""
        token = self.authenticate(client)
        try:
            response = client.post(
                f"{self.base_url}{SCAN_PATH}",
                params={"libraryId": self.library_id, "force": "false"},
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.HTTPError as exc:
            raise ExportError(f"Kavita library scan failed: {type(exc).__name__}") from exc
        raise_for_status(response, "Kavita library scan")

    # -- pruning ------------------------------------------------------------------

    def prune(self, older_than: datetime) -> int:
        series_dir = self.series_dir
        if series_dir is None:
            log.info(
                "Kavita destination %s uses upload_url; pruning is not supported, skipped",
                self.destination_id,
            )
            return 0
        if not series_dir.is_dir():
            return 0
        cutoff = ensure_utc(older_than)
        removed = 0
        for entry in sorted(series_dir.iterdir()):
            issued = _issue_date(entry.name)
            if issued is None or entry.is_symlink() or not entry.is_file():
                continue
            if not is_within(entry, series_dir):
                continue
            if issued < cutoff:
                entry.unlink()
                removed += 1
                log.info("Kavita destination %s pruned %s", self.destination_id, entry.name)
        if removed and self.scan:
            with self._http() as client:
                self.trigger_scan(client)
        return removed


def _issue_date(filename: str) -> datetime | None:
    match = PAPER_FILE_PATTERN.match(filename)
    if not match:
        return None
    year, month, day = (int(g) for g in match.groups()[:3])
    try:
        # Treat an issue as dated at the end of its day, so it is pruned only
        # once the whole day lies before the cutoff.
        return datetime(year, month, day, 23, 59, 59, tzinfo=UTC)
    except ValueError:
        return None
