from __future__ import annotations

import html
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from local_bugle.assembly import (
    IPAD_PORTRAIT,
    PHONE_PORTRAIT,
    AssemblyError,
    LayoutProfile,
    PaperAssembler,
)
from local_bugle.assembly.assembler import chapter_headline, chapter_source_url, format_issue_line
from local_bugle.models import Article, Chapter

WHEN = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)


def make_chapters(n: int = 3) -> list[Chapter]:
    chapters = []
    for i in range(n):
        article = Article(
            url=f"https://news.example/story-{i}?a=1&b=2",
            title=f"Headline <{i}> & more",
            source_name="Example Gazette",
        )
        chapters.append(
            Chapter.for_article(
                article,
                summary_text=f"First paragraph of story {i}. " * 20
                + "\n\n"
                + f"Second paragraph {i}. " * 15,
                excerpt_text=f'"Quoted line {i}" said someone.',
                order_index=n - i,  # reversed on purpose: assembler must sort
            )
        )
    return chapters


def test_default_layout_is_ipad_portrait():
    assert IPAD_PORTRAIT.page_size == (768.0, 1024.0)
    assert IPAD_PORTRAIT.page_height > IPAD_PORTRAIT.page_width
    assert IPAD_PORTRAIT.columns >= 2
    assert PaperAssembler().layout is IPAD_PORTRAIT


def test_layout_validation():
    with pytest.raises(ValueError):
        LayoutProfile(columns=0)
    with pytest.raises(ValueError):
        LayoutProfile(page_width=-1)
    with pytest.raises(ValueError):
        LayoutProfile(margin_left=400, margin_right=400)
    narrow = IPAD_PORTRAIT.with_overrides(columns=3)
    assert narrow.columns == 3 and narrow.column_width < IPAD_PORTRAIT.column_width
    assert IPAD_PORTRAIT.column_x(1) > IPAD_PORTRAIT.column_x(0) + IPAD_PORTRAIT.column_width


def test_assemble_writes_pdf_and_epub(tmp_path: Path):
    paper = PaperAssembler(output_dir=tmp_path).assemble(
        make_chapters(), "run-abc", generated_at=WHEN, issue_number=7
    )
    pdf, epub = Path(paper.pdf_path), Path(paper.epub_path)
    assert paper.run_id == "run-abc"
    assert paper.generated_at == WHEN
    assert pdf.parent == tmp_path.resolve() and epub.parent == tmp_path.resolve()
    assert pdf.read_bytes().startswith(b"%PDF")
    assert pdf.name.startswith("local-bugle-2026-11-29-run-abc")
    # No temp leftovers.
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([pdf.name, epub.name])


def test_pdf_has_ipad_page_size_and_text(tmp_path: Path):
    paper = PaperAssembler(output_dir=tmp_path).assemble(make_chapters(), "r1", generated_at=WHEN)
    data = Path(paper.pdf_path).read_bytes()
    assert b"/MediaBox [ 0 0 768 1024 ]" in data
    assert b"The Local Bugle" in data  # document title metadata


def test_epub_structure(tmp_path: Path):
    chapters = make_chapters(3)
    paper = PaperAssembler(output_dir=tmp_path).assemble(chapters, "r1", generated_at=WHEN)
    with zipfile.ZipFile(paper.epub_path) as zf:
        assert zf.testzip() is None
        infos = zf.infolist()
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED
        assert infos[0].extra == b""
        assert zf.read("mimetype") == b"application/epub+zip"
        names = zf.namelist()
        for required in (
            "META-INF/container.xml",
            "OEBPS/content.opf",
            "OEBPS/nav.xhtml",
            "OEBPS/style.css",
            "OEBPS/masthead.xhtml",
        ):
            assert required in names
        chapter_files = sorted(n for n in names if n.startswith("OEBPS/chapter-"))
        assert len(chapter_files) == 3

        # Every XML document must parse.
        for name in names:
            if name.endswith((".xml", ".opf", ".xhtml")):
                ET.fromstring(zf.read(name))

        container = ET.fromstring(zf.read("META-INF/container.xml"))
        rootfile = container.find(".//{urn:oasis:names:tc:opendocument:xmlns:container}rootfile")
        assert rootfile.get("full-path") == "OEBPS/content.opf"

        opf = ET.fromstring(zf.read("OEBPS/content.opf"))
        ns = {"opf": "http://www.idpf.org/2007/opf", "dc": "http://purl.org/dc/elements/1.1/"}
        assert opf.get("version") == "3.0"
        assert opf.find(".//dc:title", ns).text.startswith("The Local Bugle")
        assert opf.find(".//dc:identifier", ns).text.startswith("urn:uuid:")
        modified = opf.find(".//opf:meta[@property='dcterms:modified']", ns)
        assert modified.text == "2026-11-29T06:00:00Z"
        spine = [i.get("idref") for i in opf.findall(".//opf:itemref", ns)]
        assert spine == ["masthead", "ch001", "ch002", "ch003"]
        nav_items = opf.findall(".//opf:item[@properties='nav']", ns)
        assert len(nav_items) == 1

        nav = zf.read("OEBPS/nav.xhtml").decode()
        ordered = sorted(chapters, key=lambda c: c.order_index)
        for c in ordered:
            assert html.escape(chapter_headline(c, 0)) in nav
        # Order follows order_index (story 2 has the lowest order_index).
        assert nav.index("Headline &lt;2&gt;") < nav.index("Headline &lt;0&gt;")

        first = zf.read("OEBPS/chapter-001.xhtml").decode()
        assert "<blockquote" in first
        assert "Quoted line 2" in first
        assert 'href="https://news.example/story-2?a=1&amp;b=2"' in first
        assert "Example Gazette" in first


def test_empty_paper_still_assembles(tmp_path: Path):
    paper = PaperAssembler(output_dir=tmp_path).assemble([], "r-empty", generated_at=WHEN)
    assert Path(paper.pdf_path).read_bytes().startswith(b"%PDF")
    with zipfile.ZipFile(paper.epub_path) as zf:
        assert not [n for n in zf.namelist() if "chapter-" in n]
        assert "No stories" in zf.read("OEBPS/masthead.xhtml").decode()


def test_chapter_without_article_uses_fallbacks(tmp_path: Path):
    chapter = Chapter(
        article_id="x",
        summary_text="Summary.",
        excerpt_text="",
        order_index=0,
        attribution="Wire — https://wire.example/a",
    )
    assert chapter_headline(chapter, 4) == "Story 4"
    assert chapter_source_url(chapter) == "https://wire.example/a"
    paper = PaperAssembler(output_dir=tmp_path).assemble([chapter], "r", generated_at=WHEN)
    with zipfile.ZipFile(paper.epub_path) as zf:
        page = zf.read("OEBPS/chapter-001.xhtml").decode()
    assert "Story 1" in page and "<blockquote" not in page
    assert '<a href="https://wire.example/a">' in page


def test_output_dir_is_confined(tmp_path: Path):
    root = tmp_path / "papers"
    assembler = PaperAssembler(output_dir=root)
    with pytest.raises(AssemblyError):
        assembler.assemble(make_chapters(1), "r", output_dir=tmp_path / "elsewhere")
    # A subdirectory of the configured root is allowed.
    paper = assembler.assemble(make_chapters(1), "r", output_dir=root / "sub")
    assert Path(paper.pdf_path).parent == (root / "sub").resolve()
    assert not (tmp_path / "elsewhere").exists() or not any((tmp_path / "elsewhere").iterdir())


def test_run_id_is_sanitised_in_filenames(tmp_path: Path):
    paper = PaperAssembler(output_dir=tmp_path).assemble(
        make_chapters(1), "../../etc/passwd", generated_at=WHEN
    )
    assert Path(paper.pdf_path).parent == tmp_path.resolve()
    assert "/" not in Path(paper.pdf_path).name.replace(".pdf", "")


def test_no_output_dir_configured():
    with pytest.raises(AssemblyError):
        PaperAssembler().assemble([], "r")


def test_assemble_without_epub_and_phone_layout(tmp_path: Path):
    paper = PaperAssembler(PHONE_PORTRAIT, tmp_path, write_epub=False).assemble(
        make_chapters(2), "r", generated_at=WHEN
    )
    assert paper.epub_path is None
    assert b"/MediaBox [ 0 0 390 844 ]" in Path(paper.pdf_path).read_bytes()


def test_render_failure_leaves_no_files(tmp_path: Path, monkeypatch):
    assembler = PaperAssembler(output_dir=tmp_path)

    def boom(*a, **k):
        raise RuntimeError("epub writer broke")

    monkeypatch.setattr(assembler, "_render_epub", boom)
    with pytest.raises(AssemblyError):
        assembler.assemble(make_chapters(1), "r", generated_at=WHEN)
    assert list(tmp_path.iterdir()) == []


def test_issue_line():
    assert format_issue_line(WHEN) == "Sunday, November 29, 2026"
    assert format_issue_line(WHEN, 3) == "Sunday, November 29, 2026 · No. 3"
