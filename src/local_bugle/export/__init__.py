"""Export & Delivery: ExportManager and the ExportDestination adapters."""

from local_bugle.export.base import ExportDestination, ExportError
from local_bugle.export.calibre import CalibreExport
from local_bugle.export.email import EmailExport
from local_bugle.export.factory import (
    ExportDestinationConfigError,
    build_destination,
    build_destinations,
)
from local_bugle.export.kavita import KavitaExport
from local_bugle.export.manager import DeliveryReport, ExportManager

__all__ = [
    "CalibreExport",
    "DeliveryReport",
    "EmailExport",
    "ExportDestination",
    "ExportDestinationConfigError",
    "ExportError",
    "ExportManager",
    "KavitaExport",
    "build_destination",
    "build_destinations",
]
