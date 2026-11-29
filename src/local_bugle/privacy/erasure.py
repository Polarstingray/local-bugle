"""DataErasureService: the single "erase all my data" action (Req. §3.3, Scenario 5).

``erase_all()`` performs these steps, in this order:

1. ``StateStore.wipe_all()`` deletes every row of every table in **one**
   transaction.
2. It deletes everything *inside* the generated-papers directory
   (``output_dir``).
3. It deletes everything *inside* the archive directory (``archive_dir``).

This is the only class allowed to do an unbounded delete (design §5). Its file
deletion is still fenced in:

* It only empties the two configured directories, never their parents or
  anything they point at. Symlinks are unlinked, never followed, and every
  entry is checked to lie lexically inside its root.
* It refuses to purge an obviously dangerous root: the filesystem root, the
  user's home directory, or a directory that contains the current working
  directory.
* Paths passed as ``protected`` are kept, along with any directory that
  contains one. The SQLite database file and its ``-wal``/``-shm`` side files
  are protected automatically when ``db_path`` is given, so a data directory
  shared with the database survives.

The directories themselves stay, empty, so the next run can write again.
"""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from local_bugle.observability.logger import Logger
    from local_bugle.persistence.state_store import StateStore

__all__ = ["DataErasureService", "ErasureError", "ErasureReport"]

log = logging.getLogger(__name__)


class ErasureError(RuntimeError):
    """Erasure refused (unsafe directory) or failed part-way."""


@dataclass(slots=True)
class ErasureReport:
    """What ``erase_all`` did: rows deleted per table, paths removed, and any errors."""

    rows_deleted: dict[str, int] = field(default_factory=dict)
    removed_paths: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


class DataErasureService:
    """The one code path allowed to wipe every table, paper file and archive."""

    def __init__(
        self,
        state_store: StateStore,
        output_dir: str | os.PathLike[str],
        archive_dir: str | os.PathLike[str],
        *,
        db_path: str | os.PathLike[str] | None = None,
        protected: Iterable[str | os.PathLike[str]] = (),
        logger: Logger | None = None,
    ) -> None:
        self.state_store = state_store
        self.output_dir = Path(output_dir)
        self.archive_dir = Path(archive_dir)
        prot = [Path(p) for p in protected]
        if db_path is not None and str(db_path) != ":memory:":
            db = Path(db_path)
            prot += [db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")]
        self._protected = [_absolute(p) for p in prot]
        self.logger = logger
        for root in (self.output_dir, self.archive_dir):
            self._check_root(root)

    # -- public -------------------------------------------------------------------

    def erase_all(self) -> ErasureReport:
        """Erase every database row, generated paper and archive. Returns a report.

        Raises :class:`ErasureError` if any part failed (the report is attached
        as ``exc.report``). Steps that succeeded are not rolled back.
        """
        report = ErasureReport()
        tables = self.state_store.table_names()
        counts = {t: self.state_store.count_rows(t) for t in tables}
        self.state_store.wipe_all()  # one transaction (StateStore._transaction)
        report.rows_deleted = counts
        for root in (self.output_dir, self.archive_dir):
            self._purge(root, report)
        total = sum(counts.values())
        log.warning(
            "data erasure: %d rows deleted, %d paths removed, %d errors",
            total,
            len(report.removed_paths),
            len(report.errors),
        )
        if self.logger is not None:
            try:
                self.logger.log(
                    "DataErased",
                    f"rows={total} paths={len(report.removed_paths)} errors={len(report.errors)}",
                )
            except Exception:  # pragma: no cover - logging must not mask the erasure
                log.exception("could not log data erasure")
        if report.errors:
            err = ErasureError("erasure incomplete: " + "; ".join(report.errors))
            err.report = report  # type: ignore[attr-defined]
            raise err
        return report

    # -- guards -------------------------------------------------------------------

    @staticmethod
    def _check_root(root: Path) -> None:
        resolved = _absolute(root)
        dangerous = {Path(resolved.anchor), _absolute(Path.home())}
        if resolved in dangerous:
            raise ErasureError(f"refusing to erase the contents of {resolved}")
        cwd = _absolute(Path.cwd())
        if resolved == cwd or resolved in cwd.parents:
            raise ErasureError(f"refusing to erase {resolved}: it contains the working directory")

    def _is_protected(self, path: Path) -> bool:
        return any(p == path or path in p.parents for p in self._protected)

    def _purge(self, root: Path, report: ErasureReport) -> None:
        if root.is_symlink():
            report.errors.append(f"{root} is a symlink; not following it")
            return
        if not root.exists():
            return
        if not root.is_dir():
            report.errors.append(f"{root} is not a directory")
            return
        base = _absolute(root)
        for entry in sorted(root.iterdir()):
            target = base / entry.name  # lexical: never resolve through symlinks
            if target.parent != base:
                report.errors.append(f"{entry} escapes {base}")
                continue
            if self._is_protected(target):
                if target.is_dir() and not target.is_symlink():
                    # A directory that holds a protected file: purge around it.
                    self._purge(target, report)
                continue
            try:
                if target.is_symlink() or not target.is_dir():
                    target.unlink()
                else:
                    shutil.rmtree(target)
                report.removed_paths.append(str(target))
            except OSError as exc:
                report.errors.append(f"could not remove {target}: {exc}")


def _absolute(path: Path) -> Path:
    """Absolute and normalised, but resolving symlinks only in the *parent* chain."""
    absolute = Path(os.path.abspath(path))
    try:
        return absolute.parent.resolve() / absolute.name if absolute.name else absolute.resolve()
    except OSError:  # pragma: no cover
        return absolute
