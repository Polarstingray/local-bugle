"""GenerationScheduler and RunTimeoutMonitor in isolation."""

from __future__ import annotations

import threading
import time
from datetime import timedelta

from local_bugle.models import AbortReason, GenerationRun, RunStatus, utcnow
from local_bugle.scheduling import CancelToken, GenerationScheduler, RunTimeoutMonitor


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    return predicate()


def test_fires_repeatedly_on_tiny_interval():
    fired = []
    sched = GenerationScheduler(
        lambda: fired.append(time.monotonic()), lambda: 0.05, max_sleep_seconds=0.05
    )
    sched.start()
    try:
        assert _wait_for(lambda: len(fired) >= 3)
    finally:
        sched.stop(timeout=2)
    assert not sched.running
    count = len(fired)
    time.sleep(0.15)
    assert len(fired) == count  # stopped means stopped
    assert sched.fire_count == count


def test_interval_is_reread_on_each_wake():
    interval = {"value": timedelta(hours=1)}
    fired = threading.Event()
    sched = GenerationScheduler(fired.set, lambda: interval["value"], max_sleep_seconds=10)
    sched.start()
    try:
        assert not fired.wait(0.2)
        interval["value"] = timedelta(milliseconds=10)  # config change via the API
        sched.wake()
        assert fired.wait(2)
    finally:
        sched.stop(timeout=2)


def test_overdue_previous_run_fires_immediately_and_cadence_is_kept():
    fired = threading.Event()
    last = utcnow() - timedelta(hours=30)
    sched = GenerationScheduler(
        fired.set, lambda: timedelta(hours=24), last_fire_provider=lambda: last
    )
    assert sched.next_fire_at() == last + timedelta(hours=24)
    sched.start()
    try:
        assert fired.wait(2)
    finally:
        sched.stop(timeout=2)
    assert sched.last_fire is not None


def test_on_fire_exception_does_not_kill_scheduler():
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("bad run")

    sched = GenerationScheduler(boom, lambda: 0.02, max_sleep_seconds=0.02)
    sched.start()
    try:
        assert _wait_for(lambda: len(calls) >= 2)
    finally:
        sched.stop(timeout=2)


def test_check_timeout():
    sched = GenerationScheduler(lambda: None, lambda: 3600, lambda: timedelta(minutes=10))
    run = GenerationRun(started_at=utcnow() - timedelta(minutes=11), status=RunStatus.SCORING)
    assert sched.check_timeout(run)
    assert not sched.check_timeout(run, now=run.started_at + timedelta(minutes=5))
    run.status = RunStatus.FAILED
    assert not sched.check_timeout(run)  # finished runs never time out
    assert not GenerationScheduler(lambda: None, lambda: 1).check_timeout(
        GenerationRun(started_at=utcnow() - timedelta(days=9))
    )


def test_monitor_cancels_token_then_forces_abort():
    sched = GenerationScheduler(lambda: None, lambda: 3600, lambda: 0.05)
    run = GenerationRun(status=RunStatus.DISCOVERING)
    token = CancelToken()
    hook = threading.Event()
    token.on_cancel(hook.set)
    forced = threading.Event()

    def force():
        run.abort(AbortReason.TIMEOUT)
        forced.set()

    monitor = RunTimeoutMonitor(
        sched, run, token, on_timeout=force, poll_seconds=0.01, grace_seconds=0.05
    )
    with monitor:
        assert forced.wait(2)
    assert hook.is_set()
    assert token.reason is AbortReason.TIMEOUT
    assert monitor.timed_out
    assert run.status is RunStatus.FAILED


def test_monitor_stays_quiet_for_fast_runs():
    sched = GenerationScheduler(lambda: None, lambda: 3600, lambda: 60)
    run = GenerationRun(status=RunStatus.POLLING)
    token = CancelToken()
    with RunTimeoutMonitor(sched, run, token, poll_seconds=0.01) as monitor:
        time.sleep(0.05)
    assert not token.cancelled and not monitor.timed_out
