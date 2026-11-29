import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from local_bugle.config import Settings
from local_bugle.models import (
    PIPELINE_ORDER,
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
    PipelineStage,
    RunStatus,
    SourceType,
    TriggerType,
)
from local_bugle.persistence import TABLES, StateStore, StateStoreError

NOW = datetime(2026, 11, 28, 6, 0, tzinfo=UTC)


@pytest.fixture
def store(tmp_path):
    s = StateStore(tmp_path / "db" / "bugle.db")
    yield s
    s.close()


@pytest.fixture
def source(store):
    src = InterestSourceConfig(SourceType.RSS, {"urls": ["https://ex.com/feed"]}, 14)
    store.save_interest_source(src)
    return src


@pytest.fixture
def run(store):
    r = GenerationRun(started_at=NOW)
    store.create_run(r)
    return r


def test_exact_tables(store):
    # sqlite_* internal tables are excluded by table_names().
    assert store.table_names() == sorted(TABLES)


def test_foreign_keys_enforced(store):
    with pytest.raises(sqlite3.IntegrityError):
        store.upsert_interests([Interest(source_id="nope", value="x")])


def test_settings_round_trip(store, tmp_path):
    assert store.load_settings() is None
    s = Settings(
        generation_interval="weekly",
        generation_timeout_minutes=45,
        paper_retention_days=10,
        data_dir=tmp_path,
        budget={"per_run_usd": 1.5, "per_period_usd": 20, "period_days": 7},
        llm={"backend": "openai_compatible", "model": "local", "base_url": "http://llm"},
        ntfy={"enabled": True, "topic": "bugle"},
    )
    store.save_settings(s)
    assert store.load_settings() == s
    s2 = s.model_copy(update={"paper_retention_days": 2})
    store.save_settings(s2)
    assert store.load_settings().paper_retention_days == 2
    assert store.count_rows("settings") == 1


def test_interest_source_crud(store, source):
    assert store.get_interest_source(source.source_id) == source
    source.retention_days = 3
    store.save_interest_source(source)
    other = InterestSourceConfig(SourceType.FILE, {"path": "/topics.txt"})
    store.save_interest_source(other)
    assert store.list_interest_sources() == [source, other]
    assert store.delete_interest_source(other.source_id)
    assert not store.delete_interest_source(other.source_id)
    assert store.get_interest_source(other.source_id) is None


def test_export_destination_crud(store):
    d = ExportDestinationConfig(DestinationType.KAVITA, {"url": "http://kavita"}, 30)
    e = ExportDestinationConfig(DestinationType.EMAIL, {"to": "me@example.com"})
    store.save_export_destination(d)
    store.save_export_destination(e)
    assert store.get_export_destination(d.destination_id) == d
    assert store.list_export_destinations() == [d, e]
    e.config["to"] = "you@example.com"
    store.save_export_destination(e)
    assert store.get_export_destination(e.destination_id).config["to"] == "you@example.com"
    assert store.delete_export_destination(d.destination_id)
    assert store.list_export_destinations() == [e]


def test_interests_upsert_list_delete(store, source):
    a = Interest(
        source_id=source.source_id,
        value="Dune",
        discovered_at=NOW,
        expires_at=NOW + timedelta(days=1),
    )
    b = Interest(source_id=source.source_id, value="Rust", discovered_at=NOW, expires_at=None)
    stored = store.upsert_interests([a, b])
    assert stored == [a, b]
    assert store.list_interests() == [a, b]

    # Re-seeing "Dune" under a new id refreshes expiry but keeps the original row.
    again = Interest(
        source_id=source.source_id,
        value="Dune",
        discovered_at=NOW + timedelta(hours=5),
        expires_at=NOW + timedelta(days=9),
    )
    [merged] = store.upsert_interests([again])
    assert merged.interest_id == a.interest_id
    assert merged.discovered_at == NOW
    assert merged.expires_at == NOW + timedelta(days=9)
    assert len(store.list_interests()) == 2

    active = store.list_interests(active_at=NOW + timedelta(days=10))
    assert [i.value for i in active] == ["Rust"]
    assert store.list_interests(source_id="other") == []

    assert store.delete_interests([a.interest_id, "missing"]) == 1
    assert store.delete_interests([]) == 0
    assert [i.value for i in store.list_interests()] == ["Rust"]

    # Deleting the source cascades to its interests.
    store.delete_interest_source(source.source_id)
    assert store.list_interests() == []


def test_runs(store, run):
    assert store.get_run(run.run_id) == run
    run.advance(PipelineStage.POLL)
    store.save_run_state(run)
    assert store.get_run(run.run_id).status is RunStatus.POLLING

    run.abort(AbortReason.TIMEOUT, NOW + timedelta(hours=1))
    store.save_run_state(run)
    loaded = store.get_run(run.run_id)
    assert loaded == run
    assert loaded.abort_reason is AbortReason.TIMEOUT

    later = GenerationRun(started_at=NOW + timedelta(days=1), trigger_type=TriggerType.MANUAL)
    store.create_run(later)
    assert [r.run_id for r in store.list_runs()] == [later.run_id, run.run_id]
    assert [r.run_id for r in store.list_runs(limit=1)] == [later.run_id]
    assert store.get_run("missing") is None

    with pytest.raises(StateStoreError):
        store.save_run_state(GenerationRun())


def test_mark_incomplete_runs_failed(store):
    done = GenerationRun(started_at=NOW)
    for stage in PIPELINE_ORDER:
        done.advance(stage)
    done.succeed(NOW)
    crashed = GenerationRun(started_at=NOW)
    crashed.advance(PipelineStage.POLL)
    idle = GenerationRun(started_at=NOW)
    for r in (done, crashed, idle):
        store.create_run(r)
    when = NOW + timedelta(hours=2)
    failed = store.mark_incomplete_runs_failed(when)
    assert set(failed) == {crashed.run_id, idle.run_id}
    c = store.get_run(crashed.run_id)
    assert c.status is RunStatus.FAILED
    assert c.abort_reason is AbortReason.CRASH_RECOVERY
    assert c.ended_at == when
    assert store.get_run(done.run_id).status is RunStatus.SUCCEEDED
    assert store.mark_incomplete_runs_failed() == []


def test_articles_and_chapters(store, source, run):
    [interest] = store.upsert_interests([Interest(source_id=source.source_id, value="Dune")])
    a1 = Article(
        url="https://ex.com/1",
        title="One",
        snippet="s",
        interest_id=interest.interest_id,
        source_name="Ex",
    )
    a2 = Article(url="https://ex.com/2", title="Two", interest_id=interest.interest_id)
    store.save_articles(run.run_id, [a1, a2])
    a1.relevance_score, a1.decision = 0.9, ArticleDecision.INCLUDED
    a2.relevance_score, a2.decision = 0.1, ArticleDecision.EXCLUDED
    store.save_articles(run.run_id, [a1, a2])
    assert store.list_articles(run.run_id) == [a1, a2]

    c2 = Chapter.for_article(a1, "sum b", "ex b", order_index=1)
    c1 = Chapter(
        article_id=a1.article_id,
        summary_text="sum a",
        excerpt_text="ex a",
        order_index=0,
        attribution="Ex",
    )
    store.save_chapters(run.run_id, [c2, c1])
    chapters = store.list_chapters(run.run_id)
    assert [c.chapter_id for c in chapters] == [c1.chapter_id, c2.chapter_id]
    assert chapters[1].attribution == c2.attribution
    assert chapters[0].article == a1

    # An interest expiring later must not destroy article history.
    store.delete_interests([interest.interest_id])
    assert all(a.interest_id is None for a in store.list_articles(run.run_id))


def test_chapter_requires_saved_article(store, run):
    with pytest.raises(sqlite3.IntegrityError):
        store.save_chapters(run.run_id, [Chapter("missing", "s", "e", 0)])


def test_papers(store, run):
    old = Paper(
        run_id=run.run_id,
        pdf_path="/p/old.pdf",
        epub_path="/p/old.epub",
        generated_at=NOW - timedelta(days=40),
    )
    new = Paper(run_id=run.run_id, pdf_path="/p/new.pdf", generated_at=NOW)
    store.save_paper(old)
    store.save_paper(new)
    assert store.get_paper(old.paper_id) == old
    assert store.list_papers() == [new, old]
    assert store.list_papers(generated_before=NOW - timedelta(days=30)) == [old]
    assert store.list_papers(limit=1) == [new]

    store.mark_archived([old.paper_id], NOW)
    assert store.get_paper(old.paper_id).archived_at == NOW
    assert store.list_papers(archived=True) == [store.get_paper(old.paper_id)]
    assert store.list_papers(archived=False) == [new]

    store.update_paper_paths(old.paper_id, "/archive/old.pdf", None)
    moved = store.get_paper(old.paper_id)
    assert (moved.pdf_path, moved.epub_path) == ("/archive/old.pdf", None)
    assert store.get_paper("missing") is None


def test_export_attempts(store, run):
    paper = Paper(run_id=run.run_id, pdf_path="/p.pdf")
    store.save_paper(paper)
    dest = ExportDestinationConfig(DestinationType.EMAIL)
    store.save_export_destination(dest)
    first = ExportAttempt(
        paper.paper_id,
        dest.destination_id,
        1,
        ExportAttemptStatus.FAILURE,
        attempted_at=NOW,
        detail="smtp timeout",
    )
    second = ExportAttempt(
        paper.paper_id, dest.destination_id, 2, ExportAttemptStatus.SUCCESS, attempted_at=NOW
    )
    id1 = store.record_export_attempt(first)
    id2 = store.record_export_attempt(second)
    assert id2 > id1 and first.attempt_id == id1
    assert store.list_export_attempts(paper.paper_id) == [first, second]
    assert store.list_export_attempts() == [first, second]
    # Removing the destination keeps attempt history with a NULL destination.
    store.delete_export_destination(dest.destination_id)
    assert all(a.destination_id is None for a in store.list_export_attempts())


def test_cost_ledger(store, run):
    other = GenerationRun(started_at=NOW)
    store.create_run(other)
    store.append_cost_entry(CostEntry(100, 0.25, run.run_id, NOW - timedelta(days=10)))
    store.append_cost_entry(CostEntry(50, 0.10, run.run_id, NOW))
    eid = store.append_cost_entry(CostEntry(10, 0.05, other.run_id, NOW + timedelta(seconds=1)))
    assert eid == 3
    assert store.sum_cost() == pytest.approx(0.40)
    assert store.sum_cost(run_id=run.run_id) == pytest.approx(0.35)
    assert store.sum_cost(since=NOW) == pytest.approx(0.15)
    assert store.sum_cost(run_id=run.run_id, since=NOW) == pytest.approx(0.10)
    assert store.sum_cost(run_id="missing") == 0.0
    entries = store.list_cost_entries(run.run_id)
    assert [e.tokens for e in entries] == [100, 50]
    assert len(store.list_cost_entries()) == 3


def test_wipe_all(store, source, run, tmp_path):
    store.save_settings(Settings(data_dir=tmp_path))
    store.save_export_destination(ExportDestinationConfig(DestinationType.KAVITA))
    [i] = store.upsert_interests([Interest(source_id=source.source_id, value="x")])
    a = Article(url="u", title="t", interest_id=i.interest_id)
    store.save_articles(run.run_id, [a])
    store.save_chapters(run.run_id, [Chapter.for_article(a, "s", "e", 0)])
    p = Paper(run_id=run.run_id, pdf_path="p.pdf")
    store.save_paper(p)
    store.record_export_attempt(ExportAttempt(p.paper_id, None, 1, ExportAttemptStatus.SUCCESS))
    store.append_cost_entry(CostEntry(1, 0.01, run.run_id))
    assert all(store.count_rows(t) > 0 for t in TABLES)

    store.wipe_all()
    assert all(store.count_rows(t) == 0 for t in TABLES)
    assert store.load_settings() is None
    # AUTOINCREMENT counters are reset too.
    assert store.append_cost_entry(CostEntry(1, 0.01)) == 1


def test_count_rows_rejects_unknown_table(store):
    with pytest.raises(ValueError):
        store.count_rows("sqlite_master")


def test_persists_across_reopen(tmp_path):
    path = tmp_path / "bugle.db"
    with StateStore(path) as s:
        r = GenerationRun(started_at=NOW)
        s.create_run(r)
    with StateStore(path) as s:
        assert s.get_run(r.run_id) == r


def test_in_memory_store():
    with StateStore() as s:
        assert set(s.table_names()) >= set(TABLES)
