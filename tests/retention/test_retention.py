from __future__ import annotations

import json
import tarfile
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar

import pytest

from local_bugle.export import ExportDestination
from local_bugle.models import DeliveryResult, DestinationType, GenerationRun, Paper
from local_bugle.persistence import StateStore
from local_bugle.retention import (
    ArchiveError,
    PaperRetentionManager,
    PerDestinationRetentionManager,
)

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


@pytest.fixture
def store():
    s = StateStore(":memory:")
    yield s
    s.close()


@pytest.fixture
def dirs(tmp_path: Path):
    out, arc = tmp_path / "papers", tmp_path / "archive"
    out.mkdir()
    return out, arc


def make_paper(store, out: Path, age_days: float, name: str, epub: bool = True) -> Paper:
    run = GenerationRun()
    store.create_run(run)
    pdf = out / f"{name}.pdf"
    pdf.write_bytes(b"%PDF " + name.encode())
    ep = None
    if epub:
        ep = out / f"{name}.epub"
        ep.write_bytes(b"PK " + name.encode())
    paper = Paper(
        run_id=run.run_id,
        pdf_path=str(pdf),
        epub_path=str(ep) if ep else None,
        generated_at=NOW - timedelta(days=age_days),
    )
    store.save_paper(paper)
    return paper


def test_archives_expired_papers_into_one_batch(store, dirs):
    out, arc = dirs
    old1 = make_paper(store, out, 40, "old1")
    old2 = make_paper(store, out, 31, "old2", epub=False)
    fresh = make_paper(store, out, 3, "fresh")
    unrelated = out / "notes.txt"  # not a paper: must never be touched
    unrelated.write_text("keep me")

    manager = PaperRetentionManager(store, 30, arc, out)
    result = manager.archive_expired(NOW)

    assert result is not None
    assert sorted(result.paper_ids) == sorted([old1.paper_id, old2.paper_id])
    archives = list(arc.iterdir())
    assert archives == [result.archive_path] and result.archive_path.name.endswith(".tar.gz")
    with tarfile.open(result.archive_path) as tar:
        names = set(tar.getnames())
        assert {
            f"{old1.paper_id}/old1.pdf",
            f"{old1.paper_id}/old1.epub",
            f"{old2.paper_id}/old2.pdf",
            "manifest.json",
        } == names
        assert tar.extractfile(f"{old1.paper_id}/old1.pdf").read() == b"%PDF old1"
        manifest = json.loads(tar.extractfile("manifest.json").read())
        assert len(manifest["papers"]) == 2

    # Originals of archived papers removed; everything else intact.
    assert not (out / "old1.pdf").exists() and not (out / "old1.epub").exists()
    assert not (out / "old2.pdf").exists()
    assert (out / "fresh.pdf").exists() and (out / "fresh.epub").exists()
    assert unrelated.read_text() == "keep me"

    # Rows are kept (archived, never deleted) and point into the archive.
    assert store.count_rows("papers") == 3
    archived = store.get_paper(old1.paper_id)
    assert archived.archived_at == NOW
    assert archived.pdf_path == f"{result.archive_path}#{old1.paper_id}/old1.pdf"
    assert store.get_paper(fresh.paper_id).archived_at is None

    # Idempotent: nothing more to do.
    assert manager.archive_expired(NOW) is None


def test_nothing_expired_creates_nothing(store, dirs):
    out, arc = dirs
    make_paper(store, out, 1, "new")
    assert PaperRetentionManager(store, 30, arc, out).archive_expired(NOW) is None
    assert not arc.exists()


def test_zip_format(store, dirs):
    out, arc = dirs
    old = make_paper(store, out, 90, "old")
    result = PaperRetentionManager(store, 30, arc, out, archive_format="zip").archive_expired(NOW)
    with zipfile.ZipFile(result.archive_path) as zf:
        assert f"{old.paper_id}/old.pdf" in zf.namelist()
        assert zf.getinfo(f"{old.paper_id}/old.pdf").compress_type == zipfile.ZIP_DEFLATED


def test_archive_failure_keeps_originals_and_rows_unarchived(store, dirs, monkeypatch):
    out, arc = dirs
    old = make_paper(store, out, 60, "old")

    def broken_add(self, *a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(tarfile.TarFile, "add", broken_add)
    with pytest.raises(ArchiveError, match="disk full"):
        PaperRetentionManager(store, 30, arc, out).archive_expired(NOW)
    assert (out / "old.pdf").exists() and (out / "old.epub").exists()
    assert store.get_paper(old.paper_id).archived_at is None
    assert list(arc.iterdir()) == []  # temp archive cleaned up


def test_missing_files_are_reported_and_paper_still_marked(store, dirs):
    out, arc = dirs
    old = make_paper(store, out, 60, "old")
    (out / "old.epub").unlink()
    result = PaperRetentionManager(store, 30, arc, out).archive_expired(NOW)
    assert result.missing_files == [str(out / "old.epub")]
    assert store.get_paper(old.paper_id).is_archived


def test_files_outside_output_dir_are_archived_but_not_deleted(store, dirs, tmp_path):
    out, arc = dirs
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    old = make_paper(store, elsewhere, 60, "foreign")
    result = PaperRetentionManager(store, 30, arc, out).archive_expired(NOW)
    assert f"{old.paper_id}/foreign.pdf" in result.archived_files
    assert (elsewhere / "foreign.pdf").exists()
    assert result.removed_files == []


def test_invalid_config(store, tmp_path):
    with pytest.raises(ValueError):
        PaperRetentionManager(store, -1, tmp_path)
    with pytest.raises(ValueError):
        PaperRetentionManager(store, 1, tmp_path, archive_format="rar")


# ---------------------------------------------------------------------------
# Per-destination retention (independent of archival)
# ---------------------------------------------------------------------------


class PrunableDestination(ExportDestination):
    destination_type: ClassVar[DestinationType] = DestinationType.KAVITA
    supports_pruning: ClassVar[bool] = True

    def __init__(self, destination_id, retention_days, fail=False):
        super().__init__(destination_id, retention_days)
        self.cutoffs: list[datetime] = []
        self.fail = fail

    def deliver(self, paper) -> DeliveryResult:  # pragma: no cover - unused
        return self.ok()

    def prune(self, older_than):
        if self.fail:
            raise RuntimeError("kavita down")
        self.cutoffs.append(older_than)
        return 2


def test_prune_uses_each_destinations_own_period():
    kavita = PrunableDestination("kavita", 14)
    calibre = PrunableDestination("calibre", 60)
    manager = PerDestinationRetentionManager()
    assert manager.prune(kavita, NOW) == 2
    assert manager.prune(calibre, NOW) == 2
    assert kavita.cutoffs == [NOW - timedelta(days=14)]
    assert calibre.cutoffs == [NOW - timedelta(days=60)]


def test_prune_skips_destinations_without_retention():
    email = PrunableDestination("email", None)
    assert PerDestinationRetentionManager().prune(email, NOW) == 0
    assert email.cutoffs == []


def test_prune_all_isolates_failures():
    good = PrunableDestination("good", 7)
    bad = PrunableDestination("bad", 7, fail=True)
    none = PrunableDestination("none", None)
    outcome = PerDestinationRetentionManager().prune_all([bad, good, none], NOW)
    assert outcome == {"bad": None, "good": 2, "none": 0}


def test_prune_does_not_touch_local_papers_or_archive(store, dirs):
    """Destination pruning and paper archival are independent."""
    out, arc = dirs
    paper = make_paper(store, out, 100, "ancient")
    dest = PrunableDestination("kavita", 1)
    PerDestinationRetentionManager().prune(dest, NOW)
    assert (out / "ancient.pdf").exists()
    assert store.get_paper(paper.paper_id).archived_at is None
    assert not arc.exists()
