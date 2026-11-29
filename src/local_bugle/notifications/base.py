"""Abstract :class:`NotificationBackend` (Adapter pattern, design §4 Notification Interface).

v1 ships one backend (ntfy). The interface stays abstract so another channel,
such as Gotify or a generic webhook, can be added later without changing the
callers.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from local_bugle.models import RunNotice

__all__ = ["NotificationBackend", "NotificationError"]


class NotificationError(RuntimeError):
    """A notice could not be delivered by the backend."""


class NotificationBackend(ABC):
    """Abstract notification channel: ``send(notice)`` delivers one :class:`RunNotice`."""

    @abstractmethod
    def send(self, notice: RunNotice) -> None:
        """Deliver ``notice``; raise on failure (the service catches it)."""

    def close(self) -> None:  # noqa: B027 - optional hook, deliberately a no-op
        """Release resources. Safe to call twice."""
