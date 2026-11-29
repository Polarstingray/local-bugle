# Testing and CI

## Running locally

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/python -m pytest --cov=local_bugle --cov-report=term-missing
```

When you measure coverage, `[tool.coverage.report] fail_under = 85` in `pyproject.toml` fails the run
if total coverage drops below 85%. A plain `pytest` run (without `--cov`) does not check coverage.

## Test layout

| Path | What it covers |
| --- | --- |
| `tests/test_scenarios.py` | End-to-end Dynamic Model Scenarios 1-5 and the privacy NFRs, through the real wiring |
| `tests/orchestration/` | Run state machine, scheduler and timeout monitor, pipeline outcomes, daemon, API (in-process fakes) |
| `tests/<subsystem>/` | Unit tests per subsystem (interests, discovery, composition, assembly, export, retention, privacy, notifications) |
| `tests/test_*.py` | Config, models, StateStore, observability, CLI entry point |

### End-to-end scenarios (`tests/test_scenarios.py`)

The tests build a daemon with `build_daemon(settings, environ=...)`, using a real SQLite file in
`tmp_path`, the real `Logger`, `EventBus`, `NotificationService` and `DefaultComponentFactory`, and
every real strategy: the static-file interest source, SearXNG search, the relevance engine,
the composer, PDF and EPUB assembly with reportlab, Kavita (library-folder mode) and email export,
and paper retention. Only the outside world is faked:

* HTTP via `respx`: SearXNG, article pages, the Anthropic Messages API, Kavita authenticate and
  scan, and ntfy;
* SMTP via a fake `smtplib.SMTP`.

Each LLM call costs exactly $1 (1 input token at $1,000,000/Mtok), so the budget ceilings
used in Scenario 3 are deterministic.

| Test | Design scenario |
| --- | --- |
| `test_scenario1_scheduled_run_happy_path` | The real `GenerationScheduler` thread fires one run. Checks: 7 stages, PDF and EPUB, rows in all 10 tables, delivery to Kavita and email, `RunSucceeded` logged and sent to ntfy with a paper link |
| `test_scenario2_email_exhausted_kavita_succeeds` | SMTP times out 3 times and Kavita succeeds. Checks: `SUCCEEDED` with `partial_failures=["email"]`, 3 `export_attempts` rows for email, `ExportExhausted` |
| `test_scenario3_budget_hit_mid_scoring_*` | The ceiling is hit during scoring. Checks: no further LLM calls, remaining articles `SKIPPED`, a shorter ("no stories") paper that is still delivered, run `SUCCEEDED` |
| `test_scenario3_budget_hit_mid_composition_*` | The ceiling is hit during composition. Checks: 2 of 4 chapters, the rest `SKIPPED`, run `SUCCEEDED` |
| `test_scenario4_timeout_abort_*` | Search hangs past a 0.24 s timeout. Checks: `FAILED`/`timeout`, no paper, export or archival, `RunFailed` logged and sent to ntfy at high priority, and the next fire starts a fresh run |
| `test_scenario5_erase_all_via_api` | `POST /erase` with the confirmation phrase. Checks: all tables empty, output and archive emptied, the DB file, topics file and Kavita library untouched |

Privacy NFRs:

* `test_privacy_llm_prompts_contain_only_interest_and_article_content` (SRS-BU-UBR-03) checks
  every LLM request. Each request is one user message that mentions a configured interest and a
  discovered article. It must not contain the run id, hostname, user name, paths, URLs, service
  hosts, email addresses or secrets.
* `test_privacy_no_component_touches_files_outside_configured_paths` (SRS-BU-UBR-01/02)
  installs a `sys.addaudithook` "open" auditor for a full run, including archival. Every file
  opened must be inside the configured data, output, archive and log directories, the
  static-file source path, the Kavita library, or the Python runtime and library directories.
  Writes must stay inside the configured paths, and a decoy file next to the topics file must
  never be opened.
* `test_privacy_pdf_rendering_ignores_reportlab_files_in_home` is a regression test for
  reportlab, which would otherwise read and execute `~/.reportlab_mods` and
  `~/.reportlab_settings` (fixed in `assembly/assembler.py::_isolate_reportlab`).

## Continuous integration (`.github/workflows/ci.yml`)

The workflow runs on every push and pull request.

* **test**: runs on `ubuntu-latest` for Python 3.11, 3.12 and 3.13. It installs with pip
  caching (`pip install -e '.[dev]'`), then runs `ruff check .` and `ruff format --check .`,
  then `pytest --cov=local_bugle --cov-report=xml --cov-fail-under=85`. It uploads
  `coverage.xml` as the `coverage-py<version>` artifact.
* **docker**: runs `docker build .`, then starts the container and polls `GET /health`.
