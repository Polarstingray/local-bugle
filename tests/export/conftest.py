from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from local_bugle.models import GenerationRun, Paper
from local_bugle.persistence import StateStore

WHEN = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)


class RecordingBus:
    def __init__(self):
        self.events = []

    def publish(self, event):
        self.events.append(event)


@pytest.fixture
def bus():
    return RecordingBus()


@pytest.fixture
def store():
    s = StateStore(":memory:")
    yield s
    s.close()


@pytest.fixture
def paper_files(tmp_path: Path) -> tuple[Path, Path]:
    out = tmp_path / "papers"
    out.mkdir()
    pdf = out / "local-bugle-2026-11-29-run1-abcdef.pdf"
    epub = out / "local-bugle-2026-11-29-run1-abcdef.epub"
    pdf.write_bytes(b"%PDF-1.4 fake paper\n")
    epub.write_bytes(b"PK fake epub")
    return pdf, epub


@pytest.fixture
def paper(paper_files, store) -> Paper:
    run = GenerationRun()
    store.create_run(run)
    pdf, epub = paper_files
    p = Paper(run_id=run.run_id, pdf_path=str(pdf), epub_path=str(epub), generated_at=WHEN)
    store.save_paper(p)
    return p
