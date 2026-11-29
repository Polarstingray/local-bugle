"""Notifications: NotificationService observer and the ntfy NotificationBackend."""

from local_bugle.notifications.base import NotificationBackend, NotificationError
from local_bugle.notifications.ntfy import NtfyBackend
from local_bugle.notifications.service import NotificationService, build_notification_service

__all__ = [
    "NotificationBackend",
    "NotificationError",
    "NotificationService",
    "NtfyBackend",
    "build_notification_service",
]
