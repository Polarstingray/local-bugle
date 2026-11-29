"""GenerationScheduler, RunTimeoutMonitor and the cooperative CancelToken.

Scheduling is internal to the daemon (Req. §1, there is no external cron).

* :class:`GenerationScheduler` is a background thread with a stop ``Event``.
  It fires ``start_run()``, which calls the daemon's ``on_schedule_fire``,
  every ``interval``. The interval is read again from settings every time the
  thread wakes up, so an interval changed through the API applies to the
  current wait without a restart. ``wake()`` makes it re-read the interval
  immediately. With an alignment (``settings.schedule_start`` + ``timezone``)
  runs land on the wall-clock grid ``start + n * interval`` instead of floating
  from the previous run; see :func:`aligned_next_fire`.
* :class:`RunTimeoutMonitor` polls :meth:`GenerationScheduler.check_timeout`
  alongside the running pipeline (Scenario 4). Once the timeout is exceeded it
  cancels the run's :class:`CancelToken`. The pipeline checks the token between
  stages and inside its per-interest and per-article loops. Cancelling also
  fires the registered hooks, e.g. ``ArticleDiscoverer.cancel()``. If the
  pipeline has not ended the run within ``grace_seconds``, for example because
  it is blocked in a network call that cannot be interrupted, the monitor calls
  ``on_timeout`` so the daemon can fail the run itself. That way the user is
  told about the timeout on time.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime, time, timedelta, tzinfo
from typing import Any, Protocol

from local_bugle.models import AbortReason, ensure_utc, utcnow
from local_bugle.scheduling.run import RunCancelled

__all__ = ["CancelToken", "GenerationScheduler", "RunTimeoutMonitor", "aligned_next_fire"]

log = logging.getLogger(__name__)

#: Upper bound on one scheduler sleep, so a changed interval is noticed promptly.
MAX_SLEEP_SECONDS = 60.0


class _RunLike(Protocol):
    @property
    def started_at(self) -> datetime: ...

    @property
    def is_finished(self) -> bool: ...


# ---------------------------------------------------------------------------
# CancelToken
# ---------------------------------------------------------------------------


class CancelToken:
    """Thread-safe, one-shot cancellation flag with hooks."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._reason: AbortReason | None = None
        self._hooks: list[Callable[[], Any]] = []

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> AbortReason | None:
        return self._reason

    def cancel(self, reason: AbortReason = AbortReason.TIMEOUT) -> bool:
        """Cancel (first call wins). Runs the hooks; returns False if already cancelled."""
        with self._lock:
            if self._event.is_set():
                return False
            self._reason = AbortReason(reason)
            self._event.set()
            hooks = list(self._hooks)
        for hook in hooks:
            self._run_hook(hook)
        return True

    def on_cancel(self, hook: Callable[[], Any]) -> None:
        """Register ``hook``; it runs immediately if the token is already cancelled."""
        with self._lock:
            if not self._event.is_set():
                self._hooks.append(hook)
                return
        self._run_hook(hook)

    def check(self) -> AbortReason | None:
        """The abort reason if cancelled, else None (``ManagedRun.cancel_check``)."""
        return self._reason if self._event.is_set() else None

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise RunCancelled(self._reason or AbortReason.TIMEOUT)

    def sleep(self, seconds: float) -> None:
        """Sleep that wakes up and raises :class:`RunCancelled` on cancellation.

        Passed to ``ExportManager(sleep=...)`` so retry back-off stops at once.
        """
        if self._event.wait(max(0.0, seconds)):
            raise RunCancelled(self._reason or AbortReason.TIMEOUT)

    def wait(self, timeout: float | None = None) -> bool:
        return self._event.wait(timeout)

    @staticmethod
    def _run_hook(hook: Callable[[], Any]) -> None:
        try:
            hook()
        except Exception:  # pragma: no cover - defensive
            log.exception("cancel hook failed")


# ---------------------------------------------------------------------------
# GenerationScheduler
# ---------------------------------------------------------------------------


def _as_timedelta(value: timedelta | float) -> timedelta:
    return value if isinstance(value, timedelta) else timedelta(seconds=float(value))


#: A due slot this far in the past, while the daemon was already running, was
#: not missed by downtime (e.g. the schedule was just edited) and is skipped.
ALIGNED_SKIP_GRACE = timedelta(minutes=5)

Alignment = tuple[time, tzinfo]


def aligned_next_fire(
    *,
    interval: timedelta,
    start: time,
    tz: tzinfo,
    last_fire: datetime | None,
    started_at: datetime,
    now: datetime,
) -> datetime:
    """Next run on the wall-clock grid ``start + n * interval`` in ``tz`` (UTC result).

    Grid points are computed in local wall-clock time, so a daily 06:30 run stays
    at 06:30 across DST changes. ``interval`` must divide a day or be a whole
    number of days (validated in :class:`~local_bugle.config.Settings`).

    * No previous scheduled run: the first grid point at or after ``started_at``.
    * Otherwise: one interval after the grid point the previous run belonged to,
      so a run that started late (catch-up after downtime) does not shift the
      grid.
    * A slot that came due while the daemon was down (before ``started_at``) is
      returned as-is, so it fires immediately (catch-up). A slot that passed
      while the daemon was running (the schedule was just changed) is skipped.
    """
    day = timedelta(days=1)
    step = interval if interval < day else day

    def local(t: datetime) -> datetime:
        return ensure_utc(t).astimezone(tz).replace(tzinfo=None)

    def to_utc(naive: datetime) -> datetime:
        return ensure_utc(naive.replace(tzinfo=tz))

    def floor(t: datetime) -> datetime:
        """Latest grid point <= ``t``, as naive local time."""
        lt = local(t)
        base = datetime.combine(lt.date(), start)
        if base > lt:
            base -= day
        return base + step * ((lt - base) // step)

    def ceil(t: datetime) -> datetime:
        lt = local(t)
        f = floor(t)
        return to_utc(f if f == lt else f + step)

    nxt = ceil(started_at) if last_fire is None else to_utc(floor(last_fire) + interval)
    if nxt >= ensure_utc(started_at) and nxt < ensure_utc(now) - ALIGNED_SKIP_GRACE:
        nxt = ceil(now)
    return nxt


class GenerationScheduler:
    """Fires ``on_fire`` on a configurable interval from a background thread.

    ``interval_provider`` / ``timeout_provider`` return the current interval and
    run timeout (``timedelta`` or seconds). They are called each time a value is
    needed, which is how configuration edits take effect. ``last_fire_provider``
    (optional) returns when the previous run started, so a restart keeps the
    cadence. An overdue run fires as soon as the scheduler starts.
    ``alignment_provider`` (optional) returns ``(local start time, tz)`` or
    ``None``; when set, runs are aligned to that clock time (see
    :func:`aligned_next_fire`).
    """

    def __init__(
        self,
        on_fire: Callable[[], Any],
        interval_provider: Callable[[], timedelta | float],
        timeout_provider: Callable[[], timedelta | float] | None = None,
        *,
        last_fire_provider: Callable[[], datetime | None] | None = None,
        alignment_provider: Callable[[], Alignment | None] | None = None,
        clock: Callable[[], datetime] = utcnow,
        max_sleep_seconds: float = MAX_SLEEP_SECONDS,
        name: str = "local-bugle-scheduler",
    ) -> None:
        self._on_fire = on_fire
        self._interval_provider = interval_provider
        self._timeout_provider = timeout_provider
        self._last_fire_provider = last_fire_provider
        self._alignment_provider = alignment_provider
        self._clock = clock
        self._max_sleep = max_sleep_seconds
        self._name = name
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_fire: datetime | None = None
        self._started_at = clock()
        self.fire_count = 0

    # -- configuration ------------------------------------------------------

    @property
    def interval(self) -> timedelta:
        value = _as_timedelta(self._interval_provider())
        if value <= timedelta(0):
            raise ValueError("generation interval must be positive")
        return value

    @property
    def timeout(self) -> timedelta | None:
        if self._timeout_provider is None:
            return None
        return _as_timedelta(self._timeout_provider())

    @property
    def last_fire(self) -> datetime | None:
        return self._last_fire

    def next_fire_at(self) -> datetime:
        anchor = self._last_fire
        if anchor is None and self._last_fire_provider is not None:
            previous = self._last_fire_provider()
            anchor = ensure_utc(previous) if previous is not None else None
        alignment = self._alignment_provider() if self._alignment_provider else None
        if alignment is not None:
            start, tz = alignment
            return aligned_next_fire(
                interval=self.interval,
                start=start,
                tz=tz,
                last_fire=anchor,
                started_at=self._started_at,
                now=self._clock(),
            )
        if anchor is None:
            anchor = self._started_at
        return anchor + self.interval

    # -- lifecycle ------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._started_at = self._clock()
        self._thread = threading.Thread(target=self._loop, name=self._name, daemon=True)
        self._thread.start()

    def stop(self, timeout: float | None = None) -> None:
        """Stop firing. A run already in progress in the scheduler thread is not killed."""
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def wake(self) -> None:
        """Re-read the interval now (e.g. after a settings change)."""
        self._wake.set()

    # -- firing -------------------------------------------------------------------

    def start_run(self) -> None:
        """Fire one run now (calls ``on_fire``), recording the fire time."""
        self._last_fire = self._clock()
        self.fire_count += 1
        try:
            self._on_fire()
        except Exception:
            log.exception("scheduled run raised")

    def check_timeout(self, run: _RunLike, now: datetime | None = None) -> bool:
        """True once ``run`` has been going longer than the configured timeout."""
        timeout = self.timeout
        if timeout is None or run.is_finished:
            return False
        now = ensure_utc(now) if now is not None else self._clock()
        return now - ensure_utc(run.started_at) > timeout

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                remaining = (self.next_fire_at() - self._clock()).total_seconds()
            except Exception:
                log.exception("cannot compute next fire time; retrying")
                remaining = self._max_sleep
            if remaining <= 0:
                self.start_run()
                continue
            self._wake.wait(min(remaining, self._max_sleep))
            self._wake.clear()


# ---------------------------------------------------------------------------
# RunTimeoutMonitor
# ---------------------------------------------------------------------------


class RunTimeoutMonitor:
    """Watches one run concurrently and cancels it once it exceeds the timeout."""

    def __init__(
        self,
        scheduler: GenerationScheduler,
        run: _RunLike,
        token: CancelToken,
        *,
        on_timeout: Callable[[], Any] | None = None,
        poll_seconds: float = 1.0,
        grace_seconds: float = 5.0,
    ) -> None:
        self.scheduler = scheduler
        self.run = run
        self.token = token
        self.on_timeout = on_timeout
        self.poll_seconds = poll_seconds
        self.grace_seconds = grace_seconds
        self.timed_out = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> RunTimeoutMonitor:
        self._thread = threading.Thread(
            target=self._loop, name="local-bugle-timeout-monitor", daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(self.grace_seconds + self.poll_seconds + 1.0)

    def __enter__(self) -> RunTimeoutMonitor:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_seconds):
            if self.run.is_finished:
                return
            try:
                exceeded = self.scheduler.check_timeout(self.run)
            except Exception:  # pragma: no cover - defensive
                log.exception("timeout check failed")
                continue
            if exceeded:
                self._fire()
                return

    def _fire(self) -> None:
        self.timed_out = True
        log.warning("generation timeout exceeded; cancelling run")
        self.token.cancel(AbortReason.TIMEOUT)
        # Give the pipeline a chance to abort cooperatively, then force it.
        deadline = self.grace_seconds
        step = min(0.05, self.poll_seconds)
        waited = 0.0
        while waited < deadline and not self.run.is_finished and not self._stop.is_set():
            self._stop.wait(step)
            waited += step
        if not self.run.is_finished and self.on_timeout is not None:
            try:
                self.on_timeout()
            except Exception:  # pragma: no cover - defensive
                log.exception("on_timeout handler failed")
