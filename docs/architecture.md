# Architecture

This document maps the design in [`local-bugle-design.tex`](local-bugle-design.tex) onto
the code in `src/local_bugle/`. It also records where the implementation makes a decision
the design left open, or differs from the design.

## Subsystem map

The Local Bugle is a layered daemon built around a pipeline. `PaperGeneratorDaemon` is
the facade. Scheduling starts runs. `GenerationPipeline` walks the stages in a fixed
order. Observability only subscribes to events on the `EventBus` and never drives the
pipeline.

```
                         PaperGeneratorDaemon (daemon.py)  ── REST API (api/app.py)
                                   │
        GenerationScheduler + RunTimeoutMonitor (scheduling/)
                                   │ on_schedule_fire()
                         GenerationPipeline (pipeline.py)
 poll ─► discover ─► score ─► compose ─► assemble ─► export ─► archive
  │         │          │         │           │          │          │
interests/ discovery/ discovery/ composition/ assembly/ export/  retention/
                 \_____ AIBudgetTracker + LLMBackend _____/
                                   │ events
                 EventBus ─► Logger, NotificationService (observability/, notifications/)
        StateStore (persistence/) · DataErasureService (privacy/)
```

| Subsystem | Package |
|-----------|---------|
| Daemon facade, CLI | `daemon.py`, `__main__.py` |
| Scheduling | `scheduling/` (`scheduler.py`, `run.py`), `pipeline.py` |
| Interest Management | `interests/` |
| Discovery & Relevance | `discovery/` |
| Composition | `composition/` |
| Assembly | `assembly/` |
| Export & Delivery | `export/` |
| Retention & Archival | `retention/` |
| Persistence | `persistence/` |
| Privacy | `privacy/` |
| Observability | `observability/`, `notifications/` |
| Configuration interface | `api/`, `config.py` |
| Shared data types and events | `models.py` |

## Design class → module

All paths are relative to `src/local_bugle/`.

| Design class | Implementation |
|--------------|----------------|
| `PaperGeneratorDaemon` | `daemon.py` → `PaperGeneratorDaemon` (`build_daemon()` wires it; `DefaultComponentFactory` builds each run's strategies) |
| `GenerationScheduler` | `scheduling/scheduler.py` → `GenerationScheduler` |
| `RunTimeoutMonitor` | `scheduling/scheduler.py` → `RunTimeoutMonitor` (cancels through `CancelToken`) |
| `GenerationRun` | `models.py` → `GenerationRun` (the persisted record); `scheduling/run.py` → `ManagedRun` with the `RunState` subclasses `IdleState` … `FailedState` (State pattern) |
| `GenerationPipeline` (Template Method) | `pipeline.py` → `GenerationPipeline`, `PipelineComponents`, `RunOutcome` |
| `InterestStore` | `interests/store.py` → `InterestStore` |
| `InterestSource` | `interests/base.py` → `InterestSource` (plus `HttpInterestSource`) |
| `PlexSource` | `interests/plex.py` |
| `KavitaSource` | `interests/kavita.py` |
| `RssSource` | `interests/rss.py` |
| `StaticFileSource` | `interests/static_file.py` |
| (source factory) | `interests/factory.py` → `build_source`, `validate_source_config` |
| `ArticleDiscoverer` | `discovery/discoverer.py` → `ArticleDiscoverer` |
| `SearchProvider` | `discovery/search.py` → `SearchProvider` |
| `SearxngProvider` | `discovery/search.py` |
| `BraveSearchProvider` | `discovery/search.py` |
| `RelevanceEngine` | `discovery/relevance.py` → `RelevanceEngine` (with `Embedder` / `HashingEmbedder`) |
| `AIBudgetTracker` | `discovery/budget.py` → `AIBudgetTracker`, `BudgetExhausted` |
| `LLMBackend` | `discovery/llm.py` → `LLMBackend`, `build_llm_backend` |
| `ClaudeBackend` | `discovery/llm.py` |
| `ClaudeCodeBackend` (Claude subscription via the Claude Code CLI) | `discovery/llm.py` |
| `OpenAICompatibleBackend` | `discovery/llm.py` |
| `ChapterComposer` | `composition/composer.py` → `ChapterComposer` |
| `CompositionPolicy` | `config.py` → `CompositionPolicy` (the `composition` settings section), re-exported with its helper functions from `composition/policy.py` |
| `PaperAssembler` | `assembly/assembler.py` → `PaperAssembler` |
| `LayoutProfile` | `assembly/layout.py` → `LayoutProfile`, `IPAD_PORTRAIT` (default), `PHONE_PORTRAIT` |
| `ExportManager` | `export/manager.py` → `ExportManager`, `DeliveryReport` |
| `ExportDestination` | `export/base.py` → `ExportDestination` |
| `KavitaExport` | `export/kavita.py` |
| `CalibreExport` | `export/calibre.py` |
| `EmailExport` | `export/email.py` |
| (destination factory) | `export/factory.py` → `build_destination`, `validate_destination_config` |
| `PaperRetentionManager` | `retention/paper_retention.py` |
| `PerDestinationRetentionManager` | `retention/destination_retention.py` |
| `StateStore` | `persistence/state_store.py` → `StateStore` |
| `DataErasureService` | `privacy/erasure.py` → `DataErasureService`, `ErasureReport` |
| `EventBus` | `observability/event_bus.py` → `EventBus`, `Observer` |
| `Logger` | `observability/logger.py` → `Logger` |
| `NotificationService` | `notifications/service.py` → `NotificationService`, `build_notification_service` |
| `NotificationBackend` | `notifications/base.py` |
| `NtfyBackend` | `notifications/ntfy.py` |
| `Interest`, `Article`, `Chapter`, `Paper`, `DeliveryResult`, `LLMResponse`, `RunNotice`, events | `models.py` |

## Pipeline

`PaperGeneratorDaemon.on_schedule_fire()` (or `POST /runs`) takes the single-run lock.
It reads the current settings, creates a `ManagedRun`, builds a fresh
`PipelineComponents` from settings and database rows, and calls
`GenerationPipeline.execute()` while a `RunTimeoutMonitor` watches the run. For each stage
the pipeline checks the cancel token, advances the run (which persists the new state),
publishes `StageAdvanced`, runs the stage and persists its output.

| Stage | Work |
|-------|------|
| poll | `InterestStore.poll_all()` then `expire_stale()`; publishes `InterestsDropped`. A failing source does not stop the others. |
| discover | `ArticleDiscoverer.discover(interest)` for each active interest |
| score | `RelevanceEngine`: a semantic pass over every candidate, then an LLM judgment on the top `llm_top_k` per interest; at most `max_articles_per_interest` are included |
| compose | `ChapterComposer` for each included article: an AI summary plus a verbatim excerpt chosen by the policy |
| assemble | `PaperAssembler` writes the PDF and EPUB into `output_dir` |
| export | `ExportManager.deliver_all()`: up to 3 attempts per destination with exponential back-off (5 s, then 10 s) |
| archive | `PaperRetentionManager.archive_expired()`, then `PerDestinationRetentionManager.prune_all()` |

Every LLM call goes through `AIBudgetTracker.check_ceiling()` first, and every call's
cost is appended to `cost_ledger`. LLM prompts are built only from interest text and
article title, snippet or body (SRS-BU-UBR-03).

## Run-state lifecycle

```
Idle → Polling → Discovering → Scoring → Composing → Assembling → Exporting → Archiving → Succeeded
  └──────────────── abort(reason) from any non-terminal state ────────────────→ Failed
```

Any other transition raises `IllegalTransitionError`. The row in `generation_runs` is
saved after every transition. `AbortReason` values: `timeout`, `all_destinations_exhausted`,
`crash_recovery`, `error` and `budget`. The pipeline never uses `budget`, because a
budget ceiling does not fail a run (see below).

| Situation | Result |
|-----------|--------|
| Everything works (Scenario 1) | `succeeded`, `RunSucceeded` |
| Some destinations exhausted (Scenario 2) | `succeeded`, `RunSucceeded(partial_failures=[...])` |
| Every destination exhausted | `failed / all_destinations_exhausted`. Nothing is archived. |
| Budget ceiling (Scenario 3) | The remaining articles are `skipped` and the run continues. `succeeded` |
| Timeout (Scenario 4) | `failed / timeout`. No export and no archival. The next fire starts a fresh run. |
| Components cannot be built (for example, a missing LLM key) | `failed / error` with a "configuration error" message |
| Daemon died mid-run | Marked `failed / crash_recovery` on the next start (NFR Reliability) |

Timeout handling: the monitor cancels the run's `CancelToken`. The pipeline checks the
token between stages, inside the per-interest and per-article loops, and during export
back-off. If the pipeline has not aborted within 5 s (`timeout_grace_seconds`), the
monitor fails the run itself so that the notification goes out on time. See
[operations.md](operations.md) for the details.

## Design patterns

| Pattern | Where |
|---------|-------|
| Facade | `PaperGeneratorDaemon` |
| Strategy | `InterestSource`, `SearchProvider`, `LLMBackend`, `ExportDestination`, `Embedder`. Concrete classes are chosen by configuration in the factory functions. |
| Adapter | Each concrete search provider, export destination and `NtfyBackend` wraps one external API |
| Template Method | `GenerationPipeline.execute()` with overridable `_poll` … `_archive` hooks |
| State | `scheduling/run.py`: one `RunState` subclass per `RunStatus`, each listing its allowed next states |
| Observer | `EventBus` with the `Logger` and `NotificationService` subscribers. Subscriber errors are caught and logged. |

## Implementation decisions and deviations

- **Kavita export mechanism.** Kavita has no API or OPDS endpoint for pushing a book.
  `KavitaExport` therefore copies the PDF (by default) into a library folder that Kavita
  can see (`library_path`), or uploads it to an HTTP endpoint (`upload_url`, using PUT or
  multipart POST). It then authenticates with the Kavita API key and calls
  `POST /api/Library/scan`. Readers get the paper through Kavita's OPDS feed. Pruning
  works only in `library_path` mode, and only on files named `local-bugle-YYYY-MM-DD-*`.
- **Calibre export mechanism.** `CalibreExport` logs in to Calibre-Web and uses its
  `POST /upload` form, which needs uploads enabled and a user with upload permission.
  COPS is read-only, so it is not supported as a destination. Pruning finds old issues
  through the OPDS search feed and deletes them with `POST /delete/<id>`.
- **Local embedder.** The semantic pass uses `HashingEmbedder`, a hashed bag-of-words
  vector with unigrams and bigrams, sublinear TF and optional IDF, compared by cosine
  similarity. It needs no model download and no GPU (NFR-02). A real embedding model can
  be added by implementing `Embedder`.
- **Zero chapters.** If no chapters are composed, the run still assembles and delivers a
  short "No stories" issue and **succeeds**. A `StageNote` in the log explains why. The
  reasoning is that a tight budget or a quiet day should shorten the paper, not break the
  run.
- **Budget ceiling during scoring.** Once a ceiling is reached, the run makes no more LLM
  calls. Composition also needs the LLM, so a ceiling hit during scoring leaves no
  chapters, and the result is the "No stories" issue. The design says both that
  "already-scored articles proceed normally" and that there are "no further LLM calls
  this run". The code follows the second statement. The state diagram's "budget ceiling
  hit → Failed" edge is not implemented, because the design's text and the resolved
  decisions say a budget ceiling never fails a run.
- **Both budget ceilings.** `per_run_usd` and `per_period_usd` (a rolling window of
  `period_days`) are independent and optional. Once either one is hit, the tracker
  latches for the rest of the run.
- **Manual runs.** `POST /runs` starts a run with `trigger_type = manual`. A single
  non-blocking lock ensures only one run executes at a time. A scheduled fire that
  arrives during a run is skipped and logged as `RunSkipped`.
- **Settings ownership.** Deployment fields come only from the file, the environment or
  the CLI. User settings are seeded into the database on first start, and after that the
  database row wins and is edited through `PUT /settings`. Settings are read again at the
  start of every run.
- **Archival.** Expired papers are written into one verified `tar.gz` batch archive per
  pass, together with a `manifest.json`. Their database paths are rewritten to
  `<archive>#<member>`, and the originals are removed only after that. Serving an
  archived paper through the API returns 410.
- **Erasure.** `POST /erase` requires an exact confirmation phrase. It deletes every row
  in one transaction and empties `output_dir` and `archive_dir`. The directories, the
  database file and the rotated log files are kept, and the logs can contain interest
  values. Erasure is refused while a run is in progress.
- **Email destinations** cannot have `per_destination_retention_days`. The API rejects it
  with 422, because a sent email cannot be recalled.
- **reportlab isolation.** `assembly/assembler.py` stops reportlab from reading and
  running `~/.reportlab_mods` and `~/.reportlab_settings`, so no unconfigured host file
  is read (SRS-BU-UBR-01).
- **No authentication on the API.** v1 is single-user. The API binds to `127.0.0.1` by
  default, and the compose file publishes it on localhost only.
