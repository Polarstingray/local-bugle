# Configuration

All settings are defined in `src/local_bugle/config.py` (`Settings`). The JSON shapes for
interest sources and export destinations are defined in `interests/factory.py` and
`export/factory.py`.

## Where settings come from

1. Built-in defaults (the tables below).
2. An optional config file: `--config FILE` or `$LOCAL_BUGLE_CONFIG`. It can be `.toml`,
   `.json`, or `.yaml`/`.yml` (YAML needs the `yaml` extra).
3. Environment variables `LOCAL_BUGLE_<FIELD>`, using `__` for nested sections, for
   example `LOCAL_BUGLE_LLM__MODEL=claude-sonnet-5-5` or
   `LOCAL_BUGLE_NTFY__ENABLED=true`. An empty value sets the field to `null`. Values from
   the env file count as environment variables, and the real process environment wins
   over them.
4. CLI: `--data-dir DIR` (same as `LOCAL_BUGLE_DATA_DIR`) and `--env-file FILE` (same as
   `LOCAL_BUGLE_ENV_FILE`).

Later items win. Unknown keys are rejected everywhere, so a typo or an inline `api_key`
is a configuration error.

**Database ownership.** On first start, every user setting (everything except the
deployment fields) is saved into the database. From then on the database row is
authoritative, and you change user settings with `PUT /settings` (see [api.md](api.md)).
Changing the file or `.env` later has no effect on user settings until `POST /erase`
removes the row. Deployment fields (`data_dir`, `output_dir`, `db_path`, `env_file`, `api`,
`logging`) always come from file, env and CLI, and the API refuses to change them.

`local-bugle --check-config` prints the merged result and exits.

Do not set `LOCAL_BUGLE_LOG_LEVEL` in the environment. It is turned into an unknown
`log_level` setting and rejected. Use `--log-level` instead.

## Top-level settings

| Key | Default | Notes |
|-----|---------|-------|
| `generation_interval` | `24` | Hours between scheduled runs. Accepts a number, `"6h"`, `"daily"` (24), `"bi-daily"`/`"bidaily"` (48) or `"weekly"` (168). |
| `schedule_start` | `null` | Optional time of day, `"HH:MM"` in 24-hour time, that scheduled runs are aligned to. See [Scheduling](#scheduling). |
| `timezone` | `"UTC"` | IANA time zone for `schedule_start`, for example `"America/Chicago"`. `/status` also reports the next run in this zone. |
| `generation_timeout_minutes` | `120` | A run that takes longer is aborted as `failed / timeout` |
| `paper_retention_days` | `30` | Papers older than this are moved into the archive at the end of a successful run. They are never deleted. |
| `data_dir` | `data` | Deployment. The Docker image sets `/data`. |
| `output_dir` | `<data_dir>/papers` | Deployment. Generated PDF and EPUB files. |
| `archive_dir` | `<data_dir>/archive` | Archive folder for expired papers. Editable through the API. |
| `db_path` | `<data_dir>/local_bugle.db` | Deployment. SQLite database. |
| `env_file` | none | Deployment. A `KEY=VALUE` secrets file (`#` comments, optional quotes and `export`). |

### Scheduling

Without `schedule_start`, the cadence floats. Each scheduled run comes
`generation_interval` after the previous *scheduled* run, or after the daemon started if
there hasn't been one yet. Manual runs don't count. That means restarting the daemon
before the first scheduled run, or a stretch of downtime, moves the schedule.

With `schedule_start`, runs land on the wall-clock grid
`schedule_start + n × generation_interval` in `timezone`, and keep the interval:

```sh
curl -X PUT localhost:8420/settings -H 'content-type: application/json' \
  -d '{"schedule_start": "06:30", "timezone": "America/Chicago", "generation_interval": "daily"}'
```

- **Daily:** every day at 06:30 local time, including across DST changes.
- **`"bi-daily"` / `"weekly"`:** every 2nd or 7th day at 06:30. The first run is the
  next 06:30 after the daemon starts, and later runs count from there.
- **Shorter intervals** line up with the start time, so `6` with `06:30` gives 00:30,
  06:30, 12:30 and 18:30.
- **Allowed intervals:** with a start time set, the interval must divide a day (1, 2, 3,
  4, 6, 8, 12 hours…) or be a whole number of days. Anything else is rejected with 422.
- **Restarts and manual runs** don't move the grid.
- **Downtime:** a run that came due while the daemon was down runs once when it starts
  again, and the next one is back on the grid. If you set or change `schedule_start` on a
  running daemon, a slot that is already past today is skipped, not run immediately.

Check the result with `GET /status`, which shows `next_fire_at` (UTC) and
`next_fire_at_local`.

## `budget`

| Key | Default | Notes |
|-----|---------|-------|
| `per_run_usd` | `null` | Ceiling on AI spend for one run. `null` means no ceiling. |
| `per_period_usd` | `null` | Ceiling over a rolling window |
| `period_days` | `30` | Length of the rolling window |

Reaching either ceiling skips the remaining articles. It never fails the run.

## `llm`

| Key | Default | Notes |
|-----|---------|-------|
| `backend` | `"claude"` | `"claude"` (Anthropic API key), `"claude_code"` (Claude subscription through the Claude Code CLI, see below) or `"openai_compatible"` |
| `model` | `"claude-sonnet-5-5"` | |
| `base_url` | `null` | Claude: optional override of the Anthropic API URL. OpenAI-compatible: **required**, the URL that `/chat/completions` is appended to. |
| `api_key_env` | `"ANTHROPIC_API_KEY"` | Name of the env var that holds the key. Required for Claude, optional for OpenAI-compatible, ignored for Claude Code. |
| `cli_path` | `"claude"` | Claude Code only: the CLI executable, as a name on `PATH` or a full path |
| `oauth_token_env` | `"CLAUDE_CODE_OAUTH_TOKEN"` | Claude Code only: name of the env var that holds a `claude setup-token` token. Optional. |
| `max_tokens` | `1024` | |
| `timeout_seconds` | `60` | |
| `input_cost_per_mtok` | `3.0` | USD per million input tokens, used for the cost ledger and budgets. Not used by Claude Code. |
| `output_cost_per_mtok` | `15.0` | USD per million output tokens. Not used by Claude Code. |

### Using a Claude subscription (Claude Code)

Claude Pro/Max subscriptions don't include API keys. With `backend = "claude_code"`,
Local Bugle runs the installed [Claude Code](https://docs.claude.com/en/docs/claude-code)
CLI headlessly (`claude -p`) instead of calling the API.

1. Install the CLI where the daemon runs. On a host that means `claude` on `PATH`. For
   Docker, see [operations](operations.md#claude-code-subscription-backend).
2. Authenticate it. Pick one:
   - **Token (recommended for servers):** run `claude setup-token` and put the result in
     `CLAUDE_CODE_OAUTH_TOKEN`, or in whatever variable `oauth_token_env` names.
   - **Login:** run `claude login` once as the user the daemon runs as. It is used
     whenever the token variable is unset.
3. Set `llm.backend = "claude_code"` (see the note below for existing installs). `model` takes a full model id or an alias such as
   `sonnet`. Raise `timeout_seconds` to at least `120`, since CLI startup adds a few
   seconds to each call.

Environment variables and the config file only **seed** the settings on the daemon's
first start. After that, the settings stored in the database win. On an existing data
directory, switch backends through the API instead:

```sh
curl -s localhost:8420/settings \
  | python3 -c 'import sys,json; s=json.load(sys.stdin); s["llm"].update(backend="claude_code", timeout_seconds=120); print(json.dumps(s))' \
  | curl -s -X PUT localhost:8420/settings -H 'content-type: application/json' --data @-
```

Each call is an isolated, single-turn session:
- no tools, MCP servers, settings files, `CLAUDE.md` or saved session
- a neutral system prompt in place of Claude Code's default, which would include
  host details
- the prompt is passed on stdin

`ANTHROPIC_API_KEY` is removed from the CLI's environment, so usage always counts
against the subscription. `max_tokens` is applied through `CLAUDE_CODE_MAX_OUTPUT_TOKENS`.

**Cost and budgets.** The cost recorded for each call is Claude Code's own
`total_cost_usd`. That is what the call would cost on the API, not an amount you're
billed. `budget.per_run_usd` / `per_period_usd` still apply to it, so they work as a
usage throttle that protects your subscription limits. If you hit a subscription usage
limit, the call fails like any other backend error, and the run continues without the
LLM where it can.

## `search`

| Key | Default | Notes |
|-----|---------|-------|
| `provider` | `"searxng"` | `"searxng"` or `"brave"` |
| `base_url` | `"http://searxng:8080"` | SearXNG instance. JSON output must be enabled; see `deploy/searxng/settings.yml`. |
| `api_key_env` | `null` | Brave only. Falls back to `BRAVE_SEARCH_API_KEY` when unset. |
| `max_results` | `10` | Results per interest |
| `timeout_seconds` | `20` | |

## `relevance`

| Key | Default | Notes |
|-----|---------|-------|
| `semantic_threshold` | `0.1` | Candidates below this semantic score are excluded |
| `llm_top_k` | `3` | Candidates per interest sent to the LLM. With `0`, the semantic score is final. |
| `include_threshold` | `0.5` | Minimum LLM score (0–1) for an article to be included |
| `max_articles_per_interest` | `2` | Maximum included articles per interest |

## `composition`

| Key | Default | Notes |
|-----|---------|-------|
| `summary_paragraphs` | `1` | |
| `summary_max_tokens` | `300` | |
| `excerpt_max_sentences` | `2` | `0` disables the excerpt |
| `excerpt_max_chars` | `400` | `0` disables the excerpt |
| `summary_ratio` | `0.75` | Share of the chapter's text budget given to the summary. The excerpt may use at most `(1 - ratio) / ratio` of the summary budget. |

## `ntfy`

| Key | Default | Notes |
|-----|---------|-------|
| `enabled` | `false` | Notifications are sent only if this is `true` **and** `topic` is set |
| `server_url` | `"https://ntfy.sh"` | |
| `topic` | `null` | |
| `token_env` | `null` | Env var that holds an ntfy access token (sent as a Bearer token) |
| `paper_base_url` | `null` | For example `http://bugle.lan:8420/papers`. The link in success notices is `<paper_base_url>/<paper_id>`. |

## `api` (deployment)

| Key | Default | Notes |
|-----|---------|-------|
| `host` | `"127.0.0.1"` | The Docker image sets `0.0.0.0` |
| `port` | `8420` | |

## `logging` (deployment)

| Key | Default | Notes |
|-----|---------|-------|
| `log_dir` | `<data_dir>/logs` | Rotated plain-text event log |
| `when` | `"midnight"` | Rotation interval (`TimedRotatingFileHandler` `when`) |
| `backup_count` | `14` | Number of rotated files kept |

## Secrets (environment variables)

Secrets are read from the process environment first, then from the env file. The
configuration stores only variable **names**, so the names below are defaults or
suggestions (as in `.env.example`). Any name works, as long as the `*_env` key points at
it.

| Variable | Used by | Referenced from |
|----------|---------|-----------------|
| `ANTHROPIC_API_KEY` | Claude backend | `llm.api_key_env` (default) |
| `CLAUDE_CODE_OAUTH_TOKEN` | Claude Code backend (optional) | `llm.oauth_token_env` (default) |
| `OPENAI_API_KEY` | OpenAI-compatible backend, if it needs a key | `llm.api_key_env` |
| `BRAVE_SEARCH_API_KEY` | Brave Search | `search.api_key_env`, or the fallback when it is unset |
| `PLEX_TOKEN` | Plex source | `token_env` |
| `KAVITA_API_KEY` | Kavita source | `api_key_env` |
| `KAVITA_EXPORT_API_KEY` | Kavita export (library scan, needs an admin API key) | `api_key_env` |
| `KAVITA_UPLOAD_TOKEN` | Kavita export, `upload_url` mode | `upload_token_env` |
| `CALIBRE_WEB_PASSWORD` | Calibre-Web export | `password_env` |
| `SMTP_PASSWORD` | Email export | `password_env` |
| `NTFY_TOKEN` | ntfy | `ntfy.token_env` |
| `SEARXNG_SECRET` | The bundled SearXNG container (docker-compose only) | — |

Non-secret control variables: `LOCAL_BUGLE_CONFIG` (config file path),
`LOCAL_BUGLE_ENV_FILE` (env file path), and `LOCAL_BUGLE_*` overrides.

## Interest source config (`POST /interest-sources`)

```json
{"source_type": "plex|kavita|rss|file", "config": { ... }, "retention_days": 30}
```

`retention_days` (default 30, minimum 1) is how long an interest from this source stays
active after it was discovered. Keys marked * are required. Unknown keys and inline
secret keys (`token`, `api_key`, `password`, `secret`, …) are rejected with 422.

All HTTP sources also accept `timeout_seconds` (default `20`) and `verify_tls` (default
`true`).

**plex**

| Key | Default | |
|-----|---------|-|
| `base_url`* | | For example `http://plex:32400` |
| `token_env`* | | Env var that holds the `X-Plex-Token` |
| `account_id` | unset | Restrict the history to one Plex account id |
| `recent_limit` | `20` | Distinct recently watched titles |
| `most_watched_limit` | `10` | Most-played titles in the history window |
| `history_size` | `200` | History entries fetched |
| `include_item_titles` | `false` | Also emit episode and track titles, not only show or artist |

**kavita**

| Key | Default | |
|-----|---------|-|
| `base_url`* | | For example `http://kavita:5000` |
| `api_key_env`* | | Env var that holds the user's Kavita API key |
| `max_series` | `20` | |
| `include_in_progress` | `true` | |
| `include_recently_read` | `true` | |
| `include_completed` | `true` | |
| `include_authors` | `true` | Emit each author as a separate interest |

**rss**

| Key | Default | |
|-----|---------|-|
| `feed_urls`* | | A list of feed URLs. `feed_url` (a single string) is also accepted. |
| `max_entries_per_feed` | `20` | |
| `include_categories` | `true` | Also emit category and tag terms |

**file**

| Key | Default | |
|-----|---------|-|
| `path`* | | One topic per line. Blank lines and `#` lines are ignored. The file is re-read on every poll. |
| `encoding` | `"utf-8"` | |

## Export destination config (`POST /export-destinations`)

```json
{"destination_type": "kavita|calibre|email", "config": { ... }, "per_destination_retention_days": null}
```

`per_destination_retention_days` (minimum 1, or `null` to never prune) removes this
system's own issues from the destination after that many days. Email must leave it
`null`. Each destination gets up to 3 delivery attempts per run.

**kavita**

| Key | Default | |
|-----|---------|-|
| `base_url`* | | |
| `api_key_env`* | | An admin user's API key, used to trigger the library scan |
| `library_id`* | | Kavita library id (an integer) |
| `library_path` | | Folder that Kavita also sees, such as a shared volume. Set exactly one of `library_path` or `upload_url`. |
| `upload_url` | | HTTP endpoint, for example WebDAV, that stores files in the library |
| `upload_token_env` | | Bearer token for `upload_url` |
| `upload_method` | `"put"` | `"put"` (`PUT <upload_url>/<file>`) or `"post"` (multipart `file` field) |
| `series_folder` | `"The Local Bugle"` | Subfolder inside the library |
| `formats` | `["pdf"]` | `["pdf"]`, `["epub"]` or both |
| `scan` | `true` | Trigger a library scan after upload |
| `timeout_seconds` | `30` | |
| `verify_tls` | `true` | |

Pruning works only in `library_path` mode.

**calibre** (Calibre-Web; uploads must be enabled and the user needs upload permission)

| Key | Default | |
|-----|---------|-|
| `base_url`* | | Calibre-Web URL |
| `username`* | | |
| `password_env`* | | |
| `formats` | `["epub"]` | |
| `timeout_seconds` | `60` | |
| `verify_tls` | `true` | |

**email**

| Key | Default | |
|-----|---------|-|
| `smtp_host`* | | |
| `from_addr`* | | |
| `to_addrs`* | | A list, or one address as a string |
| `smtp_port` | 587, or 465 for `ssl` | |
| `security` | `"starttls"` | `"starttls"`, `"ssl"` or `"none"` (only for a trusted local relay) |
| `username` | | Set both `username` and `password_env`, or neither |
| `password_env` | | |
| `subject_prefix` | `"The Local Bugle"` | |
| `attach_epub` | `false` | The PDF is always attached |
| `timeout_seconds` | `30` | |
