"""PerDestinationRetentionManager: prune old issues from one destination (SRS-BU-12).

The schedule is separate from the archival done by
:class:`~local_bugle.retention.paper_retention.PaperRetentionManager`. Each
destination's ``per_destination_retention_days`` (``ExportDestination.
retention_days``) sets its own cutoff. Destinations without one, such as email,
are left alone. The actual removal is the destination's own
:meth:`~local_bugle.export.base.ExportDestination.prune` hook, so each one only
deletes what it delivered.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime, timedelta

from local_bugle.export.base import ExportDestination
from local_bugle.models import ensure_utc, utcnow

__all__ = ["PerDestinationRetentionManager"]

log = logging.getLogger(__name__)


class PerDestinationRetentionManager:
    """Applies each destination's own retention period through its ``prune`` hook."""

    def cutoff_for(self, destination: ExportDestination, now: datetime | None = None):
        """The ``older_than`` cutoff for ``destination``, or ``None`` if it is not pruned."""
        if destination.retention_days is None:
            return None
        now = ensure_utc(now) if now is not None else utcnow()
        return now - timedelta(days=destination.retention_days)

    def prune(self, destination: ExportDestination, now: datetime | None = None) -> int:
        """Prune one destination; returns the number of issues removed.

        Destinations with no retention period are skipped (returns 0). Errors
        from the destination propagate. Use :meth:`prune_all` to isolate them.
        """
        cutoff = self.cutoff_for(destination, now)
        if cutoff is None:
            return 0
        removed = destination.prune(cutoff)
        if removed:
            log.info(
                "pruned %d issue(s) older than %s from %s",
                removed,
                cutoff.isoformat(),
                destination.destination_id,
            )
        return removed

    def prune_all(
        self, destinations: Iterable[ExportDestination], now: datetime | None = None
    ) -> dict[str, int | None]:
        """Prune every destination independently.

        Returns ``{destination_id: removed}``. The value is ``None`` when pruning
        that destination failed. The failure is logged and does not stop the
        others.
        """
        outcome: dict[str, int | None] = {}
        for destination in destinations:
            try:
                outcome[destination.destination_id] = self.prune(destination, now)
            except Exception:
                log.exception("pruning destination %s failed", destination.destination_id)
                outcome[destination.destination_id] = None
        return outcome
