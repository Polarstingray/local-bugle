"""PaperRetentionManager: archive expired papers, never delete them (Req. §3.5, SRS-BU-EVT-06).

``archive_expired(now)`` handles every *un-archived* paper generated more than
``retention_days`` ago:

1. Its PDF/EPUB files go into **one** compressed batch archive in
   ``archive_dir`` (``tar.gz`` by default, ``zip`` optional). Each file is
   stored as ``<paper_id>/<filename>``, and a ``manifest.json`` describes the
   batch.
2. The archive is written to a temporary name, re-opened, and checked to hold
   every expected member. Only then is it moved to its final name.
3. ``StateStore.mark_archived`` sets ``archived_at``. Each paper's paths are
   rewritten to ``<archive path>#<member>`` so the row still says where the
   issue lives.
4. Only after steps 1-3 succeed are the original files removed. A file is
   removed only if it lies inside ``output_dir`` and is not a symlink. Nothing
   else is deleted, and the database rows stay.

If anything fails before step 4, the originals are left alone and the next run
tries again.
"""

from __future__ import annotations

import io
import json
import logging
import os
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from local_bugle.models import Paper, ensure_utc, new_id, utcnow

if TYPE_CHECKING:
    from local_bugle.persistence.state_store import StateStore

__all__ = ["ARCHIVE_FORMATS", "ArchiveError", "ArchiveResult", "PaperRetentionManager"]

log = logging.getLogger(__name__)

ARCHIVE_FORMATS = ("tar.gz", "zip")
ARCHIVE_REF_SEPARATOR = "#"


class ArchiveError(RuntimeError):
    """The batch archive could not be written or verified (originals untouched)."""


@dataclass(slots=True)
class ArchiveResult:
    """One written batch archive and the papers and files it covered."""

    archive_path: Path
    paper_ids: list[str]
    archived_files: list[str] = field(default_factory=list)
    removed_files: list[str] = field(default_factory=list)
    missing_files: list[str] = field(default_factory=list)


class PaperRetentionManager:
    """Batch and compress papers older than ``retention_days`` into ``archive_dir``."""

    def __init__(
        self,
        state_store: StateStore,
        retention_days: int,
        archive_dir: str | os.PathLike[str],
        output_dir: str | os.PathLike[str] | None = None,
        *,
        archive_format: str = "tar.gz",
    ) -> None:
        if retention_days < 0:
            raise ValueError("retention_days must be >= 0")
        if archive_format not in ARCHIVE_FORMATS:
            raise ValueError(f"archive_format must be one of {', '.join(ARCHIVE_FORMATS)}")
        self.state_store = state_store
        self.retention_days = int(retention_days)
        self.archive_dir = Path(archive_dir)
        self.output_dir = Path(output_dir) if output_dir is not None else None
        self.archive_format = archive_format

    def find_expired(self, now: datetime | None = None) -> list[Paper]:
        now = ensure_utc(now) if now is not None else utcnow()
        cutoff = now - timedelta(days=self.retention_days)
        return self.state_store.list_papers(archived=False, generated_before=cutoff)

    def archive_expired(self, now: datetime | None = None) -> ArchiveResult | None:
        """Archive every expired paper in one batch. Returns ``None`` if none expired."""
        now = ensure_utc(now) if now is not None else utcnow()
        expired = self.find_expired(now)
        if not expired:
            return None

        members: list[tuple[Path, str]] = []  # (source file, archive member name)
        manifest: list[dict[str, object]] = []
        missing: list[str] = []
        new_paths: dict[str, dict[str, str | None]] = {}
        for paper in expired:
            entry: dict[str, object] = {
                "paper_id": paper.paper_id,
                "run_id": paper.run_id,
                "generated_at": ensure_utc(paper.generated_at).isoformat(),
                "files": [],
            }
            paths: dict[str, str | None] = {"pdf": paper.pdf_path, "epub": paper.epub_path}
            for kind in ("pdf", "epub"):
                raw = paths[kind]
                if not raw:
                    continue
                source = Path(raw)
                if not source.is_file():
                    missing.append(raw)
                    continue
                member = f"{paper.paper_id}/{source.name}"
                members.append((source, member))
                entry["files"].append(member)  # type: ignore[union-attr]
                paths[kind] = member
            manifest.append(entry)
            new_paths[paper.paper_id] = paths

        self.archive_dir.mkdir(parents=True, exist_ok=True)
        suffix = ".tar.gz" if self.archive_format == "tar.gz" else ".zip"
        archive_path = (
            self.archive_dir / f"local-bugle-archive-{now:%Y%m%dT%H%M%SZ}-{new_id()[:6]}{suffix}"
        ).resolve()
        manifest_bytes = json.dumps(
            {"archived_at": now.isoformat(), "papers": manifest}, indent=2
        ).encode()
        self._write_archive(archive_path, members, manifest_bytes)

        # Record the archival before touching any original file.
        ids = [p.paper_id for p in expired]
        self.state_store.mark_archived(ids, now)
        for paper in expired:
            paths = new_paths[paper.paper_id]
            pdf = paths["pdf"]
            epub = paths["epub"]
            self.state_store.update_paper_paths(
                paper.paper_id,
                _ref(archive_path, pdf, paper.pdf_path),
                _ref(archive_path, epub, paper.epub_path) if epub else None,
            )

        removed = [str(src) for src, _ in members if self._remove_original(src)]
        log.info(
            "archived %d expired paper(s) (%d files) into %s",
            len(ids),
            len(members),
            archive_path,
        )
        return ArchiveResult(
            archive_path=archive_path,
            paper_ids=ids,
            archived_files=[m for _, m in members],
            removed_files=removed,
            missing_files=missing,
        )

    # -- internals ----------------------------------------------------------------

    def _write_archive(
        self, archive_path: Path, members: list[tuple[Path, str]], manifest: bytes
    ) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".partial-", dir=self.archive_dir)
        os.close(fd)
        tmp_path = Path(tmp)
        expected = {m for _, m in members} | {"manifest.json"}
        try:
            if self.archive_format == "tar.gz":
                with tarfile.open(tmp_path, "w:gz") as tar:
                    info = tarfile.TarInfo("manifest.json")
                    info.size = len(manifest)
                    tar.addfile(info, io.BytesIO(manifest))
                    for source, member in members:
                        tar.add(source, arcname=member, recursive=False)
                with tarfile.open(tmp_path, "r:gz") as tar:
                    found = set(tar.getnames())
            else:
                with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr("manifest.json", manifest)
                    for source, member in members:
                        zf.write(source, arcname=member)
                with zipfile.ZipFile(tmp_path) as zf:
                    if zf.testzip() is not None:
                        raise ArchiveError("archive failed CRC verification")
                    found = set(zf.namelist())
            if not expected <= found:
                raise ArchiveError(f"archive is missing members: {sorted(expected - found)}")
            with open(tmp_path, "rb") as fh:
                os.fsync(fh.fileno())
            os.replace(tmp_path, archive_path)
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            if isinstance(exc, ArchiveError):
                raise
            raise ArchiveError(f"could not write archive {archive_path.name}: {exc}") from exc

    def _remove_original(self, source: Path) -> bool:
        if source.is_symlink():
            log.warning("not removing symlinked paper file %s", source)
            return False
        if self.output_dir is not None:
            root = self.output_dir.resolve()
            resolved = source.resolve()
            if root not in resolved.parents:
                log.warning("not removing %s: outside the output directory", source)
                return False
        try:
            source.unlink()
        except OSError as exc:
            log.warning("archived but could not remove %s: %s", source, exc)
            return False
        return True


def _ref(archive_path: Path, member: str | None, original: str | None) -> str:
    """``<archive>#<member>`` for archived files; the original path if the file was missing."""
    if member is not None and member != original:
        return f"{archive_path}{ARCHIVE_REF_SEPARATOR}{member}"
    return original or ""
