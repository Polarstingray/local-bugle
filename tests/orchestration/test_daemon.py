"""PaperGeneratorDaemon: timeout abort (Scenario 4), recovery, run lock, settings."""

from __future__ import annotations

import threading
import time

import pytest
from orch_fakes import FakeDiscoverer, FakeFactory, RecordingObserver, register_source

from local_bugle.config import Settings
from local_bugle.daemon import DefaultComponentFactory, PaperGeneratorDaemon, merge_settings
from local_bugle.models import (
    AbortReason,
    GenerationRun,
    RunStatus,
    TriggerType,
)
from local_bugle.observability import EventBus, Logger
from local_bugle.persistence import StateStore

TIMEOUT_MINUTES = 0.004  # 0.24 s


@pytest.fixture
def make_daemon(tmp_path):
    created: list[PaperGeneratorDaemon] = []

    def _make(*, timeout_minutes=TIMEOUT_MINUTES, interval_hours=24.0, grace=0.3, **factory_opts):
        settings = Settings(
            data_dir=tmp_path / "data",
            generation_timeout_minutes=timeout_minutes,
            generation_interval=interval_hours,
        )
        store = StateStore(":memory:")
        register_source(store)
        bus = EventBus()
        recorder = RecordingObserver()
        bus.subscribe(recorder)
        logger = Logger(tmp_path / "logs")
        factory = FakeFactory(store, bus, settings.output_path, **factory_opts)
        daemon = PaperGeneratorDaemon(
            settings,
            store,
            bus,
            component_factory=factory,
            logger=logger,
            monitor_poll_seconds=0.02,
            timeout_grace_seconds=grace,
            max_sleep_seconds=0.05,
        )
        daemon.recorder = recorder
        daemon.factory = factory
        created.append(daemon)
        return daemon

    yield _make
    for d in created:
        d.close()


# -- Scenario 4 -----------------------------------------------------------------------


def test_scenario4_timeout_aborts_hanging_discovery(make_daemon):
    daemon = make_daemon(discoverer=FakeDiscoverer(hang=True))
    daemon.load_settings()
    started = time.monotonic()
    outcome = daemon.on_schedule_fire()
    elapsed = time.monotonic() - started

    assert outcome is not None and not outcome.succeeded
    assert outcome.abort_reason is AbortReason.TIMEOUT
    assert elapsed < 5
    run = daemon.store.get_run(outcome.run_id)
    assert run.status is RunStatus.FAILED and run.abort_reason is AbortReason.TIMEOUT
    # the monitor called ArticleDiscoverer.cancel()
    assert daemon.factory.discoverer.cancelled.is_set()
    # no export, no archival, no paper
    assert daemon.factory.export_calls == 0
    assert daemon.factory.retention.calls == 0
    assert daemon.store.list_papers() == []
    failed = daemon.recorder.of("RunFailed")
    assert len(failed) == 1 and failed[0].reason is AbortReason.TIMEOUT
    assert "discover" in failed[0].message
    assert not daemon.recorder.of("RunSucceeded")
    assert any("event=RunFailed reason=timeout" in line for line in daemon.logger.tail())


def test_timeout_forces_abort_when_stage_ignores_cancel(make_daemon):
    disc = FakeDiscoverer(hang=True, cooperative=False)
    daemon = make_daemon(discoverer=disc, grace=0.1)
    daemon.load_settings()
    result = {}
    worker = threading.Thread(target=lambda: result.setdefault("o", daemon.on_schedule_fire()))
    worker.start()
    deadline = time.monotonic() + 5
    while not daemon.recorder.of("RunFailed") and time.monotonic() < deadline:
        time.sleep(0.02)
    # failed on time, although the pipeline thread is still blocked
    assert worker.is_alive()
    runs = daemon.store.list_runs()
    assert runs[0].status is RunStatus.FAILED and runs[0].abort_reason is AbortReason.TIMEOUT
    # the lock is still held, so no second pipeline can start
    assert daemon.on_schedule_fire() is None
    disc.release.set()
    worker.join(5)
    assert result["o"].abort_reason is AbortReason.TIMEOUT
    assert len(daemon.recorder.of("RunFailed")) == 1  # exactly one notification
    assert daemon.factory.export_calls == 0


# -- run lock ------------------------------------------------------------------------------


def test_single_run_lock_skips_concurrent_fire(make_daemon):
    disc = FakeDiscoverer(hang=True, cooperative=False)
    daemon = make_daemon(discoverer=disc, timeout_minutes=1.0)
    daemon.load_settings()
    worker = threading.Thread(target=daemon.on_schedule_fire)
    worker.start()
    deadline = time.monotonic() + 5
    while disc.calls == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert daemon.run_in_progress
    assert daemon.current_run is not None
    assert daemon.on_schedule_fire() is None
    assert daemon.trigger_manual_run() is False
    assert any("event=RunSkipped" in line for line in daemon.logger.tail())
    disc.release.set()
    worker.join(5)
    assert not daemon.run_in_progress
    assert len(daemon.store.list_runs()) == 1
    assert daemon.store.list_runs()[0].status is RunStatus.SUCCEEDED


def test_manual_trigger_runs_in_background(make_daemon):
    daemon = make_daemon()
    daemon.load_settings()
    assert daemon.trigger_manual_run() is True
    for t in daemon._manual_threads:
        t.join(5)
    runs = daemon.store.list_runs()
    assert runs[0].trigger_type is TriggerType.MANUAL
    assert runs[0].status is RunStatus.SUCCEEDED
    assert daemon.last_outcome.succeeded


# -- recovery / lifecycle ----------------------------------------------------------------


def test_startup_recovery_marks_incomplete_runs_failed(make_daemon):
    daemon = make_daemon()
    stale = GenerationRun(status=RunStatus.COMPOSING)
    done = GenerationRun(status=RunStatus.SUCCEEDED)
    daemon.store.create_run(stale)
    daemon.store.create_run(done)
    daemon.start(serve_api=False)
    try:
        recovered = daemon.store.get_run(stale.run_id)
        assert recovered.status is RunStatus.FAILED
        assert recovered.abort_reason is AbortReason.CRASH_RECOVERY
        assert daemon.store.get_run(done.run_id).status is RunStatus.SUCCEEDED
        failed = daemon.recorder.of("RunFailed")
        assert [e.run_id for e in failed] == [stale.run_id]
        assert failed[0].reason is AbortReason.CRASH_RECOVERY
        assert any(
            "event=RunRecovered" in line and stale.run_id in line for line in daemon.logger.tail()
        )
        assert daemon.scheduler.running
    finally:
        daemon.stop()
    assert not daemon.scheduler.running
    assert any("event=DaemonStopped" in line for line in daemon.logger.tail())


def test_scheduler_drives_daemon_runs(make_daemon):
    daemon = make_daemon(interval_hours=0.1 / 3600)  # 0.1 s
    daemon.start(serve_api=False)
    try:
        deadline = time.monotonic() + 5
        while len(daemon.store.list_runs()) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        daemon.stop()
    runs = daemon.store.list_runs()
    assert len(runs) >= 2
    assert all(r.trigger_type is TriggerType.SCHEDULED for r in runs)
    assert all(r.status is RunStatus.SUCCEEDED for r in runs)


def test_component_build_error_fails_run_with_reason(make_daemon):
    daemon = make_daemon(raise_on_build=RuntimeError("no LLM key configured"))
    daemon.load_settings()
    outcome = daemon.on_schedule_fire()
    assert outcome.abort_reason is AbortReason.ERROR
    assert "no LLM key" in outcome.message
    assert daemon.recorder.of("RunFailed")[0].reason is AbortReason.ERROR
    assert daemon.store.list_runs()[0].status is RunStatus.FAILED


def test_real_factory_without_llm_key_fails_cleanly(tmp_path):
    settings = Settings(data_dir=tmp_path / "d")
    store = StateStore(":memory:")
    bus = EventBus()
    rec = RecordingObserver()
    bus.subscribe(rec)
    daemon = PaperGeneratorDaemon(
        settings,
        store,
        bus,
        component_factory=DefaultComponentFactory(store, bus, environ={}),
    )
    try:
        daemon.load_settings()
        outcome = daemon.run_once()
        assert outcome.abort_reason is AbortReason.ERROR
        assert "configuration error" in outcome.message
        assert rec.of("RunStarted") and rec.of("RunFailed")
    finally:
        daemon.close()


# -- settings ------------------------------------------------------------------------------


def test_settings_seed_then_db_wins_for_user_fields(make_daemon, tmp_path):
    daemon = make_daemon()
    assert daemon.store.load_settings() is None
    daemon.load_settings()
    assert daemon.store.load_settings() is not None

    edited = daemon.settings.model_copy(update={"generation_interval": 48.0})
    daemon.update_settings(edited)
    assert daemon.settings.generation_interval == 48.0
    assert daemon.scheduler.interval.total_seconds() == 48 * 3600
    assert any("event=SettingsUpdated" in line for line in daemon.logger.tail())


def test_merge_settings_keeps_deployment_fields(tmp_path):
    boot = Settings(data_dir=tmp_path / "boot", generation_interval=24)
    stored = Settings(data_dir=tmp_path / "elsewhere", generation_interval=12)
    merged = merge_settings(stored, boot)
    assert merged.generation_interval == 12
    assert merged.data_dir == boot.data_dir
    assert merged.database_path == boot.database_path
    assert merge_settings(None, boot) is boot


def test_notifications_wired_and_rewired(make_daemon):
    daemon = make_daemon()
    built = []

    class Svc:
        def __init__(self, s):
            self.s = s
            self.events = []

        def on_event(self, e):
            self.events.append(e)

    def factory(s):
        svc = Svc(s)
        built.append(svc)
        return svc

    daemon.notification_factory = factory
    daemon.start(serve_api=False)
    try:
        daemon.on_schedule_fire()
        assert any(e.event_type == "RunSucceeded" for e in built[0].events)
        daemon.update_settings(daemon.settings)
        assert len(built) == 2
        assert built[0] not in daemon.bus.subscribers
        assert built[1] in daemon.bus.subscribers
    finally:
        daemon.stop()


def test_daemon_serves_api_over_uvicorn(tmp_path):
    import socket

    import httpx

    from local_bugle.daemon import build_daemon

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    settings = Settings(data_dir=tmp_path / "data", api={"host": "127.0.0.1", "port": port})
    daemon = build_daemon(settings)
    daemon.start(serve_api=True, block=False)
    try:
        deadline = time.monotonic() + 10
        body = None
        while time.monotonic() < deadline:
            try:
                body = httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).json()
                break
            except httpx.HTTPError:
                time.sleep(0.05)
        assert body == {"status": "ok", "version": "0.1.0"}
    finally:
        daemon.close()
    with pytest.raises(httpx.HTTPError):
        httpx.get(f"http://127.0.0.1:{port}/health", timeout=1)
