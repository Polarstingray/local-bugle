"""The Logger observer: one plain-text line per operational event (NFR-03).

Line format (single line, space separated)::

    <ISO-8601 UTC timestamp> run=<run id or -> event=<EventType> <detail>

e.g. ``2026-11-28T06:00:00.000000+00:00 run=ab12 event=RunFailed reason=timeout``.

The file is rotated on a time schedule by :class:`TimedRotatingFileHandler`
(default: at UTC midnight, keeping 14 old files).
"""

from __future__ import annotations

import logging
import os
import threading
from collections import deque
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from local_bugle.models import Event, ensure_utc, utcnow

LOG_FILENAME = "local-bugle.log"


def format_line(timestamp: datetime, run_id: str | None, event_type: str, detail: str = "") -> str:
    """Build one log line; newlines in ``detail`` are flattened to keep it one line."""
    ts = ensure_utc(timestamp).isoformat(timespec="microseconds")
    line = f"{ts} run={run_id or '-'} event={event_type}"
    detail = " ".join(detail.split())
    return f"{line} {detail}" if detail else line


class Logger:
    """EventBus observer writing events to a periodically rotated log file."""

    def __init__(
        self,
        log_dir: str | os.PathLike[str],
        *,
        filename: str = LOG_FILENAME,
        when: str = "midnight",
        backup_count: int = 14,
    ) -> None:
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.log_dir / filename
        self._handler = TimedRotatingFileHandler(
            self.path, when=when, backupCount=backup_count, encoding="utf-8", utc=True
        )
        self._handler.setFormatter(logging.Formatter("%(message)s"))
        # A private, non-propagating logger so lines never leak into the root logger.
        self._logger = logging.getLogger(f"local_bugle.eventlog.{id(self)}")
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False
        self._logger.handlers = [self._handler]
        self._lock = threading.Lock()

    def on_event(self, event: Event) -> None:
        self._write(format_line(event.occurred_at, event.run_id, event.event_type, event.detail()))

    def log(self, event_type: str, detail: str = "", run_id: str | None = None) -> None:
        """Write an operational line not tied to a published Event (e.g. erasure)."""
        self._write(format_line(utcnow(), run_id, event_type, detail))

    def tail(self, limit: int = 200) -> list[str]:
        """Last ``limit`` lines of the current log file (for "Review System Logs")."""
        with self._lock:
            self._handler.flush()
            if not self.path.exists():
                return []
            with self.path.open(encoding="utf-8") as fh:
                return [line.rstrip("\n") for line in deque(fh, maxlen=limit)]

    def close(self) -> None:
        with self._lock:
            self._handler.close()
            self._logger.handlers = []

    def _write(self, line: str) -> None:
        with self._lock:
            self._logger.info(line)
            self._handler.flush()
