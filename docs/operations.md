# Running The Local Bugle: daemon, scheduling and configuration API

This document covers the orchestration layer. That is `local_bugle.daemon`,
`local_bugle.pipeline`, `local_bugle.scheduling` and `local_bugle.api`, plus the
container packaging. Section references point to `docs/local-bugle-design.tex`.

## Quick start (Docker)

```sh
cp .env.example .env              # fill in ANTHROPIC_API_KEY and whatever else you use
docker compose --profile searxng up -d   # daemon + self-hosted SearXNG
# or: docker compose up -d        # daemon only (set LOCAL_BUGLE_SEARCH__PROVIDER=brave)
open http://localhost:8420/docs   # OpenAPI UI = the configuration interface
```

The image is `python:3.12-slim` and runs as the non-root user `bugle` (uid 10001).
All state lives on the `/data` volume: `local_bugle.db` (SQLite), `papers/`,
`archive/` and `logs/`. The API listens on port 8420. The compose file publishes
it on `127.0.0.1` only. Change that to `8420:8420` to reach it from your LAN.
The API has no authentication (single user, local network, design constraint 1),
so do not expose it to the internet.

`deploy/searxng/settings.yml` turns on SearXNG's JSON output, which
`SearxngProvider` needs.

## Quick start (bare metal)

```sh
python3 -m venv .venv && .venv/bin/pip install -e .
ANTHROPIC_API_KEY=... .venv/bin/local-bugle --data-dir ./data [--config bugle.toml] [--env-file .env]
.venv/bin/local-bugle --check-config     # print the merged configuration and exit
```

Using a Claude subscription instead of an API key? Install Claude Code, then run
`claude login` (or set `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`). Start
the daemon with `LOCAL_BUGLE_LLM__BACKEND=claude_code`. That only applies on first start;
after that, change it with `PUT /settings`. See
[configuration](configuration.md#using-a-claude-subscription-claude-code).

The daemon runs in the foreground until SIGINT or SIGTERM. It then stops
gracefully: the scheduler stops firing, and a run that is in progress may finish
or hit its timeout.

## Claude Code (subscription) backend

By default the image does not include the Claude Code CLI, which needs Node.js. Build it
in when you want `llm.backend = "claude_code"`:

```sh
docker compose build --build-arg INSTALL_CLAUDE_CODE=true   # native CLI build, ~400 MB extra
# optionally pin a version: --build-arg CLAUDE_CODE_VERSION=2.1.332
```

You can also uncomment the `args:` block in `docker-compose.yml`. Then authenticate it
in one of two ways:

- **Token (recommended):** run `claude setup-token` on any machine where you are logged
  in, put the token in `.env` as `CLAUDE_CODE_OAUTH_TOKEN=...`, and set
  `LOCAL_BUGLE_LLM__BACKEND=claude_code`. On a data directory that already exists, set
  the backend with `PUT /settings` instead (see configuration.md). Env vars only seed
  the settings on first start.
- After you change `.env`, recreate the container (`docker-compose up -d`). With the
  legacy `docker-compose` 1.29 on newer Docker engines, recreating fails with
  `KeyError: 'ContainerConfig'`. Run `docker-compose down` first.
- **Interactive login:** run `docker compose exec -it local-bugle claude login`. The
  `bugle` user's home is `/data`, so the credentials are kept on the volume in
  `/data/.claude`. Treat that directory as a secret.

If the CLI is missing, the run fails with `configuration error: ... Claude Code CLI
'claude' not found on PATH`. An expired or invalid token shows up in the log as an LLM
backend error, for example `401 Invalid bearer token`.

## Configuration model

| Kind | Where it comes from | Editable via API |
|------|---------------------|------------------|
| Deployment: `data_dir`, `output_dir`, `db_path`, `env_file`, `api`, `logging` | config file, `LOCAL_BUGLE_*` env vars, CLI (`--data-dir`) | no (read-only, `PUT` returns 400) |
| User settings: interval, timeout, retention, archive folder, budget, LLM, search, relevance, composition, ntfy | config file on **first start**, then the DB `settings` row | yes, `PUT /settings` |
| Interest sources, export destinations | DB rows | yes, CRUD endpoints |
| Secrets | environment variables or `--env-file` only (NFR-04) | never (only the `*_env` *names*) |

The precedence for bootstrap values is CLI, then environment, then config file,
then defaults. Once the DB holds a `settings` row, that row is authoritative for
user settings. This makes the API the single configuration surface (Sec. 4.1.1).
After `POST /erase` the row is gone, and the file/env values apply again.

Settings are read again at the start of every run (NFR Configurability). The
scheduler reads the interval again each time it wakes, at least once a minute, and
immediately after `PUT /settings`. A changed interval or `schedule_start` therefore
applies to the current wait.

## Run lifecycle (State pattern, Fig. run-state)

`scheduling.run.ManagedRun` drives a `models.GenerationRun` through the explicit
state objects `IdleState`, `PollingState`, ... `SucceededState` and `FailedState`:

```
Idle → Polling → Discovering → Scoring → Composing → Assembling → Exporting → Archiving → Succeeded
  └──────────────── abort(reason) from any non-terminal state ────────────────→ Failed
```

Any other transition raises `IllegalTransitionError`. The run row is saved with
`StateStore.save_run_state` after **every** transition. The trigger type is
`scheduled`, or `manual` for `POST /runs`.

## Pipeline (Template Method)

`GenerationPipeline.execute` runs the same steps for each stage:

1. check the cancel token,
2. `advance`, which persists the new state,
3. publish `StageAdvanced`,
4. run the stage hook and persist its output.

| Stage | Work |
|-------|------|
| poll | `InterestStore.poll_all()` then `expire_stale()`. Publishes `InterestsDropped` for expired interests. Failed sources become notes. |
| discover | `ArticleDiscoverer.discover(interest)` for each interest (the token is checked in the loop), then `save_articles` |
| score | `RelevanceEngine.score_all` for each interest. A failure for one interest excludes only that interest's articles. Then `save_articles` again. |
| compose | `ChapterComposer.compose` for each included article (the token is checked in the loop), then `save_chapters` |
| assemble | `PaperAssembler.assemble`, then `save_paper` |
| export | `ExportManager.deliver_all`. Retry back-off sleeps on the cancel token. |
| archive | `PaperRetentionManager.archive_expired`, then `PerDestinationRetentionManager.prune_all` |

### Outcomes

| Situation | Result |
|-----------|--------|
| Everything works (Scenario 1) | `SUCCEEDED`, `RunSucceeded(paper)` |
| Some destinations exhausted (Scenario 2) | `SUCCEEDED`, `RunSucceeded(partial_failures=[ids])` |
| **All** destinations exhausted | `FAILED / all_destinations_exhausted`, `RunFailed`. Nothing is archived. |
| Budget ceiling hit (Scenario 3) | Remaining articles are marked `skipped`. The run continues with a shorter paper and `SUCCEEDED`. |
| Timeout (Scenario 4) | `FAILED / timeout`, `RunFailed`. Nothing is exported or archived. The next fire starts a fresh run. |
| **Zero chapters** | **Choice:** a short "No stories" issue is still assembled and delivered, the run is `SUCCEEDED`, and a `StageNote` says why it is empty. A tighter budget or a quiet day should shorten the paper, not break the run (Sec. 9, resolved decisions). |
| Component cannot be built (e.g. LLM key missing) | `FAILED / error`, with `RunFailed(message="configuration error: ...")` |
| Unexpected exception in a stage | `FAILED / error` |
| Daemon crashed mid-run | The next start marks the run `FAILED / crash_recovery`, logs `RunRecovered` and publishes `RunFailed` (NFR Reliability) |

Non-fatal problems are published as `StageNote` events. Examples are an interest
source that failed or is misconfigured, articles that could not be composed, and
archive or prune failures. The Logger writes them to the rotated log, and
notifications ignore them.

## Timeouts and cancellation (Scenario 4)

`RunTimeoutMonitor` runs in its own thread for each run and polls
`GenerationScheduler.check_timeout(run)`. When the timeout is exceeded it does the
following:

1. It cancels the run's `CancelToken`. This calls `ArticleDiscoverer.cancel()`,
   wakes any export back-off sleep, and makes the pipeline's next checkpoint raise.
   Checkpoints are between stages and inside the per-interest and per-article
   loops.
2. It waits `timeout_grace_seconds` (5 s) for the pipeline to abort on its own.
3. If the pipeline is still blocked, for example in a network call that cannot be
   interrupted, the monitor fails the run itself, so the user is notified on time.
   `abort_if_active` makes sure exactly one `RunFailed` is published.

Python threads cannot be killed, so a stage stuck in a blocking call keeps holding
the single-run lock until that call returns. The next scheduled fire is skipped
(`RunSkipped`) rather than running two pipelines at once.

## Single-run guarantee

`on_schedule_fire()` and `POST /runs` share one non-blocking lock. A fire that
arrives while a run is in progress is skipped and logged. `POST /runs` returns
`409`. `POST /erase` takes the same lock, so erasure never races a run.

## REST API

| Method & path | Purpose |
|---------------|---------|
| `GET /health`, `GET /status` | liveness; current run, next fire time, last outcome |
| `GET /settings`, `PUT /settings` | read; partial deep-merge update (422 on invalid input; submitted values are never echoed) |
| `GET/POST /interest-sources`, `GET/PUT/DELETE /interest-sources/{id}` | sources (`plex`, `kavita`, `rss`, `file`); inline secrets are rejected |
| `GET/POST /export-destinations`, `GET/PUT/DELETE /export-destinations/{id}` | destinations (`kavita`, `calibre`, `email`) |
| `GET /interests?source_id=&include_expired=` | the current interest list |
| `GET /runs?limit=`, `GET /runs/{id}` | run history (with article, chapter and paper counts) |
| `POST /runs` | manual run (202, or 409 if one is in progress) |
| `GET /logs?limit=` | tail of the rotated log file ("Review System Logs") |
| `GET /papers`, `GET /papers/latest?format=pdf\|epub`, `GET /papers/{id}?format=` | download papers. Archived papers return 410. Only files inside `output_dir` are served. |
| `POST /erase` `{"confirm": "ERASE ALL MY DATA"}` | Scenario 5. Any other body returns 400. |

To get a link in success notifications, set `ntfy.paper_base_url` to
`http://<host>:8420/papers`. The NotificationService appends `/<paper_id>`.

## Known limitations / open items

* The rotated log files may contain interest values, and `POST /erase` does not
  delete them (see the privacy notes in `local_bugle.privacy`).
* The API has no authentication. Keep it on localhost or the LAN.
* A run stuck in a blocking call that cannot be interrupted is reported as failed
  on time, but it keeps the run lock until the call returns (see above).
