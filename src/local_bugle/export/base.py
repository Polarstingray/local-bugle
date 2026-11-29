"""Abstract :class:`ExportDestination` (Strategy/Adapter) and shared helpers.

A destination delivers one assembled :class:`~local_bugle.models.Paper` to one
external target and reports the outcome as a
:class:`~local_bugle.models.DeliveryResult`. It may report failure either by
returning ``DeliveryResult(success=False)`` or by raising. The
:class:`~local_bugle.export.manager.ExportManager` treats both the same way and
retries.

Destinations can also implement the optional :meth:`ExportDestination.prune`
hook. :class:`~local_bugle.retention.PerDestinationRetentionManager` calls it to
remove aged-out issues from that one destination (SRS-BU-12). The default does
nothing.

Credential scoping (SRS-BU-UBR-04): each concrete destination receives the
secrets it needs as constructor arguments. :mod:`local_bugle.export.factory`
resolves them from environment variables. A destination never reads another
destination's secrets or any global credential.
"""

from __future__ import annotations

import os
import tempfile
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from local_bugle.models import DeliveryResult, DestinationType, Paper

__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "USER_AGENT",
    "ExportDestination",
    "ExportError",
    "copy_into",
    "is_within",
    "paper_files",
]

#: Generic client name; never includes user or host details (privacy constraint).
USER_AGENT = "LocalBugle/0.1 (+self-hosted)"
DEFAULT_TIMEOUT_SECONDS = 30.0


class ExportError(RuntimeError):
    """A delivery (or prune) failed: network, auth, I/O or configuration problem."""


class ExportDestination(ABC):
    """One configured delivery target (Kavita, Calibre-Web, email, ...)."""

    destination_type: ClassVar[DestinationType]
    #: True when :meth:`prune` actually removes anything.
    supports_pruning: ClassVar[bool] = False

    def __init__(self, destination_id: str, retention_days: int | None = None) -> None:
        if not destination_id:
            raise ValueError("destination_id is required")
        if retention_days is not None and retention_days < 0:
            raise ValueError("retention_days must be >= 0 or None")
        self.destination_id = destination_id
        #: ``per_destination_retention_days``; ``None`` means "never prune".
        self.retention_days = retention_days

    @abstractmethod
    def deliver(self, paper: Paper) -> DeliveryResult:
        """Deliver ``paper``. Return a result, or raise :class:`ExportError` on failure."""

    def prune(self, older_than: datetime) -> int:
        """Remove issues this system delivered before ``older_than``; return how many.

        Optional hook. The default is a no-op that returns 0, which is right for
        email: a sent message cannot be recalled.
        """
        return 0

    def close(self) -> None:  # noqa: B027 - optional hook, deliberately a no-op
        """Release any network resources (HTTP clients). Safe to call twice."""

    # -- helpers for subclasses ---------------------------------------------------

    def ok(self, detail: str = "", attempts: int = 1) -> DeliveryResult:
        return DeliveryResult(
            destination_id=self.destination_id,
            success=True,
            attempts=attempts,
            detail=detail,
            destination_type=self.destination_type,
        )

    def failed(self, detail: str, attempts: int = 1) -> DeliveryResult:
        return DeliveryResult(
            destination_id=self.destination_id,
            success=False,
            attempts=attempts,
            detail=detail,
            destination_type=self.destination_type,
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}(destination_id={self.destination_id!r})"


def paper_files(paper: Paper, formats: tuple[str, ...] | list[str]) -> list[Path]:
    """Local files of ``paper`` for the requested ``formats`` (``"pdf"`` / ``"epub"``).

    Raises :class:`ExportError` if a requested format's file is missing.
    """
    files: list[Path] = []
    for fmt in formats:
        raw = paper.pdf_path if fmt == "pdf" else paper.epub_path if fmt == "epub" else None
        if fmt not in ("pdf", "epub"):
            raise ExportError(f"unsupported format {fmt!r}")
        if not raw:
            raise ExportError(f"paper {paper.paper_id} has no {fmt} file")
        path = Path(raw)
        if not path.is_file():
            raise ExportError(f"paper file not found: {path}")
        files.append(path)
    return files


def is_within(path: Path, root: Path) -> bool:
    """True if ``path`` resolves to ``root`` or to something below it."""
    resolved, base = path.resolve(), root.resolve()
    return resolved == base or base in resolved.parents


def copy_into(source: Path, directory: Path, filename: str | None = None) -> Path:
    """Copy ``source`` into ``directory`` atomically (temp file + rename); return the target.

    Refuses names that would escape ``directory``.
    """
    name = filename or source.name
    target = directory / name
    if Path(name).name != name or not is_within(target, directory):
        raise ExportError(f"refusing to write {name!r} outside {directory}")
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".partial-", suffix=target.suffix, dir=directory)
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as src:
            while chunk := src.read(1 << 16):
                out.write(chunk)
        Path(tmp).chmod(0o644)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return target
