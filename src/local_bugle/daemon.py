"""PaperGeneratorDaemon: the Facade and process entry point.

The daemon owns the long-lived pieces: the :class:`StateStore`, the
:class:`EventBus` with its Logger and NotificationService observers, the
:class:`GenerationScheduler`, and the configuration API server. It coordinates
every subsystem, but builds the per-run strategy objects fresh for each run
from the current settings, as a :class:`PipelineComponents`. Configuration
edits therefore apply at the next run start (NFR Configurability).

Settings precedence (documented decision)
-----------------------------------------
* *Deployment* fields (``data_dir``, ``output_dir``, ``db_path``, ``env_file``,
  ``api``, ``logging``) always come from the config file, the environment and
  the CLI. The daemon needs them before it can open the database, and they
  describe the container, not the user's preferences.
* Every other field (schedule, timeout, retention, budget, LLM, search,
  relevance, composition, ntfy, archive folder) is seeded from the config file
  on first start. After that the ``settings`` row in the database is
  authoritative, and it is edited through the API, which is the single
  configuration surface. After a full erasure the row is gone and the
  file/env values apply again.

Run exclusivity
---------------
``on_schedule_fire`` and manual triggers share one non-blocking lock, so at most
one run executes at a time. A fire that finds a run in progress is skipped and
logged (``RunSkipped``). A run whose thread is stuck in a call that cannot be
interrupted is failed by the timeout monitor on schedule. The lock is released
only when that thread really returns, so two pipelines never overlap.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from local_bugle.config import Settings, load_settings
from local_bugle.models import (
    AbortReason,
    RunFailed,
    RunStarted,
    TriggerType,
    utcnow,
)
from local_bugle.observability import EventBus, Logger
from local_bugle.persistence import StateStore
from local_bugle.pipeline import GenerationPipeline, PipelineComponents, RunOutcome
from local_bugle.scheduling import (
    CancelToken,
    GenerationScheduler,
    ManagedRun,
    RunTimeoutMonitor,
)

__all__ = [
    "DEPLOYMENT_FIELDS",
    "ComponentFactory",
    "DefaultComponentFactory",
    "PaperGeneratorDaemon",
    "RunInProgressError",
    "build_daemon",
    "merge_settings",
]

log = logging.getLogger(__name__)

#: Settings fields owned by the deployment (file/env/CLI), never by the DB/API.
DEPLOYMENT_FIELDS: frozenset[str] = frozenset(
    {"data_dir", "output_dir", "db_path", "env_file", "api", "logging"}
)

#: ``(settings, run_id, token) -> PipelineComponents``
ComponentFactory = Callable[[Settings, str, CancelToken], PipelineComponents]


class RunInProgressError(RuntimeError):
    """An operation that needs the daemon idle was requested during a run."""


def merge_settings(stored: Settings | None, bootstrap: Settings) -> Settings:
    """Effective settings: user fields from ``stored``, deployment fields from ``bootstrap``."""
    if stored is None:
        return bootstrap
    data = stored.model_dump()
    boot = bootstrap.model_dump()
    for name in DEPLOYMENT_FIELDS:
        data[name] = boot[name]
    return Settings.model_validate(data)


# ---------------------------------------------------------------------------
# Default component factory (real strategies from config + DB rows)
# ---------------------------------------------------------------------------


@dataclass
class DefaultComponentFactory:
    """Builds the concrete strategies for one run from settings and DB rows."""

    store: StateStore
    bus: EventBus
    environ: Mapping[str, str] | None = None
    export_backoff_seconds: float = 5.0

    def __call__(self, settings: Settings, run_id: str, token: CancelToken) -> PipelineComponents:
        from local_bugle.assembly import PaperAssembler
        from local_bugle.composition import ChapterComposer
        from local_bugle.discovery import (
            AIBudgetTracker,
            ArticleDiscoverer,
            RelevanceEngine,
            build_llm_backend,
            build_search_provider,
        )
        from local_bugle.export import ExportManager, build_destinations
        from local_bugle.interests import InterestStore
        from local_bugle.retention import PaperRetentionManager, PerDestinationRetentionManager

        errors: dict[str, str] = {}
        source_errors: dict[str, str] = {}
        # Source/destination secrets come from the same environment as the LLM/search
        # ones (an injected ``environ`` must apply to every builder, not just some).
        resolver: Callable[[str], str | None] | None = None
        if self.environ is not None:
            environ = self.environ

            def resolver(name: str) -> str | None:
                return settings.resolve_secret(name, environ)

        interest_store = InterestStore.from_state_store(
            self.store, settings=settings, secret_resolver=resolver, errors=source_errors
        )
        errors.update({f"interest source {k}": v for k, v in source_errors.items()})

        # Missing LLM key / search key => ConfigError => the run fails with a clear reason.
        llm = build_llm_backend(settings, environ=self.environ, env_file=_env_file(settings))
        provider = build_search_provider(settings, environ=self.environ)
        budget = AIBudgetTracker.from_settings(self.store, settings, run_id=run_id)

        def _dest_error(row: Any, exc: Exception) -> None:
            errors[f"export destination {row.destination_id}"] = str(exc)

        destinations = build_destinations(
            self.store.list_export_destinations(),
            settings=settings,
            secret_resolver=resolver,
            on_error=_dest_error,
        )
        settings.output_path.mkdir(parents=True, exist_ok=True)
        settings.archive_path.mkdir(parents=True, exist_ok=True)
        closers: list[Callable[[], Any]] = [d.close for d in destinations]
        for obj in (llm, provider):
            close = getattr(obj, "close", None)
            if callable(close):
                closers.append(close)
        return PipelineComponents(
            interest_store=interest_store,
            discoverer=ArticleDiscoverer.from_settings(provider, settings),
            relevance=RelevanceEngine.from_settings(settings, llm, budget),
            composer=ChapterComposer.from_settings(settings, llm, budget),
            assembler=PaperAssembler(output_dir=settings.output_path),
            export_manager=ExportManager(
                destinations,
                self.store,
                self.bus,
                backoff_seconds=self.export_backoff_seconds,
                sleep=token.sleep,
            ),
            paper_retention=PaperRetentionManager(
                self.store,
                settings.paper_retention_days,
                settings.archive_path,
                settings.output_path,
            ),
            destination_retention=PerDestinationRetentionManager(),
            destinations=destinations,
            budget=budget,
            build_errors=errors,
            closers=closers,
        )


def _env_file(settings: Settings) -> str | None:
    return str(settings.env_file) if settings.env_file is not None else None


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------


class PaperGeneratorDaemon:
    """Facade: one instance per container, owning the process lifetime."""

    def __init__(
        self,
        bootstrap: Settings,
        store: StateStore,
        bus: EventBus,
        *,
        component_factory: ComponentFactory,
        logger: Logger | None = None,
        notification_factory: Callable[[Settings], Any | None] | None = None,
        clock: Callable[[], datetime] = utcnow,
        monitor_poll_seconds: float = 1.0,
        timeout_grace_seconds: float = 5.0,
        max_sleep_seconds: float = 60.0,
    ) -> None:
        self.bootstrap = bootstrap
        self.store = store
        self.bus = bus
        self.logger = logger
        self.component_factory = component_factory
        self.notification_factory = notification_factory
        self.clock = clock
        self.monitor_poll_seconds = monitor_poll_seconds
        self.timeout_grace_seconds = timeout_grace_seconds
        self.pipeline = GenerationPipeline(store, bus, clock=clock)
        self.current_run: ManagedRun | None = None
        self.last_outcome: RunOutcome | None = None
        self.notification_service: Any | None = None
        self._run_lock = threading.Lock()
        self._settings_lock = threading.RLock()
        self._settings = bootstrap
        self._manual_threads: list[threading.Thread] = []
        self._server: Any | None = None
        self._server_thread: threading.Thread | None = None
        self._stopped = threading.Event()
        self._started = False
        self.scheduler = GenerationScheduler(
            self.on_schedule_fire,
            self._interval,
            self._timeout,
            last_fire_provider=self._last_scheduled_start,
            alignment_provider=lambda: self.settings.schedule_alignment(),
            clock=clock,
            max_sleep_seconds=max_sleep_seconds,
        )
        if logger is not None:
            bus.subscribe(logger)

    # -- settings ------------------------------------------------------------

    @property
    def settings(self) -> Settings:
        """Current effective settings, re-read from the StateStore."""
        with self._settings_lock:
            try:
                stored = self.store.load_settings()
            except Exception:  # pragma: no cover - corrupt row: keep last good
                log.exception("cannot load settings from the database")
                return self._settings
            self._settings = merge_settings(stored, self.bootstrap)
            return self._settings

    def load_settings(self) -> Settings:
        """Load settings; seed the DB from the bootstrap config on first start."""
        with self._settings_lock:
            if self.store.load_settings() is None:
                self.store.save_settings(self.bootstrap)
            return self.settings

    def update_settings(self, new: Settings) -> Settings:
        """Persist user-editable settings (deployment fields are kept) and apply them."""
        with self._settings_lock:
            effective = merge_settings(new, self.bootstrap)
            self.store.save_settings(effective)
            self._settings = effective
        self._wire_notifications(effective)
        self.scheduler.wake()
        if self.logger is not None:
            self.logger.log("SettingsUpdated", "settings changed via configuration API")
        return effective

    def _interval(self) -> timedelta:
        return timedelta(hours=self.settings.generation_interval)

    def _timeout(self) -> timedelta:
        return timedelta(minutes=self.settings.generation_timeout_minutes)

    def _last_scheduled_start(self) -> datetime | None:
        for run in self.store.list_runs(limit=20):
            if run.trigger_type is TriggerType.SCHEDULED:
                return run.started_at
        return None

    # -- lifecycle -------------------------------------------------------------------

    def start(self, *, serve_api: bool = True, block: bool = False) -> None:
        """Load settings, recover crashed runs, wire observers, start scheduler and API.

        With ``block=True`` this serves until interrupted (SIGINT/SIGTERM) and
        then stops gracefully.
        """
        settings = self.load_settings()
        self._wire_notifications(settings)
        self.recover()
        self.scheduler.start()
        self._started = True
        log.info("Local Bugle daemon started (interval %.1fh)", settings.generation_interval)
        if self.logger is not None:
            self.logger.log(
                "DaemonStarted",
                f"interval_hours={settings.generation_interval:g}"
                f" timeout_minutes={settings.generation_timeout_minutes:g}",
            )
        if serve_api:
            self._start_server(settings, block=block)
            if block:
                self.stop()
        elif block:
            self.wait()

    def recover(self) -> list[str]:
        """Startup recovery check (NFR-05): fail runs left incomplete by a crash."""
        ids = self.store.mark_incomplete_runs_failed(self.clock())
        for run_id in ids:
            if self.logger is not None:
                self.logger.log(
                    "RunRecovered",
                    "incomplete run marked failed at startup (crash_recovery)",
                    run_id=run_id,
                )
            self.bus.publish(
                RunFailed(
                    run_id=run_id,
                    reason=AbortReason.CRASH_RECOVERY,
                    message="the daemon stopped while this run was in progress",
                )
            )
        return ids

    def wait(self, timeout: float | None = None) -> bool:
        """Block until :meth:`stop` is called (or a signal arrives)."""
        return self._stopped.wait(timeout)

    def stop(self, *, run_timeout: float | None = None) -> None:
        """Graceful stop: no new fires; an in-progress run finishes or times out."""
        if self._stopped.is_set():
            return
        self.scheduler.stop(timeout=5.0)
        if run_timeout is None:
            settings = self._settings
            run_timeout = settings.generation_timeout_minutes * 60 + self.timeout_grace_seconds
        if self._run_lock.acquire(timeout=max(0.0, run_timeout)):
            self._run_lock.release()
        else:  # pragma: no cover - only when a run thread is truly wedged
            log.warning("stopping while a run is still in progress")
        for thread in list(self._manual_threads):
            thread.join(1.0)
        self._stop_server()
        if self.logger is not None:
            self.logger.log("DaemonStopped", "graceful shutdown")
        self._stopped.set()

    def close(self) -> None:
        """Stop (if needed) and release the logger and database."""
        self.stop(run_timeout=0 if not self._started else None)
        if self.logger is not None:
            self.bus.unsubscribe(self.logger)
            self.logger.close()
        self.store.close()

    # -- runs --------------------------------------------------------------------------

    @property
    def run_in_progress(self) -> bool:
        return self._run_lock.locked()

    def on_schedule_fire(self) -> RunOutcome | None:
        """Scheduler callback: execute exactly one scheduled run (skip if busy)."""
        return self.run_once(TriggerType.SCHEDULED)

    def trigger_manual_run(self) -> bool:
        """Start a manual run in the background. False if a run is already in progress."""
        if self.run_in_progress:
            return False
        started = threading.Event()
        accepted: list[bool] = []

        def _target() -> None:
            got = self._run_lock.acquire(blocking=False)
            accepted.append(got)
            started.set()
            if got:
                try:
                    self._execute_locked(TriggerType.MANUAL)
                finally:
                    self._run_lock.release()

        thread = threading.Thread(target=_target, name="local-bugle-manual-run", daemon=True)
        self._manual_threads = [t for t in self._manual_threads if t.is_alive()] + [thread]
        thread.start()
        started.wait(5.0)
        return bool(accepted and accepted[0])

    def run_once(self, trigger: TriggerType = TriggerType.SCHEDULED) -> RunOutcome | None:
        """Execute one run synchronously; returns None if another run holds the lock."""
        if not self._run_lock.acquire(blocking=False):
            log.info("run already in progress; skipping %s fire", trigger.value)
            if self.logger is not None:
                self.logger.log("RunSkipped", f"trigger={trigger.value} reason=run_in_progress")
            return None
        try:
            return self._execute_locked(trigger)
        finally:
            self._run_lock.release()

    def _execute_locked(self, trigger: TriggerType) -> RunOutcome:
        settings = self.settings  # configuration is read at run start
        token = CancelToken()
        run = ManagedRun.create(self.store, trigger, clock=self.clock)
        run.cancel_check = token.check
        self.current_run = run
        self.bus.publish(RunStarted(run_id=run.run_id, trigger_type=trigger))
        monitor = RunTimeoutMonitor(
            self.scheduler,
            run,
            token,
            on_timeout=lambda: self.pipeline.fail(
                run,
                AbortReason.TIMEOUT,
                "generation timeout exceeded; run aborted (no export, no archival)",
            ),
            poll_seconds=self.monitor_poll_seconds,
            grace_seconds=self.timeout_grace_seconds,
        )
        try:
            try:
                components = self.component_factory(settings, run.run_id, token)
            except Exception as exc:
                log.exception("could not prepare run %s", run.run_id)
                message = f"configuration error: {exc}"[:300]
                self.pipeline.fail(run, AbortReason.ERROR, message)
                outcome = RunOutcome(
                    run.run_id, False, abort_reason=AbortReason.ERROR, message=message
                )
            else:
                with monitor:
                    outcome = self.pipeline.execute(run, components, token)
        finally:
            self.current_run = None
        self.last_outcome = outcome
        return outcome

    # -- erasure ---------------------------------------------------------------------------

    def erase_all_data(self) -> Any:
        """Scenario 5: erase every row, paper and archive via DataErasureService.

        Holds the run lock so a run cannot write while (or right after) the data
        is wiped. Raises :class:`RunInProgressError` if a run is in progress and
        ``ErasureError`` if the erasure was refused or incomplete.
        """
        from local_bugle.privacy import DataErasureService

        if not self._run_lock.acquire(blocking=False):
            raise RunInProgressError("a generation run is in progress; try again later")
        try:
            settings = self.settings
            service = DataErasureService(
                self.store,
                settings.output_path,
                settings.archive_path,
                db_path=settings.database_path,
                logger=self.logger,
            )
            report = service.erase_all()
            with self._settings_lock:
                self._settings = self.bootstrap
            self._wire_notifications(self.bootstrap)
            return report
        finally:
            self._run_lock.release()

    # -- notifications -------------------------------------------------------------------

    def _wire_notifications(self, settings: Settings) -> None:
        if self.notification_factory is None:
            return
        try:
            service = self.notification_factory(settings)
        except Exception:
            log.exception("cannot build notification service; notifications disabled")
            service = None
        if self.notification_service is not None:
            self.bus.unsubscribe(self.notification_service)
        self.notification_service = service
        if service is not None:
            self.bus.subscribe(service)

    # -- API server --------------------------------------------------------------------------

    def _start_server(self, settings: Settings, *, block: bool) -> None:
        import uvicorn

        from local_bugle.api.app import create_app

        config = uvicorn.Config(
            create_app(self),
            host=settings.api.host,
            port=settings.api.port,
            log_level="info",
            access_log=False,
        )
        self._server = uvicorn.Server(config)
        if block:
            self._server.run()  # handles SIGINT/SIGTERM in the main thread
        else:
            self._server_thread = threading.Thread(
                target=self._server.run, name="local-bugle-api", daemon=True
            )
            self._server_thread.start()

    def _stop_server(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._server_thread is not None:
            self._server_thread.join(5.0)


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------


def build_daemon(
    config: Settings | str | os.PathLike[str] | None = None,
    *,
    env_file: str | os.PathLike[str] | None = None,
    environ: Mapping[str, str] | None = None,
    component_factory: ComponentFactory | None = None,
) -> PaperGeneratorDaemon:
    """Assemble a daemon from a config (``Settings`` or a config-file path).

    Opens the SQLite StateStore, creates the rotating Logger, wires the EventBus
    and builds the real per-run strategies from config and DB rows.
    """
    from local_bugle.notifications import build_notification_service

    if isinstance(config, Settings):
        bootstrap = config
    else:
        bootstrap = load_settings(config, env_file=env_file, environ=environ)
    bootstrap.data_dir.mkdir(parents=True, exist_ok=True)
    db_path = Path(bootstrap.database_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = StateStore(db_path)
    bus = EventBus()
    logger = Logger(
        bootstrap.log_path,
        when=bootstrap.logging.when,
        backup_count=bootstrap.logging.backup_count,
    )
    factory = component_factory or DefaultComponentFactory(store, bus, environ=environ)
    return PaperGeneratorDaemon(
        bootstrap,
        store,
        bus,
        component_factory=factory,
        logger=logger,
        notification_factory=lambda s: build_notification_service(s, logger=logger),
    )
