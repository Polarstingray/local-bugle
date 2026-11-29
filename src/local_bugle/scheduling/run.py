"""GenerationRun lifecycle (State pattern, design Fig. run-state).

:class:`local_bugle.models.GenerationRun` is the persisted record: run id,
status, timestamps, trigger type and abort reason. This module adds the
behaviour around it.

* One :class:`RunState` object per :class:`~local_bugle.models.RunStatus`.
  Each state decides which transitions are legal from it, so no
  ``if status == ...`` chains are scattered through the code. The legal path is
  Idle -> Polling -> Discovering -> Scoring -> Composing -> Assembling ->
  Exporting -> Archiving -> Succeeded, one step at a time. ``abort(reason)``
  moves any non-terminal state to Failed. Anything else raises
  :class:`~local_bugle.models.IllegalTransitionError`.
* :class:`ManagedRun` wraps a ``GenerationRun`` and persists it through
  :meth:`StateStore.save_run_state` after **every** transition (NFR
  Reliability: history is never lost for a stage that completed). Transitions
  take a lock because the timeout monitor may abort a run from another thread
  while the pipeline thread is about to advance it. Once the run is cancelled
  or terminal, the pipeline's next ``advance`` raises :class:`RunCancelled`
  instead of an illegal-transition error.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime

from local_bugle.models import (
    PIPELINE_ORDER,
    AbortReason,
    GenerationRun,
    IllegalTransitionError,
    PipelineStage,
    RunStatus,
    TriggerType,
    utcnow,
)
from local_bugle.persistence import StateStore

__all__ = [
    "GenerationRun",
    "IllegalTransitionError",
    "ManagedRun",
    "RunCancelled",
    "RunState",
    "state_for",
]


class RunCancelled(Exception):
    """Raised inside the pipeline thread once a run has been cancelled (e.g. timeout)."""

    def __init__(self, reason: AbortReason = AbortReason.TIMEOUT, message: str = "") -> None:
        super().__init__(message or f"run cancelled ({reason.value})")
        self.reason = reason
        self.message = message


# ---------------------------------------------------------------------------
# States
# ---------------------------------------------------------------------------


class RunState:
    """One lifecycle state. Subclasses differ only in what they allow next."""

    status: RunStatus
    #: The only stage ``advance`` may move to from here (None = cannot advance).
    next_stage: PipelineStage | None = None
    can_succeed: bool = False

    @property
    def is_terminal(self) -> bool:
        return self.status.is_terminal

    def advance(self, run: GenerationRun, stage: PipelineStage) -> None:
        if self.next_stage is None or stage is not self.next_stage:
            expected = self.next_stage.value if self.next_stage else "nothing"
            raise IllegalTransitionError(
                f"run {run.run_id}: cannot advance from {self.status.value} to"
                f" {stage.value} (expected {expected})"
            )
        run.advance(stage)

    def succeed(self, run: GenerationRun, now: datetime) -> None:
        if not self.can_succeed:
            raise IllegalTransitionError(
                f"run {run.run_id}: cannot succeed from {self.status.value}"
            )
        run.succeed(now)

    def abort(self, run: GenerationRun, reason: AbortReason, now: datetime) -> None:
        if self.is_terminal:
            raise IllegalTransitionError(f"run {run.run_id}: already {self.status.value}")
        run.abort(reason, now)

    def __repr__(self) -> str:
        return f"<{type(self).__name__}>"


class IdleState(RunState):
    status = RunStatus.IDLE
    next_stage = PipelineStage.POLL


class PollingState(RunState):
    status = RunStatus.POLLING
    next_stage = PipelineStage.DISCOVER


class DiscoveringState(RunState):
    status = RunStatus.DISCOVERING
    next_stage = PipelineStage.SCORE


class ScoringState(RunState):
    status = RunStatus.SCORING
    next_stage = PipelineStage.COMPOSE


class ComposingState(RunState):
    status = RunStatus.COMPOSING
    next_stage = PipelineStage.ASSEMBLE


class AssemblingState(RunState):
    status = RunStatus.ASSEMBLING
    next_stage = PipelineStage.EXPORT


class ExportingState(RunState):
    status = RunStatus.EXPORTING
    next_stage = PipelineStage.ARCHIVE


class ArchivingState(RunState):
    status = RunStatus.ARCHIVING
    can_succeed = True


class SucceededState(RunState):
    status = RunStatus.SUCCEEDED


class FailedState(RunState):
    status = RunStatus.FAILED


_STATES: dict[RunStatus, RunState] = {
    cls.status: cls()
    for cls in (
        IdleState,
        PollingState,
        DiscoveringState,
        ScoringState,
        ComposingState,
        AssemblingState,
        ExportingState,
        ArchivingState,
        SucceededState,
        FailedState,
    )
}
assert len(_STATES) == len(RunStatus)
assert [_STATES[s.status].next_stage for s in PIPELINE_ORDER[:-1]] == list(PIPELINE_ORDER[1:])


def state_for(status: RunStatus) -> RunState:
    """The singleton :class:`RunState` object for ``status``."""
    return _STATES[RunStatus(status)]


# ---------------------------------------------------------------------------
# ManagedRun
# ---------------------------------------------------------------------------


class ManagedRun:
    """A ``GenerationRun`` driven through its states and persisted after each step."""

    def __init__(
        self,
        run: GenerationRun,
        store: StateStore | None = None,
        *,
        clock: Callable[[], datetime] = utcnow,
        cancel_check: Callable[[], AbortReason | None] | None = None,
    ) -> None:
        self.run = run
        self.store = store
        self.clock = clock
        #: Returns an abort reason once the run has been cancelled (set by the daemon).
        self.cancel_check = cancel_check
        self._lock = threading.RLock()

    @classmethod
    def create(
        cls,
        store: StateStore | None,
        trigger_type: TriggerType = TriggerType.SCHEDULED,
        *,
        clock: Callable[[], datetime] = utcnow,
    ) -> ManagedRun:
        """Create a new Idle run and insert its row."""
        run = GenerationRun(started_at=clock(), trigger_type=TriggerType(trigger_type))
        if store is not None:
            store.create_run(run)
        return cls(run, store, clock=clock)

    # -- views ---------------------------------------------------------------

    @property
    def run_id(self) -> str:
        return self.run.run_id

    @property
    def status(self) -> RunStatus:
        return self.run.status

    @property
    def state(self) -> RunState:
        return state_for(self.run.status)

    @property
    def is_finished(self) -> bool:
        return self.run.is_finished

    @property
    def started_at(self) -> datetime:
        return self.run.started_at

    # -- transitions -----------------------------------------------------------

    def advance(self, stage: PipelineStage) -> None:
        """Enter ``stage``. Raises RunCancelled if the run was cancelled or ended."""
        with self._lock:
            reason = self.cancel_check() if self.cancel_check is not None else None
            if reason is not None:
                raise RunCancelled(reason)
            if self.run.status is RunStatus.FAILED:
                raise RunCancelled(self.run.abort_reason or AbortReason.ERROR)
            self.state.advance(self.run, PipelineStage(stage))
            self._persist()

    def succeed(self) -> None:
        with self._lock:
            self.state.succeed(self.run, self.clock())
            self._persist()

    def abort(self, reason: AbortReason) -> None:
        """Fail the run (raises IllegalTransitionError if already terminal)."""
        with self._lock:
            self.state.abort(self.run, AbortReason(reason), self.clock())
            self._persist()

    def abort_if_active(self, reason: AbortReason) -> bool:
        """Abort unless already terminal. True if this call performed the abort.

        Used where the pipeline thread and the timeout monitor may race to fail
        the same run; exactly one of them wins and publishes ``RunFailed``.
        """
        with self._lock:
            if self.run.is_finished:
                return False
            self.abort(reason)
            return True

    def _persist(self) -> None:
        if self.store is not None:
            self.store.save_run_state(self.run)

    def __repr__(self) -> str:
        return f"ManagedRun(run_id={self.run_id!r}, status={self.status.value})"
