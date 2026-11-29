"""ExportManager: bounded, per-destination retries (Req. §3.4, SRS-BU-EVT-05, Scenario 2).

Each destination gets up to ``max_attempts`` (default 3) calls to ``deliver``.
An attempt fails when ``deliver`` returns ``success=False`` or raises. The
manager records every attempt with ``StateStore.record_export_attempt`` and
publishes an ``ExportAttempted`` event for it. A destination whose attempts all
fail gets an ``ExportExhausted`` event and is skipped for the rest of the run.
The manager then moves on to the next destination, so one exhausted destination
never blocks the others.

Destinations run one after another (the pipeline is strictly sequential, design
§3.4). Between attempts the manager waits ``backoff_seconds * backoff_factor **
(attempt - 1)``. Tests set ``backoff_seconds=0``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, NamedTuple

from local_bugle.export.base import ExportDestination
from local_bugle.models import (
    DeliveryResult,
    ExportAttempt,
    ExportAttempted,
    ExportAttemptStatus,
    ExportExhausted,
    Paper,
    utcnow,
)

if TYPE_CHECKING:
    from local_bugle.observability.event_bus import EventBus
    from local_bugle.persistence.state_store import StateStore

__all__ = ["DEFAULT_MAX_ATTEMPTS", "DeliveryReport", "ExportManager"]

log = logging.getLogger(__name__)

DEFAULT_MAX_ATTEMPTS = 3
_MAX_DETAIL = 500


class DeliveryReport(NamedTuple):
    """What ``deliver_all`` returns. Unpacks as ``results, all_exhausted = report``."""

    results: list[DeliveryResult]
    #: True only if at least one destination was configured and *every* one was
    #: exhausted. The caller should then abort the run with
    #: ``ALL_DESTINATIONS_EXHAUSTED`` (Fig. run-state).
    all_exhausted: bool

    @property
    def failed_destinations(self) -> list[str]:
        """IDs of exhausted destinations (``RunSucceeded.partial_failures``)."""
        return [r.destination_id for r in self.results if not r.success]

    @property
    def succeeded_destinations(self) -> list[str]:
        return [r.destination_id for r in self.results if r.success]


class ExportManager:
    """Deliver one paper to every configured destination, retrying each independently."""

    def __init__(
        self,
        destinations: Iterable[ExportDestination],
        state_store: StateStore | None = None,
        event_bus: EventBus | None = None,
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        backoff_seconds: float = 5.0,
        backoff_factor: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if backoff_seconds < 0 or backoff_factor < 1:
            raise ValueError("backoff_seconds must be >= 0 and backoff_factor >= 1")
        self.destinations = list(destinations)
        self.state_store = state_store
        self.event_bus = event_bus
        self.max_attempts = max_attempts
        self.backoff_seconds = backoff_seconds
        self.backoff_factor = backoff_factor
        self._sleep = sleep

    def backoff_for(self, attempt: int) -> float:
        """Seconds to wait after failed attempt ``attempt`` (1-based)."""
        return self.backoff_seconds * self.backoff_factor ** (attempt - 1)

    def deliver_all(self, paper: Paper) -> DeliveryReport:
        results = [self._deliver_one(destination, paper) for destination in self.destinations]
        all_exhausted = bool(results) and not any(r.success for r in results)
        return DeliveryReport(results, all_exhausted)

    # -- internals ----------------------------------------------------------------

    def _deliver_one(self, destination: ExportDestination, paper: Paper) -> DeliveryResult:
        dest_id = destination.destination_id
        detail = ""
        for attempt in range(1, self.max_attempts + 1):
            try:
                result = destination.deliver(paper)
                success = bool(result.success)
                detail = result.detail or ("delivered" if success else "delivery failed")
            except Exception as exc:  # a destination failure must never escape the run
                success = False
                detail = f"{type(exc).__name__}: {exc}"
            detail = detail[:_MAX_DETAIL]
            self._record(paper, dest_id, attempt, success, detail)
            self._publish(
                ExportAttempted(
                    run_id=paper.run_id,
                    paper_id=paper.paper_id,
                    destination_id=dest_id,
                    attempt_number=attempt,
                    success=success,
                    message=detail,
                )
            )
            if success:
                return DeliveryResult(
                    destination_id=dest_id,
                    success=True,
                    attempts=attempt,
                    detail=detail,
                    destination_type=destination.destination_type,
                )
            log.warning(
                "export to %s failed (attempt %d/%d): %s",
                dest_id,
                attempt,
                self.max_attempts,
                detail,
            )
            if attempt < self.max_attempts:
                delay = self.backoff_for(attempt)
                if delay > 0:
                    self._sleep(delay)
        self._publish(
            ExportExhausted(
                run_id=paper.run_id,
                paper_id=paper.paper_id,
                destination_id=dest_id,
                attempts=self.max_attempts,
                message=detail,
            )
        )
        return DeliveryResult(
            destination_id=dest_id,
            success=False,
            attempts=self.max_attempts,
            detail=f"exhausted after {self.max_attempts} attempts: {detail}",
            destination_type=destination.destination_type,
        )

    def _record(
        self, paper: Paper, destination_id: str, attempt: int, success: bool, detail: str
    ) -> None:
        if self.state_store is None:
            return
        try:
            self.state_store.record_export_attempt(
                ExportAttempt(
                    paper_id=paper.paper_id,
                    destination_id=destination_id,
                    attempt_number=attempt,
                    status=ExportAttemptStatus.SUCCESS if success else ExportAttemptStatus.FAILURE,
                    attempted_at=utcnow(),
                    detail=detail,
                )
            )
        except Exception:
            # Bookkeeping must not block delivery (e.g. the paper or destination row is
            # missing). The event still reaches the log file through the EventBus.
            log.exception("could not record export attempt for %s", destination_id)

    def _publish(self, event: ExportAttempted | ExportExhausted) -> None:
        if self.event_bus is not None:
            self.event_bus.publish(event)
