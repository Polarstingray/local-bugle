# REST API

The daemon serves the configuration API on `api.host:api.port` (default
`127.0.0.1:8420`). It is implemented in `src/local_bugle/api/app.py`. An interactive
OpenAPI UI is served at `/docs`, and the schema at `/openapi.json`.

The API has **no authentication**, because v1 is single-user. Keep it on localhost or a
trusted LAN.

Conventions:

- Request and response bodies are JSON. Unknown top-level request fields return 422.
- Validation errors never echo the submitted values. Values in source and destination
  `config` whose key looks like a secret are masked as `"***"` in responses.
- Timestamps are ISO 8601 UTC strings.

Examples use `B=http://localhost:8420`.

## Health and status

### `GET /health`

```json
{"status": "ok", "version": "0.1.0"}
```

### `GET /status`

```json
{
  "run_in_progress": false,
  "current_run": null,
  "scheduler_running": true,
  "next_fire_at": "2026-11-30T12:30:00+00:00",
  "next_fire_at_local": "2026-11-30T06:30:00-06:00",
  "last_outcome": {
    "run_id": "…", "succeeded": true, "abort_reason": null,
    "message": "", "partial_failures": ["<destination_id>"], "chapters": 6
  }
}
```

`next_fire_at_local` is the same instant in the configured `timezone`.
`current_run` has the run shape shown under `GET /runs`. `last_outcome` is `null` until
a run has finished since the daemon started.

## Settings

### `GET /settings`

Returns every setting (see [configuration.md](configuration.md)). It also returns
`_read_only`, the list of deployment fields:
`["api", "data_dir", "db_path", "env_file", "logging", "output_dir"]`.

### `PUT /settings`

The body is merged deeply into the current settings, so you only need to send what
changes. The merged result is validated, saved to the database, and takes effect at the
next run. The scheduler picks up a new interval right away. The response is the new
settings, in the same shape as `GET /settings`.

```sh
curl -X PUT $B/settings -H 'Content-Type: application/json' \
  -d '{"generation_interval": "weekly", "budget": {"per_run_usd": 0.50},
       "ntfy": {"enabled": true, "topic": "my-bugle"}}'
```

- `400`: the body changes a deployment field.
- `422`: validation failed. `detail` is a list of `{loc, msg, type}`.

## Interest sources

Body for `POST` and `PUT`:

```json
{"source_type": "rss", "config": {"feed_urls": ["https://example.org/feed.xml"]}, "retention_days": 30}
```

`source_type` is one of `plex`, `kavita`, `rss` or `file`. `retention_days` defaults to
30 and must be at least 1. The `config` keys for each type are in
[configuration.md](configuration.md#interest-source-config-post-interest-sources).

| Method & path | Success | Errors |
|---------------|---------|--------|
| `GET /interest-sources` | 200, a list | |
| `POST /interest-sources` | 201, the created source | 422 for an unknown type, unknown keys or an inline secret |
| `GET /interest-sources/{source_id}` | 200 | 404 |
| `PUT /interest-sources/{source_id}` | 200 (replaces the whole row) | 404, 422 |
| `DELETE /interest-sources/{source_id}` | 204 | 404 |

Response shape:

```json
{"source_id": "…", "source_type": "rss", "config": {"feed_urls": ["…"]}, "retention_days": 30}
```

Secrets are checked at run time, not when you save. If a referenced env var is missing,
that source is skipped for the run and the problem is written to the log.

## Export destinations

Body for `POST` and `PUT`:

```json
{
  "destination_type": "email",
  "config": {"smtp_host": "smtp.example.org", "from_addr": "bugle@example.org",
             "to_addrs": ["me@example.org"], "username": "bugle", "password_env": "SMTP_PASSWORD"},
  "per_destination_retention_days": null
}
```

`destination_type` is one of `kavita`, `calibre` or `email`.
`per_destination_retention_days` is `null` or at least 1, and must be `null` for email.

| Method & path | Success | Errors |
|---------------|---------|--------|
| `GET /export-destinations` | 200, a list | |
| `POST /export-destinations` | 201, the created destination | 422 |
| `GET /export-destinations/{destination_id}` | 200 | 404 |
| `PUT /export-destinations/{destination_id}` | 200 (replaces the whole row) | 404, 422 |
| `DELETE /export-destinations/{destination_id}` | 204 | 404 |

The response has the same shape as the request, plus `destination_id`.

## Interests

### `GET /interests?source_id=&include_expired=false`

Returns the current interest list. Expired interests are hidden unless
`include_expired=true`.

```json
[{"interest_id": "…", "source_id": "…", "value": "Dune",
  "discovered_at": "…", "expires_at": "…"}]
```

## Runs

### `GET /runs?limit=50`

`limit` can be 1 to 1000. Newest runs come first.

```json
[{"run_id": "…", "status": "succeeded", "trigger_type": "scheduled",
  "started_at": "…", "ended_at": "…", "abort_reason": null}]
```

`status` is one of `idle`, `polling`, `discovering`, `scoring`, `composing`,
`assembling`, `exporting`, `archiving`, `succeeded` or `failed`. `abort_reason` is one of
`timeout`, `all_destinations_exhausted`, `crash_recovery`, `error`, `budget` or `null`.

### `GET /runs/{run_id}`

Returns the run shape above, plus these fields:

```json
{"articles": {"total": 24, "included": 6, "skipped": 0}, "chapters": 6,
 "papers": [{"paper_id": "…", "run_id": "…", "generated_at": "…", "archived_at": null,
             "has_epub": true, "pdf_url": "/papers/…?format=pdf", "epub_url": "/papers/…?format=epub"}]}
```

Returns 404 for an unknown run.

### `POST /runs`

Starts a manual run in the background.

- `202`: `{"accepted": true, "trigger_type": "manual"}`
- `409`: a run is already in progress.

## Logs

### `GET /logs?limit=200`

Returns the last `limit` lines of the rotated event log. `limit` can be 1 to 5000.

```json
{"lines": ["2026-11-29T06:00:00.000000+00:00 run=… event=RunStarted trigger=scheduled", "…"]}
```

## Papers

| Method & path | Result |
|---------------|--------|
| `GET /papers?limit=50` | A list of papers in the shape shown under `GET /runs/{run_id}`, newest first |
| `GET /papers/latest?format=pdf\|epub` | The newest paper that has not been archived. The format defaults to `pdf`. |
| `GET /papers/{paper_id}?format=pdf\|epub` | That paper's file |

File responses use `application/pdf` or `application/epub+zip`.

- `404`: no paper exists, the paper has no file in that format, or the file is missing
  or outside `output_dir`.
- `410`: the paper has been archived. Its file is in the archive folder.

```sh
curl -o bugle.epub "$B/papers/latest?format=epub"
```

## Erase all data

### `POST /erase`

This deletes every database row (settings, interest sources, interests, destinations,
runs, articles, chapters, papers, export attempts and the cost ledger) and everything
inside `output_dir` and `archive_dir`. The body must contain the exact confirmation
phrase:

```sh
curl -X POST $B/erase -H 'Content-Type: application/json' \
  -d '{"confirm": "ERASE ALL MY DATA"}'
```

```json
{"erased": true, "rows_deleted": {"interests": 42, "…": 0}, "paths_removed": 17}
```

| Status | Meaning |
|--------|---------|
| 200 | Erased. After this the settings come from the config file and environment again. |
| 400 | `confirm` is missing or not exactly `ERASE ALL MY DATA` |
| 409 | A generation run is in progress. Try again later. |
| 422 | The body has unknown fields |
| 500 | Erasure was refused (an unsafe directory) or failed part-way. `detail` contains `message`, `errors` (a count) and `rows_deleted`. |

The database file itself, the empty directories and the rotated log files are kept.
