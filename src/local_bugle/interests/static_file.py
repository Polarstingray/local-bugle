"""Static text-file interest source (Req. 8.4).

Reads a plain, user-maintained topic list from the configured path only: one
topic per line, blank lines and lines starting with ``#`` ignored. The file is
re-read on every ``fetch()``, so edits take effect at the next poll (live reload
without a file watcher).
"""

from __future__ import annotations

import os
from pathlib import Path

from local_bugle.interests.base import InterestSource, InterestSourceError
from local_bugle.models import Interest, SourceType, utcnow

__all__ = ["StaticFileSource", "parse_topics"]


def parse_topics(text: str) -> list[str]:
    """Topics from file text: stripped lines, skipping blanks and ``#`` comments."""
    topics: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        topics.append(line)
    return topics


class StaticFileSource(InterestSource):
    """One topic per line from a user-maintained text file, re-read on every poll."""

    source_type = SourceType.FILE

    def __init__(
        self,
        source_id: str,
        *,
        path: str | os.PathLike[str],
        retention_days: int = 30,
        encoding: str = "utf-8",
    ) -> None:
        super().__init__(source_id, retention_days)
        if not str(path):
            raise ValueError("static file source needs a path")
        self.path = Path(path).expanduser()
        self.encoding = encoding

    def fetch(self) -> list[Interest]:
        now = utcnow()
        try:
            text = self.path.read_text(encoding=self.encoding, errors="replace")
        except OSError as exc:
            raise InterestSourceError(
                f"cannot read topic file {self.path}: {exc.strerror or type(exc).__name__}"
            ) from exc
        return self._make_interests(parse_topics(text.lstrip("﻿")), now)
