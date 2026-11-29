# The Local Bugle

<!-- CI badge: replace OWNER/REPO with the GitHub repository path. -->
[![CI](https://github.com/OWNER/REPO/actions/workflows/ci.yml/badge.svg)](https://github.com/OWNER/REPO/actions/workflows/ci.yml)

The Local Bugle is a self-hosted, single-user daemon. On a schedule you choose, it
turns your interests into a personalized PDF and EPUB styled like a newspaper, and
delivers it to your reading apps. Interests come from what you watch on Plex, what you
read on Kavita, your RSS/Atom feeds, and a plain topic file. The output is sized for an
iPad-class screen.

The design is in [`docs/local-bugle-design.tex`](docs/local-bugle-design.tex).

## Features

- **Internal scheduling**: a daily (default), bi-daily or weekly interval, or any
  number of hours, optionally aligned to a time of day in your time zone, plus a
  per-run timeout. No external cron.
- **Four interest sources**: Plex (recently and most watched), Kavita (in progress,
  recently read and completed series, with authors as separate interests), RSS/Atom
  feeds, and a static topic file. Each source has its own interest retention period.
- **Article discovery** through a self-hosted SearXNG instance or the Brave Search API.
- **Two-stage relevance scoring**: a local semantic pass with no model download and no
  GPU, then an LLM judgment on the top candidates for each interest only.
- **Partial-AI chapters**: one AI summary paragraph plus a short, attributed verbatim
  excerpt. The article is not rewritten wholesale.
- **Swappable LLM backend**: Claude through the Anthropic Messages API (API key),
  Claude through Claude Code with a **Claude subscription** (no API key needed), or any
  OpenAI-compatible endpoint, including local models.
- **Hard AI spend ceilings** per run and/or per rolling period. When a ceiling is hit,
  the remaining articles are skipped and you get a shorter paper. The run does not fail.
- **Three export destinations**: Kavita, Calibre-Web and email (SMTP). Each destination
  gets up to 3 attempts per run, and one failing destination does not block the others.
- **Retention**: expired papers are batched and compressed into an archive folder, never
  deleted. Kavita and Calibre-Web can also prune old issues on their own schedules.
- **One-step data erasure** through `POST /erase`.
- **ntfy notifications** on success (with a paper link) and on failure.
- **Privacy**: the daemon only touches sources, destinations and paths you configure.
  LLM prompts contain only interest and article text. Secrets live only in environment
  variables.
- **Local REST API** for all configuration, with an OpenAPI UI at `/docs`.
- SQLite persistence, rotated plain-text logs, and a single Docker container.

## Quickstart with Docker Compose

```sh
cp .env.example .env          # add ANTHROPIC_API_KEY (or CLAUDE_CODE_OAUTH_TOKEN, see below) plus the secrets for the sources/destinations you use
mkdir -p data && sudo chown 10001:10001 data   # the container runs as uid 10001 and writes to ./data
docker compose --profile searxng up -d         # the daemon plus a bundled SearXNG for search
```

- If you use Brave Search instead of the bundled SearXNG, set
  `LOCAL_BUGLE_SEARCH__PROVIDER=brave` and `BRAVE_SEARCH_API_KEY` in `.env`, then run
  `docker compose up -d`.
- To change any other setting, add `LOCAL_BUGLE_*` overrides to `.env` (see
  [configuration](docs/configuration.md)) or use `PUT /settings` once the daemon is up.
- The API is published on `127.0.0.1:8420` only. Open `http://localhost:8420/docs` for
  the OpenAPI UI.
- All state lives in `./data`: `local_bugle.db`, `papers/`, `archive/` and `logs/`.

The first scheduled run fires one interval after the first start, or at the next
`schedule_start` time if you set one (see [configuration](docs/configuration.md#scheduling)).
Use `POST /runs` (below) to generate a paper right away.

## Local development quickstart

Requires Python 3.11 or newer.

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/local-bugle --config bugle.toml --data-dir ./data --env-file .env
```

A minimal `bugle.toml`:

```toml
generation_interval = "daily"
generation_timeout_minutes = 120

[search]
provider = "searxng"
base_url = "http://localhost:8080"

[api]
port = 8420
```

Other flags: `--check-config` prints the merged configuration and exits;
`--log-level` sets the console log level (default `INFO`);
`--version`. `python -m local_bugle` works the same as `local-bugle`. Config files can be
`.toml`, `.json` or `.yaml`/`.yml` (YAML needs `pip install -e '.[yaml]'`).

## Configuration overview

| What | Where it lives |
|------|----------------|
| Deployment: `data_dir`, `output_dir`, `db_path`, `env_file`, `api`, `logging` | Config file, `LOCAL_BUGLE_*` env vars, CLI. Read-only through the API. |
| User settings: interval, timeout, retention, archive folder, budget, LLM, search, relevance, composition, ntfy | Seeded from the config file and env on first start, then stored in the database and edited with `PUT /settings` |
| Interest sources and export destinations | Database rows, managed through the API |
| Secrets | Environment variables or the `--env-file` only. Configuration stores only the variable *names* (`*_env` keys). |

Precedence for bootstrap values: CLI > environment > config file > defaults. Once the
database holds a settings row, that row wins for user settings, so changing `.env` later
does not change them. Use `PUT /settings` instead. See
[docs/configuration.md](docs/configuration.md) for every setting.

## Adding interest sources and export destinations

The examples assume the API is at `localhost:8420`. Secrets are always referenced by
environment-variable name. Inline secrets are rejected with 422.

```sh
# RSS feeds
curl -X POST localhost:8420/interest-sources -H 'Content-Type: application/json' -d '{
  "source_type": "rss",
  "config": {"feed_urls": ["https://example.org/feed.xml"]},
  "retention_days": 14
}'

# Plex (token in PLEX_TOKEN)
curl -X POST localhost:8420/interest-sources -H 'Content-Type: application/json' -d '{
  "source_type": "plex",
  "config": {"base_url": "http://plex:32400", "token_env": "PLEX_TOKEN"}
}'

# Static topic file (in Docker, mount it into the container first; see docker-compose.yml)
curl -X POST localhost:8420/interest-sources -H 'Content-Type: application/json' -d '{
  "source_type": "file", "config": {"path": "/config/topics.txt"}
}'

# Kavita export into a library folder shared with Kavita, pruned after 30 days
curl -X POST localhost:8420/export-destinations -H 'Content-Type: application/json' -d '{
  "destination_type": "kavita",
  "config": {"base_url": "http://kavita:5000", "api_key_env": "KAVITA_EXPORT_API_KEY",
             "library_id": 3, "library_path": "/kavita-library"},
  "per_destination_retention_days": 30
}'

# Email (password in SMTP_PASSWORD)
curl -X POST localhost:8420/export-destinations -H 'Content-Type: application/json' -d '{
  "destination_type": "email",
  "config": {"smtp_host": "smtp.example.org", "from_addr": "bugle@example.org",
             "to_addrs": ["me@example.org"], "username": "bugle", "password_env": "SMTP_PASSWORD"}
}'

# Generate a paper now, then download it
curl -X POST localhost:8420/runs
curl -o latest.pdf 'localhost:8420/papers/latest?format=pdf'
```

The full endpoint reference is in [docs/api.md](docs/api.md).

## Tests and lint

```sh
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/python -m pytest --cov=local_bugle --cov-report=term-missing
```

When coverage is measured, it must stay at or above 85%. CI
([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs ruff and pytest with
coverage on Python 3.11, 3.12 and 3.13, then builds the Docker image and smoke-tests
`/health`. See [docs/testing.md](docs/testing.md).

## Documentation

- [docs/architecture.md](docs/architecture.md): subsystems, the class-to-module map,
  the pipeline and run lifecycle, design patterns, and deviations from the design
- [docs/configuration.md](docs/configuration.md): every setting, secret, and source or
  destination config shape
- [docs/api.md](docs/api.md): the REST API reference
- [docs/operations.md](docs/operations.md): running the daemon, timeouts, and known
  limitations
- [docs/testing.md](docs/testing.md): the test layout, scenario tests, and CI

## License

MIT. See [LICENSE](LICENSE).
