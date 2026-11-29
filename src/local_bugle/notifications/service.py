"""NotificationService: EventBus observer that tells the user how a run ended (Req. §3.7).

It reacts to two events:

* ``RunSucceeded``: a "new edition" notice that links to the paper. The link is
  ``event.paper_link`` if set, otherwise ``{paper_base_url}/{paper_id}``. Any
  partially failed destinations are listed in the message.
* ``RunFailed``: a high-priority failure notice with the abort reason, such as
  all destinations exhausted or a timeout.

The service **never raises**. A backend failure is caught and logged through
Python logging and, if one is attached, the observability ``Logger``. The
``Logger`` is also a separate ``EventBus`` subscriber, so the log-file record of
the run's own event is never lost when ntfy is down (design §6 Usability).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from local_bugle.models import AbortReason, Event, RunFailed, RunNotice, RunSucceeded
from local_bugle.notifications.base import NotificationBackend

if TYPE_CHECKING:
    from local_bugle.config import Settings
    from local_bugle.observability.logger import Logger

__all__ = ["NotificationService", "build_notification_service"]

log = logging.getLogger(__name__)

_REASON_TEXT = {
    AbortReason.TIMEOUT: "the generation timeout was reached",
    AbortReason.BUDGET: "the AI budget ceiling was reached",
    AbortReason.ALL_DESTINATIONS_EXHAUSTED: "every export destination failed after 3 attempts",
    AbortReason.CRASH_RECOVERY: "the daemon stopped mid-run (recovered at startup)",
    AbortReason.ERROR: "an unexpected error occurred",
}


class NotificationService:
    """Observer: turns run outcomes into :class:`RunNotice` objects for one backend."""

    def __init__(
        self,
        backend: NotificationBackend,
        *,
        paper_base_url: str | None = None,
        logger: Logger | None = None,
    ) -> None:
        self.backend = backend
        self.paper_base_url = paper_base_url.rstrip("/") if paper_base_url else None
        self.logger = logger

    # -- Observer -----------------------------------------------------------------

    def on_event(self, event: Event) -> None:
        try:
            notice = self.notice_for(event)
        except Exception:  # pragma: no cover - defensive
            log.exception("could not build a notification for %s", type(event).__name__)
            return
        if notice is not None:
            self.notify(notice)

    def notice_for(self, event: Event) -> RunNotice | None:
        if isinstance(event, RunSucceeded):
            link = event.paper_link
            if link is None and event.paper is not None and self.paper_base_url:
                link = f"{self.paper_base_url}/{event.paper.paper_id}"
            message = "A new edition of The Local Bugle is ready."
            if event.partial_failures:
                message += " Delivery failed for: " + ", ".join(event.partial_failures) + "."
            return RunNotice(
                title="The Local Bugle: new edition",
                message=message,
                success=True,
                run_id=event.run_id,
                link=link,
                tags=["newspaper"] + (["warning"] if event.partial_failures else []),
            )
        if isinstance(event, RunFailed):
            reason = _REASON_TEXT.get(event.reason, event.reason.value)
            message = f"Paper generation failed: {reason}."
            if event.message:
                message += f" {event.message}"
            return RunNotice(
                title="The Local Bugle: generation failed",
                message=message,
                success=False,
                run_id=event.run_id,
                tags=["warning", event.reason.value],
            )
        return None

    # -- direct API (design: NotificationService.notify(notice)) ------------------

    def notify(self, notice: RunNotice) -> bool:
        """Send ``notice``; returns False (never raises) if delivery failed."""
        try:
            self.backend.send(notice)
            return True
        except Exception as exc:
            log.warning("notification delivery failed: %s: %s", type(exc).__name__, exc)
            if self.logger is not None:
                try:
                    self.logger.log(
                        "NotificationFailed",
                        f"title={notice.title!r} error={type(exc).__name__}: {exc}",
                        run_id=notice.run_id,
                    )
                except Exception:  # pragma: no cover - defensive
                    log.exception("could not log notification failure")
            return False


def build_notification_service(
    settings: Settings, *, logger: Logger | None = None, client=None
) -> NotificationService | None:
    """Create the ntfy-backed service from ``settings.ntfy``, or ``None`` if disabled."""
    from local_bugle.notifications.ntfy import NtfyBackend

    cfg = settings.ntfy
    if not cfg.enabled or not cfg.topic:
        return None
    token = settings.resolve_secret(cfg.token_env) if cfg.token_env else None
    backend = NtfyBackend(cfg.server_url, cfg.topic, token=token, client=client)
    return NotificationService(backend, paper_base_url=cfg.paper_base_url, logger=logger)
