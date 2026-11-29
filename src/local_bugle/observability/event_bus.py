"""EventBus (Observer pattern).

The pipeline publishes :class:`~local_bugle.models.Event` objects; observers
(Logger, NotificationService) subscribe. Delivery is synchronous, in
subscription order, and defensive: an observer that raises is logged via the
standard :mod:`logging` module and never affects the publisher or the other
observers.
"""

from __future__ import annotations

import logging
import threading
from typing import Protocol, runtime_checkable

from local_bugle.models import Event

_log = logging.getLogger(__name__)


@runtime_checkable
class Observer(Protocol):
    """Anything with an ``on_event(event)`` method can subscribe."""

    def on_event(self, event: Event) -> None: ...


class EventBus:
    """Synchronous, defensive publish/subscribe hub for pipeline events."""

    def __init__(self) -> None:
        self._subscribers: list[Observer] = []
        self._lock = threading.Lock()

    def subscribe(self, observer: Observer) -> None:
        """Register ``observer``; subscribing the same object twice is a no-op."""
        if not callable(getattr(observer, "on_event", None)):
            raise TypeError("observer must define on_event(event)")
        with self._lock:
            if not any(o is observer for o in self._subscribers):
                self._subscribers.append(observer)

    def unsubscribe(self, observer: Observer) -> None:
        with self._lock:
            self._subscribers = [o for o in self._subscribers if o is not observer]

    @property
    def subscribers(self) -> tuple[Observer, ...]:
        with self._lock:
            return tuple(self._subscribers)

    def publish(self, event: Event) -> None:
        """Deliver ``event`` to every subscriber; never raises on subscriber failure."""
        for observer in self.subscribers:
            try:
                observer.on_event(event)
            except Exception:
                _log.exception("event subscriber %r failed handling %s", observer, event.event_type)
