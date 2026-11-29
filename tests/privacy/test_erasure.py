"""Scenario 5: single-action erasure of all user data."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from local_bugle.config import Settings
from local_bugle.models import (
    Article,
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
    SourceType,
)
from local_bugle.persistence import StateStore
from local_bugle.privacy import DataErasureService, ErasureError


def populate(store: StateStore, out: Path) -> None:
    store.save_settings(Settings())
    src = InterestSourceConfig(SourceType.FILE, {"path": "/x"})
    store.save_interest_source(src)
    store.upsert_interests([Interest(source_id=src.source_id, value="astronomy")])
    dest = ExportDestinationConfig(DestinationType.KAVITA, {})
    store.save_export_destination(dest)
    run = GenerationRun()
    store.create_run(run)
    article = Article(url="https://a", title="A")
    store.save_articles(run.run_id, [article])
    store.save_chapters(run.run_id, [Chapter.for_article(article, "s", "e", 0)])
    paper = Paper(run_id=run.run_id, pdf_path=str(out / "p.pdf"))
    store.save_paper(paper)
    store.record_export_attempt(
        ExportAttempt(paper.paper_id, dest.destination_id, 1, ExportAttemptStatus.SUCCESS)
    )
    store.append_cost_entry(CostEntry(tokens=10, cost_usd=0.01, run_id=run.run_id))


@pytest.fixture
def layout(tmp_path: Path):
    data = tmp_path / "data"
    out, arc = data / "papers", data / "archive"
    out.mkdir(parents=True)
    arc.mkdir()
    (out / "p.pdf").write_bytes(b"%PDF")
    (out / "p.epub").write_bytes(b"PK")
    (out / "nested").mkdir()
    (out / "nested" / "x.pdf").write_bytes(b"x")
    (arc / "local-bugle-archive-1.tar.gz").write_bytes(b"gz")
    db = data / "local_bugle.db"
    store = StateStore(db)
    populate(store, out)
    yield store, data, out, arc, db
    store.close()


def test_erase_all_wipes_rows_papers_and_archive(layout):
    store, data, out, arc, db = layout
    assert all(store.count_rows(t) > 0 for t in store.table_names())
    report = DataErasureService(store, out, arc, db_path=db).erase_all()
    assert report.ok
    assert all(store.count_rows(t) == 0 for t in store.table_names())
    assert report.rows_deleted["papers"] == 1
    assert list(out.iterdir()) == [] and list(arc.iterdir()) == []
    assert out.is_dir() and arc.is_dir()  # directories remain, empty
    assert db.exists()  # database file kept (its rows are gone)
    # The store is still usable after erasure.
    store.create_run(GenerationRun())


def test_symlinks_are_removed_not_followed(layout, tmp_path):
    store, data, out, arc, db = layout
    outside = tmp_path / "precious"
    outside.mkdir()
    (outside / "family.jpg").write_bytes(b"keep")
    (out / "link-to-precious").symlink_to(outside, target_is_directory=True)
    (arc / "link-file").symlink_to(outside / "family.jpg")
    DataErasureService(store, out, arc).erase_all()
    assert (outside / "family.jpg").read_bytes() == b"keep"
    assert not (out / "link-to-precious").exists() and not (out / "link-to-precious").is_symlink()
    assert not (arc / "link-file").is_symlink()


def test_symlinked_root_is_not_followed(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "keep.txt").write_text("x")
    link = tmp_path / "papers-link"
    link.symlink_to(real, target_is_directory=True)
    arc = tmp_path / "arc"
    store = StateStore()
    with pytest.raises(ErasureError, match="symlink"):
        DataErasureService(store, link, arc).erase_all()
    assert (real / "keep.txt").exists()


def test_protects_database_in_shared_data_dir(layout, tmp_path):
    store, data, out, arc, db = layout
    # output_dir == data dir that also holds the DB.
    (data / "stray.pdf").write_bytes(b"x")
    service = DataErasureService(store, data, arc, db_path=db)
    service.erase_all()
    assert db.exists()
    assert not (data / "stray.pdf").exists() and not out.exists()
    assert all(store.count_rows(t) == 0 for t in store.table_names())


def test_refuses_dangerous_roots(tmp_path, monkeypatch):
    store = StateStore()
    with pytest.raises(ErasureError):
        DataErasureService(store, "/", tmp_path / "a")
    with pytest.raises(ErasureError):
        DataErasureService(store, Path.home(), tmp_path / "a")
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    with pytest.raises(ErasureError, match="working directory"):
        DataErasureService(store, tmp_path, tmp_path / "a")
    with pytest.raises(ErasureError, match="working directory"):
        DataErasureService(store, os.curdir, tmp_path / "a")


def test_missing_directories_are_fine(tmp_path):
    store = StateStore()
    report = DataErasureService(store, tmp_path / "nope1", tmp_path / "nope2").erase_all()
    assert report.ok and report.removed_paths == []


def test_partial_failure_is_reported(layout, monkeypatch):
    store, data, out, arc, db = layout
    real_unlink = Path.unlink

    def flaky_unlink(self, missing_ok=False):
        if self.name == "p.epub":
            raise PermissionError("read-only")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    with pytest.raises(ErasureError, match="p.epub") as info:
        DataErasureService(store, out, arc).erase_all()
    report = info.value.report
    assert any("p.epub" in e for e in report.errors)
    assert all(store.count_rows(t) == 0 for t in store.table_names())
    assert list(arc.iterdir()) == []


def test_erasure_is_logged(layout):
    store, data, out, arc, db = layout
    lines = []

    class L:
        def log(self, event_type, detail, run_id=None):
            lines.append((event_type, detail))

    DataErasureService(store, out, arc, logger=L()).erase_all()
    assert lines and lines[0][0] == "DataErased"
    assert "astronomy" not in lines[0][1]  # no user data in the log line
