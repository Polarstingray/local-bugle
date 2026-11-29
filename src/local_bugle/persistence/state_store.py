"""SQLite-backed StateStore: the only code that touches the database.

The schema is exactly the ten tables of the design's Data Stores section. A few
non-key columns beyond the design's "key columns" are added where the domain
model needs them to round-trip (``generation_runs.abort_reason``,
``chapters.attribution``, ``articles.snippet``/``source_name``,
``export_attempts.detail``, the settings-table columns).

Conventions:

* every timestamp is stored as ISO-8601 UTC text with microseconds
  (``2026-11-28T06:00:00.000000+00:00``), so string order == time order;
* foreign keys are enforced (``PRAGMA foreign_keys = ON``);
* every public mutator runs in a single transaction;
* the store is safe to share between threads (one connection + a lock).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from local_bugle.config import Settings
from local_bugle.models import (
    AbortReason,
    Article,
    ArticleDecision,
    Chapter,
    CostEntry,
    DestinationType,
    ExportAttempt,
    ExportAttemptStatus,
    ExportDestinationConfig,
    GenerationRun,
    Interest,
    InterestSourceConfig,
    Paper,
    RunStatus,
    SourceType,
    TriggerType,
    ensure_utc,
    utcnow,
)

SCHEMA_VERSION = 1

#: Tables in dependency order (parents first). ``wipe_all`` deletes in reverse.
TABLES: tuple[str, ...] = (
    "settings",
    "interest_sources",
    "interests",
    "export_destinations",
    "generation_runs",
    "articles",
    "chapters",
    "papers",
    "export_attempts",
    "cost_ledger",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id                          INTEGER PRIMARY KEY CHECK (id = 1),
    generation_interval_hours   REAL    NOT NULL,
    generation_timeout_minutes  REAL    NOT NULL,
    paper_retention_days        INTEGER NOT NULL,
    run_budget_usd              REAL,
    period_budget_usd           REAL,
    llm_config                  TEXT    NOT NULL,
    archive_dir                 TEXT    NOT NULL,
    extra_config                TEXT    NOT NULL DEFAULT '{}',
    updated_at                  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS interest_sources (
    source_id       TEXT PRIMARY KEY,
    source_type     TEXT NOT NULL CHECK (source_type IN ('plex', 'kavita', 'rss', 'file')),
    config          TEXT NOT NULL DEFAULT '{}',
    retention_days  INTEGER NOT NULL CHECK (retention_days >= 0)
);

CREATE TABLE IF NOT EXISTS interests (
    interest_id    TEXT PRIMARY KEY,
    source_id      TEXT NOT NULL REFERENCES interest_sources(source_id) ON DELETE CASCADE,
    value          TEXT NOT NULL,
    discovered_at  TEXT NOT NULL,
    expires_at     TEXT,
    UNIQUE (source_id, value)
);
CREATE INDEX IF NOT EXISTS idx_interests_expires ON interests(expires_at);

CREATE TABLE IF NOT EXISTS export_destinations (
    destination_id                  TEXT PRIMARY KEY,
    destination_type                TEXT NOT NULL
        CHECK (destination_type IN ('kavita', 'calibre', 'email')),
    config                          TEXT NOT NULL DEFAULT '{}',
    per_destination_retention_days  INTEGER
);

CREATE TABLE IF NOT EXISTS generation_runs (
    run_id        TEXT PRIMARY KEY,
    started_at    TEXT NOT NULL,
    ended_at      TEXT,
    status        TEXT NOT NULL,
    trigger_type  TEXT NOT NULL,
    abort_reason  TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_started ON generation_runs(started_at);

CREATE TABLE IF NOT EXISTS articles (
    article_id       TEXT PRIMARY KEY,
    run_id           TEXT NOT NULL REFERENCES generation_runs(run_id) ON DELETE CASCADE,
    interest_id      TEXT REFERENCES interests(interest_id) ON DELETE SET NULL,
    url              TEXT NOT NULL,
    title            TEXT NOT NULL,
    snippet          TEXT NOT NULL DEFAULT '',
    source_name      TEXT NOT NULL DEFAULT '',
    relevance_score  REAL,
    decision         TEXT CHECK (decision IN ('included', 'excluded', 'skipped'))
);
CREATE INDEX IF NOT EXISTS idx_articles_run ON articles(run_id);

CREATE TABLE IF NOT EXISTS chapters (
    chapter_id    TEXT PRIMARY KEY,
    run_id        TEXT NOT NULL REFERENCES generation_runs(run_id) ON DELETE CASCADE,
    article_id    TEXT NOT NULL REFERENCES articles(article_id) ON DELETE CASCADE,
    summary_text  TEXT NOT NULL,
    excerpt_text  TEXT NOT NULL,
    order_index   INTEGER NOT NULL,
    attribution   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_chapters_run ON chapters(run_id, order_index);

CREATE TABLE IF NOT EXISTS papers (
    paper_id      TEXT PRIMARY KEY,
    run_id        TEXT NOT NULL REFERENCES generation_runs(run_id) ON DELETE CASCADE,
    pdf_path      TEXT NOT NULL,
    epub_path     TEXT,
    generated_at  TEXT NOT NULL,
    archived_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_papers_generated ON papers(generated_at);

CREATE TABLE IF NOT EXISTS export_attempts (
    attempt_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id        TEXT NOT NULL REFERENCES papers(paper_id) ON DELETE CASCADE,
    destination_id  TEXT REFERENCES export_destinations(destination_id) ON DELETE SET NULL,
    attempt_number  INTEGER NOT NULL CHECK (attempt_number >= 1),
    status          TEXT NOT NULL CHECK (status IN ('success', 'failure')),
    attempted_at    TEXT NOT NULL,
    detail          TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS cost_ledger (
    entry_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT REFERENCES generation_runs(run_id) ON DELETE SET NULL,
    tokens       INTEGER NOT NULL CHECK (tokens >= 0),
    cost_usd     REAL    NOT NULL CHECK (cost_usd >= 0),
    recorded_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cost_recorded ON cost_ledger(recorded_at);
"""

_TERMINAL_STATUSES = (RunStatus.SUCCEEDED.value, RunStatus.FAILED.value)


class StateStoreError(RuntimeError):
    """Raised for persistence-level failures (e.g. missing referenced rows)."""


def to_iso(value: datetime) -> str:
    """Serialize an aware/naive datetime as fixed-width ISO-8601 UTC text."""
    return ensure_utc(value).isoformat(timespec="microseconds")


def from_iso(value: str) -> datetime:
    return ensure_utc(datetime.fromisoformat(value))


def _opt_iso(value: datetime | None) -> str | None:
    return to_iso(value) if value is not None else None


def _opt_dt(value: str | None) -> datetime | None:
    return from_iso(value) if value is not None else None


class StateStore:
    """Narrow persistence interface over the SQLite database."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        # executescript() runs the DDL as its own script; every statement is idempotent.
        self._conn.executescript(_SCHEMA)
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # -- lifecycle -----------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Cursor]:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                yield cur
            except BaseException:
                cur.execute("ROLLBACK")
                raise
            else:
                cur.execute("COMMIT")
            finally:
                cur.close()

    def _query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def table_names(self) -> list[str]:
        """Names of the application tables present in the database (for diagnostics)."""
        rows = self._query(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
        return sorted(r["name"] for r in rows)

    # -- settings --------------------------------------------------------------

    def load_settings(self) -> Settings | None:
        """Return the stored settings row, or ``None`` if never saved."""
        rows = self._query("SELECT * FROM settings WHERE id = 1")
        if not rows:
            return None
        row = rows[0]
        data: dict[str, Any] = json.loads(row["extra_config"])
        data["generation_interval"] = row["generation_interval_hours"]
        data["generation_timeout_minutes"] = row["generation_timeout_minutes"]
        data["paper_retention_days"] = row["paper_retention_days"]
        budget = dict(data.get("budget") or {})
        budget["per_run_usd"] = row["run_budget_usd"]
        budget["per_period_usd"] = row["period_budget_usd"]
        data["budget"] = budget
        data["llm"] = json.loads(row["llm_config"])
        data["archive_dir"] = row["archive_dir"]
        return Settings.model_validate(data)

    def save_settings(self, settings: Settings) -> None:
        """Insert or replace the single settings row."""
        data = settings.model_dump(mode="json")
        llm = data.pop("llm")
        archive_dir = data.pop("archive_dir")
        interval = data.pop("generation_interval")
        timeout = data.pop("generation_timeout_minutes")
        retention = data.pop("paper_retention_days")
        budget = data["budget"]
        with self._transaction() as cur:
            cur.execute(
                """
                INSERT INTO settings (id, generation_interval_hours, generation_timeout_minutes,
                    paper_retention_days, run_budget_usd, period_budget_usd, llm_config,
                    archive_dir, extra_config, updated_at)
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    generation_interval_hours = excluded.generation_interval_hours,
                    generation_timeout_minutes = excluded.generation_timeout_minutes,
                    paper_retention_days = excluded.paper_retention_days,
                    run_budget_usd = excluded.run_budget_usd,
                    period_budget_usd = excluded.period_budget_usd,
                    llm_config = excluded.llm_config,
                    archive_dir = excluded.archive_dir,
                    extra_config = excluded.extra_config,
                    updated_at = excluded.updated_at
                """,
                (
                    interval,
                    timeout,
                    retention,
                    budget["per_run_usd"],
                    budget["per_period_usd"],
                    json.dumps(llm),
                    archive_dir,
                    json.dumps(data),
                    to_iso(utcnow()),
                ),
            )

    # -- interest sources ------------------------------------------------------

    def save_interest_source(self, source: InterestSourceConfig) -> None:
        """Insert or update an interest source (keyed by ``source_id``)."""
        with self._transaction() as cur:
            cur.execute(
                """
                INSERT INTO interest_sources (source_id, source_type, config, retention_days)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    source_type = excluded.source_type,
                    config = excluded.config,
                    retention_days = excluded.retention_days
                """,
                (
                    source.source_id,
                    SourceType(source.source_type).value,
                    json.dumps(source.config),
                    source.retention_days,
                ),
            )

    def get_interest_source(self, source_id: str) -> InterestSourceConfig | None:
        rows = self._query("SELECT * FROM interest_sources WHERE source_id = ?", (source_id,))
        return _row_to_source(rows[0]) if rows else None

    def list_interest_sources(self) -> list[InterestSourceConfig]:
        rows = self._query("SELECT * FROM interest_sources ORDER BY rowid")
        return [_row_to_source(r) for r in rows]

    def delete_interest_source(self, source_id: str) -> bool:
        """Delete a source and (by cascade) its interests. Returns True if it existed."""
        with self._transaction() as cur:
            cur.execute("DELETE FROM interest_sources WHERE source_id = ?", (source_id,))
            return cur.rowcount > 0

    # -- export destinations ---------------------------------------------------

    def save_export_destination(self, destination: ExportDestinationConfig) -> None:
        """Insert or update an export destination (keyed by ``destination_id``)."""
        with self._transaction() as cur:
            cur.execute(
                """
                INSERT INTO export_destinations (destination_id, destination_type, config,
                    per_destination_retention_days)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(destination_id) DO UPDATE SET
                    destination_type = excluded.destination_type,
                    config = excluded.config,
                    per_destination_retention_days = excluded.per_destination_retention_days
                """,
                (
                    destination.destination_id,
                    DestinationType(destination.destination_type).value,
                    json.dumps(destination.config),
                    destination.per_destination_retention_days,
                ),
            )

    def get_export_destination(self, destination_id: str) -> ExportDestinationConfig | None:
        rows = self._query(
            "SELECT * FROM export_destinations WHERE destination_id = ?", (destination_id,)
        )
        return _row_to_destination(rows[0]) if rows else None

    def list_export_destinations(self) -> list[ExportDestinationConfig]:
        rows = self._query("SELECT * FROM export_destinations ORDER BY rowid")
        return [_row_to_destination(r) for r in rows]

    def delete_export_destination(self, destination_id: str) -> bool:
        """Delete a destination; past export attempts keep a NULL destination_id."""
        with self._transaction() as cur:
            cur.execute(
                "DELETE FROM export_destinations WHERE destination_id = ?", (destination_id,)
            )
            return cur.rowcount > 0

    # -- interests ---------------------------------------------------------------

    def upsert_interests(self, interests: Iterable[Interest]) -> list[Interest]:
        """Merge interests into the store and return them as stored.

        An interest matching an existing row by ``interest_id`` *or* by
        ``(source_id, value)`` updates that row's ``expires_at`` (re-seeing an
        interest refreshes its retention) while keeping the original id and
        ``discovered_at``. Others are inserted.
        """
        stored: list[Interest] = []
        with self._transaction() as cur:
            for interest in interests:
                row = cur.execute(
                    "SELECT * FROM interests WHERE interest_id = ? "
                    "OR (source_id = ? AND value = ?)",
                    (interest.interest_id, interest.source_id, interest.value),
                ).fetchone()
                if row is None:
                    cur.execute(
                        "INSERT INTO interests (interest_id, source_id, value, discovered_at,"
                        " expires_at) VALUES (?, ?, ?, ?, ?)",
                        (
                            interest.interest_id,
                            interest.source_id,
                            interest.value,
                            to_iso(interest.discovered_at),
                            _opt_iso(interest.expires_at),
                        ),
                    )
                    stored.append(interest)
                else:
                    cur.execute(
                        "UPDATE interests SET expires_at = ? WHERE interest_id = ?",
                        (_opt_iso(interest.expires_at), row["interest_id"]),
                    )
                    existing = _row_to_interest(row)
                    existing.expires_at = interest.expires_at
                    stored.append(existing)
        return stored

    def list_interests(
        self, source_id: str | None = None, active_at: datetime | None = None
    ) -> list[Interest]:
        """List interests, optionally for one source and/or only those unexpired at a time."""
        sql = "SELECT * FROM interests WHERE 1 = 1"
        params: list[Any] = []
        if source_id is not None:
            sql += " AND source_id = ?"
            params.append(source_id)
        if active_at is not None:
            sql += " AND (expires_at IS NULL OR expires_at > ?)"
            params.append(to_iso(active_at))
        sql += " ORDER BY discovered_at, rowid"
        return [_row_to_interest(r) for r in self._query(sql, params)]

    def delete_interests(self, interest_ids: Iterable[str]) -> int:
        """Delete the given interests; returns the number of rows removed."""
        ids = list(interest_ids)
        if not ids:
            return 0
        deleted = 0
        with self._transaction() as cur:
            for interest_id in ids:
                cur.execute("DELETE FROM interests WHERE interest_id = ?", (interest_id,))
                deleted += cur.rowcount
        return deleted

    # -- runs ----------------------------------------------------------------------

    def create_run(self, run: GenerationRun) -> None:
        with self._transaction() as cur:
            cur.execute(
                "INSERT INTO generation_runs (run_id, started_at, ended_at, status, trigger_type,"
                " abort_reason) VALUES (?, ?, ?, ?, ?, ?)",
                _run_params(run),
            )

    def save_run_state(self, run: GenerationRun) -> None:
        """Persist the run's current status/ended_at/abort_reason."""
        with self._transaction() as cur:
            cur.execute(
                "UPDATE generation_runs SET started_at = ?, ended_at = ?, status = ?,"
                " trigger_type = ?, abort_reason = ? WHERE run_id = ?",
                (*_run_params(run)[1:], run.run_id),
            )
            if cur.rowcount == 0:
                raise StateStoreError(f"unknown run {run.run_id}")

    def get_run(self, run_id: str) -> GenerationRun | None:
        rows = self._query("SELECT * FROM generation_runs WHERE run_id = ?", (run_id,))
        return _row_to_run(rows[0]) if rows else None

    def list_runs(self, limit: int | None = None) -> list[GenerationRun]:
        """Runs, most recent first."""
        sql = "SELECT * FROM generation_runs ORDER BY started_at DESC, rowid DESC"
        params: tuple[Any, ...] = ()
        if limit is not None:
            sql += " LIMIT ?"
            params = (limit,)
        return [_row_to_run(r) for r in self._query(sql, params)]

    def mark_incomplete_runs_failed(self, now: datetime | None = None) -> list[str]:
        """Startup recovery (NFR-05): fail every non-terminal run; return their ids."""
        now_iso = to_iso(now or utcnow())
        with self._transaction() as cur:
            ids = [
                r["run_id"]
                for r in cur.execute(
                    "SELECT run_id FROM generation_runs WHERE status NOT IN (?, ?)",
                    _TERMINAL_STATUSES,
                ).fetchall()
            ]
            cur.executemany(
                "UPDATE generation_runs SET status = ?, abort_reason = ?, ended_at = ?"
                " WHERE run_id = ?",
                [
                    (RunStatus.FAILED.value, AbortReason.CRASH_RECOVERY.value, now_iso, run_id)
                    for run_id in ids
                ],
            )
        return ids

    # -- articles & chapters ---------------------------------------------------------

    def save_articles(self, run_id: str, articles: Iterable[Article]) -> None:
        """Insert or update (by ``article_id``) the run's articles, e.g. after scoring."""
        rows = [
            (
                a.article_id,
                run_id,
                a.interest_id,
                a.url,
                a.title,
                a.snippet,
                a.source_name,
                a.relevance_score,
                a.decision.value if a.decision is not None else None,
            )
            for a in articles
        ]
        with self._transaction() as cur:
            cur.executemany(
                """
                INSERT INTO articles (article_id, run_id, interest_id, url, title, snippet,
                    source_name, relevance_score, decision)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(article_id) DO UPDATE SET
                    interest_id = excluded.interest_id,
                    url = excluded.url,
                    title = excluded.title,
                    snippet = excluded.snippet,
                    source_name = excluded.source_name,
                    relevance_score = excluded.relevance_score,
                    decision = excluded.decision
                """,
                rows,
            )

    def list_articles(self, run_id: str) -> list[Article]:
        rows = self._query("SELECT * FROM articles WHERE run_id = ? ORDER BY rowid", (run_id,))
        return [_row_to_article(r) for r in rows]

    def save_chapters(self, run_id: str, chapters: Iterable[Chapter]) -> None:
        """Insert or update chapters; their articles must already be saved."""
        rows = [
            (
                c.chapter_id,
                run_id,
                c.article_id,
                c.summary_text,
                c.excerpt_text,
                c.order_index,
                c.attribution,
            )
            for c in chapters
        ]
        with self._transaction() as cur:
            cur.executemany(
                """
                INSERT INTO chapters (chapter_id, run_id, article_id, summary_text,
                    excerpt_text, order_index, attribution)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chapter_id) DO UPDATE SET
                    article_id = excluded.article_id,
                    summary_text = excluded.summary_text,
                    excerpt_text = excluded.excerpt_text,
                    order_index = excluded.order_index,
                    attribution = excluded.attribution
                """,
                rows,
            )

    def list_chapters(self, run_id: str) -> list[Chapter]:
        """Chapters of a run in ``order_index`` order, with ``article`` populated."""
        rows = self._query(
            """
            SELECT c.*, a.run_id AS a_run_id, a.interest_id, a.url, a.title, a.snippet,
                   a.source_name, a.relevance_score, a.decision
            FROM chapters c JOIN articles a ON a.article_id = c.article_id
            WHERE c.run_id = ? ORDER BY c.order_index, c.rowid
            """,
            (run_id,),
        )
        return [
            Chapter(
                chapter_id=r["chapter_id"],
                article_id=r["article_id"],
                summary_text=r["summary_text"],
                excerpt_text=r["excerpt_text"],
                order_index=r["order_index"],
                attribution=r["attribution"],
                article=_row_to_article(r),
            )
            for r in rows
        ]

    # -- papers ----------------------------------------------------------------------

    def save_paper(self, paper: Paper) -> None:
        with self._transaction() as cur:
            cur.execute(
                """
                INSERT INTO papers (paper_id, run_id, pdf_path, epub_path, generated_at,
                    archived_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(paper_id) DO UPDATE SET
                    pdf_path = excluded.pdf_path,
                    epub_path = excluded.epub_path,
                    generated_at = excluded.generated_at,
                    archived_at = excluded.archived_at
                """,
                (
                    paper.paper_id,
                    paper.run_id,
                    paper.pdf_path,
                    paper.epub_path,
                    to_iso(paper.generated_at),
                    _opt_iso(paper.archived_at),
                ),
            )

    def get_paper(self, paper_id: str) -> Paper | None:
        rows = self._query("SELECT * FROM papers WHERE paper_id = ?", (paper_id,))
        return _row_to_paper(rows[0]) if rows else None

    def list_papers(
        self,
        *,
        archived: bool | None = None,
        generated_before: datetime | None = None,
        limit: int | None = None,
    ) -> list[Paper]:
        """Papers, newest first, optionally filtered by archive state and age."""
        sql = "SELECT * FROM papers WHERE 1 = 1"
        params: list[Any] = []
        if archived is True:
            sql += " AND archived_at IS NOT NULL"
        elif archived is False:
            sql += " AND archived_at IS NULL"
        if generated_before is not None:
            sql += " AND generated_at < ?"
            params.append(to_iso(generated_before))
        sql += " ORDER BY generated_at DESC, rowid DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [_row_to_paper(r) for r in self._query(sql, params)]

    def mark_archived(self, paper_ids: Iterable[str], archived_at: datetime | None = None) -> None:
        """Record ``archived_at`` for the given papers (they are never deleted)."""
        when = to_iso(archived_at or utcnow())
        with self._transaction() as cur:
            cur.executemany(
                "UPDATE papers SET archived_at = ? WHERE paper_id = ?",
                [(when, pid) for pid in paper_ids],
            )

    def update_paper_paths(self, paper_id: str, pdf_path: str, epub_path: str | None) -> None:
        """Point a paper at new file locations (e.g. after archival moved them)."""
        with self._transaction() as cur:
            cur.execute(
                "UPDATE papers SET pdf_path = ?, epub_path = ? WHERE paper_id = ?",
                (pdf_path, epub_path, paper_id),
            )

    # -- export attempts -------------------------------------------------------------

    def record_export_attempt(self, attempt: ExportAttempt) -> int:
        """Append one delivery attempt; returns its ``attempt_id``."""
        with self._transaction() as cur:
            cur.execute(
                "INSERT INTO export_attempts (paper_id, destination_id, attempt_number, status,"
                " attempted_at, detail) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    attempt.paper_id,
                    attempt.destination_id,
                    attempt.attempt_number,
                    ExportAttemptStatus(attempt.status).value,
                    to_iso(attempt.attempted_at),
                    attempt.detail,
                ),
            )
            attempt_id = int(cur.lastrowid or 0)
        attempt.attempt_id = attempt_id
        return attempt_id

    def list_export_attempts(self, paper_id: str | None = None) -> list[ExportAttempt]:
        sql = "SELECT * FROM export_attempts"
        params: tuple[Any, ...] = ()
        if paper_id is not None:
            sql += " WHERE paper_id = ?"
            params = (paper_id,)
        sql += " ORDER BY attempt_id"
        return [
            ExportAttempt(
                attempt_id=r["attempt_id"],
                paper_id=r["paper_id"],
                destination_id=r["destination_id"],
                attempt_number=r["attempt_number"],
                status=ExportAttemptStatus(r["status"]),
                attempted_at=from_iso(r["attempted_at"]),
                detail=r["detail"],
            )
            for r in self._query(sql, params)
        ]

    # -- cost ledger -------------------------------------------------------------------

    def append_cost_entry(self, entry: CostEntry) -> int:
        """Append an AI-usage entry (the ledger is append-only); returns ``entry_id``."""
        with self._transaction() as cur:
            cur.execute(
                "INSERT INTO cost_ledger (run_id, tokens, cost_usd, recorded_at)"
                " VALUES (?, ?, ?, ?)",
                (entry.run_id, entry.tokens, entry.cost_usd, to_iso(entry.recorded_at)),
            )
            entry_id = int(cur.lastrowid or 0)
        entry.entry_id = entry_id
        return entry_id

    def list_cost_entries(self, run_id: str | None = None) -> list[CostEntry]:
        sql = "SELECT * FROM cost_ledger"
        params: tuple[Any, ...] = ()
        if run_id is not None:
            sql += " WHERE run_id = ?"
            params = (run_id,)
        sql += " ORDER BY entry_id"
        return [
            CostEntry(
                entry_id=r["entry_id"],
                run_id=r["run_id"],
                tokens=r["tokens"],
                cost_usd=r["cost_usd"],
                recorded_at=from_iso(r["recorded_at"]),
            )
            for r in self._query(sql, params)
        ]

    def sum_cost(self, run_id: str | None = None, since: datetime | None = None) -> float:
        """Total USD spent, filtered by run and/or ``recorded_at >= since``."""
        sql = "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM cost_ledger WHERE 1 = 1"
        params: list[Any] = []
        if run_id is not None:
            sql += " AND run_id = ?"
            params.append(run_id)
        if since is not None:
            sql += " AND recorded_at >= ?"
            params.append(to_iso(since))
        return float(self._query(sql, params)[0]["total"])

    # -- erasure -----------------------------------------------------------------------

    def wipe_all(self) -> None:
        """Delete every row of every table in one transaction.

        Only :class:`~local_bugle.privacy.DataErasureService` may call this (Req. §3.3).
        """
        with self._transaction() as cur:
            for table in reversed(TABLES):
                cur.execute(f"DELETE FROM {table}")  # noqa: S608 - fixed table names
            cur.execute("DELETE FROM sqlite_sequence")

    def count_rows(self, table: str) -> int:
        """Row count of one application table (diagnostics/tests)."""
        if table not in TABLES:
            raise ValueError(f"unknown table {table!r}")
        return int(self._query(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"])  # noqa: S608


# ---------------------------------------------------------------------------
# Row mappers
# ---------------------------------------------------------------------------


def _run_params(run: GenerationRun) -> tuple[Any, ...]:
    return (
        run.run_id,
        to_iso(run.started_at),
        _opt_iso(run.ended_at),
        run.status.value,
        run.trigger_type.value,
        run.abort_reason.value if run.abort_reason is not None else None,
    )


def _row_to_source(r: sqlite3.Row) -> InterestSourceConfig:
    return InterestSourceConfig(
        source_id=r["source_id"],
        source_type=SourceType(r["source_type"]),
        config=json.loads(r["config"]),
        retention_days=r["retention_days"],
    )


def _row_to_destination(r: sqlite3.Row) -> ExportDestinationConfig:
    return ExportDestinationConfig(
        destination_id=r["destination_id"],
        destination_type=DestinationType(r["destination_type"]),
        config=json.loads(r["config"]),
        per_destination_retention_days=r["per_destination_retention_days"],
    )


def _row_to_interest(r: sqlite3.Row) -> Interest:
    return Interest(
        interest_id=r["interest_id"],
        source_id=r["source_id"],
        value=r["value"],
        discovered_at=from_iso(r["discovered_at"]),
        expires_at=_opt_dt(r["expires_at"]),
    )


def _row_to_run(r: sqlite3.Row) -> GenerationRun:
    return GenerationRun(
        run_id=r["run_id"],
        status=RunStatus(r["status"]),
        started_at=from_iso(r["started_at"]),
        ended_at=_opt_dt(r["ended_at"]),
        trigger_type=TriggerType(r["trigger_type"]),
        abort_reason=AbortReason(r["abort_reason"]) if r["abort_reason"] else None,
    )


def _row_to_article(r: sqlite3.Row) -> Article:
    return Article(
        article_id=r["article_id"],
        interest_id=r["interest_id"],
        url=r["url"],
        title=r["title"],
        snippet=r["snippet"],
        source_name=r["source_name"],
        relevance_score=r["relevance_score"],
        decision=ArticleDecision(r["decision"]) if r["decision"] else None,
    )


def _row_to_paper(r: sqlite3.Row) -> Paper:
    return Paper(
        paper_id=r["paper_id"],
        run_id=r["run_id"],
        pdf_path=r["pdf_path"],
        epub_path=r["epub_path"],
        generated_at=from_iso(r["generated_at"]),
        archived_at=_opt_dt(r["archived_at"]),
    )
