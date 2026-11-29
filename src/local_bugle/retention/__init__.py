"""Retention & Archival: PaperRetentionManager and PerDestinationRetentionManager."""

from local_bugle.retention.destination_retention import PerDestinationRetentionManager
from local_bugle.retention.paper_retention import (
    ArchiveError,
    ArchiveResult,
    PaperRetentionManager,
)

__all__ = [
    "ArchiveError",
    "ArchiveResult",
    "PaperRetentionManager",
    "PerDestinationRetentionManager",
]
