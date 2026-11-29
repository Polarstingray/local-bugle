"""PaperAssembler: lays a run's chapters out as a newspaper-styled PDF and EPUB 3.

* **PDF**: built with reportlab's platypus engine. The first page has the
  masthead ("The Local Bugle"), a date/issue line and rules. Below it, and on
  every later page, the body flows through the :class:`LayoutProfile`'s column
  grid. Each chapter has a headline, a source byline, the AI summary paragraphs,
  an indented verbatim excerpt as a blockquote, and an attribution line that
  links the source URL (SRS-BU-EVT-02).
* **EPUB 3**: written by hand with :mod:`zipfile` (no extra dependency). The
  ``mimetype`` entry comes first and is stored uncompressed, then come
  ``META-INF/container.xml``, ``OEBPS/content.opf``, ``OEBPS/nav.xhtml``, a
  masthead page, one XHTML file per chapter and ``OEBPS/style.css``.

The assembler writes only inside the output directory it was given. File names
come from the date and a sanitised run id. Each file is written to a temporary
name in that directory and then moved into place, so a crash never leaves a
half-written paper under the final name.
"""

from __future__ import annotations

import html
import logging
import os
import re
import sys
import tempfile
import types
import uuid
import zipfile
from collections.abc import Iterable, Sequence
from datetime import datetime, tzinfo
from pathlib import Path
from xml.sax.saxutils import escape as _xml_escape

from local_bugle.assembly.layout import IPAD_PORTRAIT, LayoutProfile
from local_bugle.models import Chapter, Paper, ensure_utc, new_id, utcnow

__all__ = [
    "MASTHEAD_TITLE",
    "AssemblyError",
    "PaperAssembler",
    "chapter_headline",
    "chapter_source_url",
    "format_issue_line",
]

log = logging.getLogger(__name__)

MASTHEAD_TITLE = "The Local Bugle"
TAGLINE = "All the news that fits your interests"
EMPTY_NOTICE = "No stories made the cut for this edition."

_SAFE = re.compile(r"[^A-Za-z0-9_-]+")
_URL = re.compile(r"https?://\S+")


class AssemblyError(RuntimeError):
    """The paper could not be assembled (bad output path, rendering failure)."""


def _isolate_reportlab() -> None:
    """Stop reportlab from reading and executing files in the user's home directory.

    On first import, reportlab tries ``import reportlab_mods`` and
    ``from reportlab_settings import *``. If those fail it reads
    ``~/.reportlab_mods`` and ``~/.reportlab_settings`` and executes them as
    Python, which would use an unconfigured host file (SRS-BU-UBR-01/02).
    Registering empty stand-in modules before the first import skips both probes.
    """
    for name in ("reportlab_mods", "reportlab_settings"):
        sys.modules.setdefault(name, types.ModuleType(name))


# ---------------------------------------------------------------------------
# Shared text helpers
# ---------------------------------------------------------------------------


def chapter_headline(chapter: Chapter, position: int) -> str:
    """The chapter's headline: the article title, or a numbered fallback."""
    if chapter.article is not None and chapter.article.title.strip():
        return " ".join(chapter.article.title.split())
    return f"Story {position}"


def chapter_source_url(chapter: Chapter) -> str | None:
    """The article URL (from the article, else the first URL in the attribution)."""
    if chapter.article is not None and chapter.article.url:
        return chapter.article.url
    match = _URL.search(chapter.attribution or "")
    return match.group(0) if match else None


def _byline(chapter: Chapter) -> str:
    if chapter.article is not None and chapter.article.source_name:
        return chapter.article.source_name
    return ""


def _attribution(chapter: Chapter) -> str:
    if chapter.attribution:
        return chapter.attribution
    url = chapter_source_url(chapter)
    source = _byline(chapter)
    if source and url:
        return f"{source} — {url}"
    return source or url or ""


def _paragraphs(text: str) -> list[str]:
    """Split a summary into paragraphs on blank lines; collapse inner whitespace."""
    parts = re.split(r"\n\s*\n", text.strip()) if text and text.strip() else []
    return [" ".join(p.split()) for p in parts if p.strip()]


def format_issue_line(when: datetime, issue_number: int | None = None) -> str:
    """e.g. ``"Sunday, November 29, 2026 · No. 12"`` (number optional)."""
    date_text = f"{when:%A, %B} {when.day}, {when.year}"
    return f"{date_text} · No. {issue_number}" if issue_number is not None else date_text


def _safe_component(value: str, limit: int = 12) -> str:
    cleaned = _SAFE.sub("", value)[:limit]
    return cleaned or "run"


# ---------------------------------------------------------------------------
# Assembler
# ---------------------------------------------------------------------------


class PaperAssembler:
    """Produce a :class:`Paper` (PDF and EPUB files) from composed chapters."""

    def __init__(
        self,
        layout: LayoutProfile = IPAD_PORTRAIT,
        output_dir: str | os.PathLike[str] | None = None,
        *,
        display_tz: tzinfo | None = None,
        write_epub: bool = True,
    ) -> None:
        self.layout = layout
        self.output_dir = Path(output_dir) if output_dir is not None else None
        self.display_tz = display_tz
        self.write_epub = write_epub

    # -- public -------------------------------------------------------------------

    def assemble(
        self,
        chapters: Iterable[Chapter],
        run_id: str,
        output_dir: str | os.PathLike[str] | None = None,
        *,
        generated_at: datetime | None = None,
        issue_number: int | None = None,
    ) -> Paper:
        """Render ``chapters`` (sorted by ``order_index``) into ``output_dir``.

        If the assembler was built with an ``output_dir``, a ``output_dir``
        passed here must be that directory or lie inside it.
        """
        target = self._resolve_output_dir(output_dir)
        ordered = sorted(chapters, key=lambda c: c.order_index)
        when = ensure_utc(generated_at) if generated_at is not None else utcnow()
        shown = when.astimezone(self.display_tz) if self.display_tz is not None else when
        paper_id = new_id()
        stem = f"local-bugle-{shown:%Y-%m-%d}-{_safe_component(run_id)}-{paper_id[:6]}"
        issue_line = format_issue_line(shown, issue_number)

        pdf_path = self._contained(target, f"{stem}.pdf")
        self._atomic_write(pdf_path, lambda p: self._render_pdf(p, ordered, issue_line))
        epub_path: Path | None = None
        if self.write_epub:
            epub_path = self._contained(target, f"{stem}.epub")
            try:
                self._atomic_write(
                    epub_path,
                    lambda p: self._render_epub(p, ordered, issue_line, paper_id, when),
                )
            except Exception:
                pdf_path.unlink(missing_ok=True)
                raise
        log.info("assembled paper %s with %d chapters into %s", paper_id, len(ordered), target)
        return Paper(
            run_id=run_id,
            pdf_path=str(pdf_path),
            epub_path=str(epub_path) if epub_path is not None else None,
            generated_at=when,
            paper_id=paper_id,
        )

    # -- paths --------------------------------------------------------------------

    def _resolve_output_dir(self, output_dir: str | os.PathLike[str] | None) -> Path:
        if output_dir is None and self.output_dir is None:
            raise AssemblyError("no output directory configured")
        target = Path(output_dir) if output_dir is not None else self.output_dir
        assert target is not None
        target.mkdir(parents=True, exist_ok=True)
        resolved = target.resolve()
        if self.output_dir is not None:
            root = self.output_dir.resolve()
            if resolved != root and root not in resolved.parents:
                raise AssemblyError(f"{target} is outside the configured output directory")
        return resolved

    @staticmethod
    def _contained(directory: Path, filename: str) -> Path:
        path = (directory / filename).resolve()
        if path.parent != directory:
            raise AssemblyError(f"refusing to write {filename!r} outside {directory}")
        return path

    @staticmethod
    def _atomic_write(path: Path, render) -> None:  # type: ignore[no-untyped-def]
        fd, tmp = tempfile.mkstemp(prefix=".partial-", suffix=path.suffix, dir=path.parent)
        os.close(fd)
        tmp_path = Path(tmp)
        try:
            render(tmp_path)
            # mkstemp creates 0600 files; papers are meant to be readable by the
            # user's reader services (Kavita, the API), so use ordinary 0644.
            tmp_path.chmod(0o644)
            os.replace(tmp_path, path)
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            if isinstance(exc, AssemblyError):
                raise
            raise AssemblyError(f"failed to write {path.name}: {exc}") from exc

    # -- PDF ----------------------------------------------------------------------

    def _render_pdf(self, path: Path, chapters: Sequence[Chapter], issue_line: str) -> None:
        _isolate_reportlab()
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.platypus import (
            BaseDocTemplate,
            CondPageBreak,
            Frame,
            KeepTogether,
            PageTemplate,
            Paragraph,
            Spacer,
        )
        from reportlab.platypus.flowables import HRFlowable

        lay = self.layout

        def frames(top_offset: float, prefix: str) -> list[Frame]:
            height = lay.body_height - top_offset
            return [
                Frame(
                    lay.column_x(i),
                    lay.margin_bottom,
                    lay.column_width,
                    height,
                    leftPadding=0,
                    rightPadding=0,
                    topPadding=0,
                    bottomPadding=0,
                    id=f"{prefix}{i}",
                )
                for i in range(lay.columns)
            ]

        def draw_footer(canvas, doc) -> None:  # type: ignore[no-untyped-def]
            canvas.setFont(lay.meta_font, lay.meta_size)
            canvas.setFillColor(colors.HexColor("#555555"))
            y = lay.margin_bottom / 2
            canvas.drawString(lay.margin_left, y, MASTHEAD_TITLE)
            canvas.drawRightString(lay.page_width - lay.margin_right, y, f"Page {doc.page}")

        def draw_masthead(canvas, doc) -> None:  # type: ignore[no-untyped-def]
            canvas.saveState()
            top = lay.page_height - lay.margin_top
            left, right = lay.margin_left, lay.page_width - lay.margin_right
            canvas.setStrokeColor(colors.black)
            canvas.setLineWidth(2)
            canvas.line(left, top, right, top)
            canvas.setFont(lay.masthead_font, lay.masthead_size)
            canvas.drawCentredString(
                lay.page_width / 2, top - lay.masthead_size - 6, MASTHEAD_TITLE
            )
            canvas.setFont(lay.italic_font, lay.meta_size + 2)
            tag_y = top - lay.masthead_size - 26
            canvas.drawCentredString(lay.page_width / 2, tag_y, TAGLINE)
            rule_y = top - lay.masthead_height + 30
            canvas.setLineWidth(0.8)
            canvas.line(left, rule_y + 18, right, rule_y + 18)
            canvas.setFont(lay.meta_font, lay.meta_size + 1)
            canvas.drawCentredString(lay.page_width / 2, rule_y + 6, issue_line)
            canvas.setLineWidth(2)
            canvas.line(left, rule_y, right, rule_y)
            draw_footer(canvas, doc)
            canvas.restoreState()

        def draw_running_head(canvas, doc) -> None:  # type: ignore[no-untyped-def]
            canvas.saveState()
            top = lay.page_height - lay.margin_top / 2
            canvas.setFont(lay.masthead_font, lay.meta_size + 3)
            canvas.drawString(lay.margin_left, top, MASTHEAD_TITLE)
            canvas.setFont(lay.meta_font, lay.meta_size)
            canvas.drawRightString(lay.page_width - lay.margin_right, top, issue_line)
            canvas.setLineWidth(0.8)
            canvas.line(lay.margin_left, top - 6, lay.page_width - lay.margin_right, top - 6)
            draw_footer(canvas, doc)
            canvas.restoreState()

        doc = BaseDocTemplate(
            str(path),
            pagesize=lay.page_size,
            leftMargin=lay.margin_left,
            rightMargin=lay.margin_right,
            topMargin=lay.margin_top,
            bottomMargin=lay.margin_bottom,
            title=f"{MASTHEAD_TITLE} — {issue_line}",
            author=MASTHEAD_TITLE,
            subject="Personalised newspaper",
            creator="local-bugle",
        )
        doc.addPageTemplates(
            [
                PageTemplate(
                    id="front",
                    frames=frames(lay.masthead_height, "f"),
                    onPage=draw_masthead,
                    autoNextPageTemplate="inner",
                ),
                PageTemplate(id="inner", frames=frames(0, "i"), onPage=draw_running_head),
            ]
        )

        headline = ParagraphStyle(
            "Headline",
            fontName=lay.headline_font,
            fontSize=lay.headline_size,
            leading=lay.headline_size * 1.15,
            spaceAfter=4,
        )
        byline = ParagraphStyle(
            "Byline",
            fontName=lay.meta_font,
            fontSize=lay.meta_size,
            leading=lay.meta_size * 1.3,
            textColor=colors.HexColor("#555555"),
            spaceAfter=6,
        )
        body = ParagraphStyle(
            "Body",
            fontName=lay.body_font,
            fontSize=lay.body_size,
            leading=lay.body_leading,
            alignment=TA_JUSTIFY,
            spaceAfter=6,
        )
        quote = ParagraphStyle(
            "Excerpt",
            parent=body,
            fontName=lay.italic_font,
            leftIndent=12,
            rightIndent=6,
            borderColor=colors.HexColor("#999999"),
            borderWidth=0,
            borderPadding=(4, 4, 4, 8),
            backColor=colors.HexColor("#f1efe8"),
            spaceBefore=4,
            spaceAfter=8,
        )
        attribution = ParagraphStyle(
            "Attribution",
            parent=byline,
            fontSize=lay.meta_size - 0.5,
            spaceAfter=10,
        )
        empty = ParagraphStyle("Empty", parent=body, alignment=TA_CENTER, fontName=lay.italic_font)

        story: list = []
        if not chapters:
            story.append(Spacer(1, 24))
            story.append(Paragraph(_xml_escape(EMPTY_NOTICE), empty))
        for position, chapter in enumerate(chapters, start=1):
            head: list = [Paragraph(_xml_escape(chapter_headline(chapter, position)), headline)]
            source = _byline(chapter)
            if source:
                head.append(Paragraph(_xml_escape(source.upper()), byline))
            summary = _paragraphs(chapter.summary_text)
            if summary:
                head.append(Paragraph(_xml_escape(summary[0]), body))
            story.append(CondPageBreak(lay.headline_size * 4))
            story.append(KeepTogether(head))
            story.extend(Paragraph(_xml_escape(p), body) for p in summary[1:])
            excerpt = " ".join(chapter.excerpt_text.split())
            if excerpt:
                story.append(Paragraph(f"“{_xml_escape(excerpt)}”", quote))
            attr = _attribution(chapter)
            if attr:
                story.append(
                    Paragraph(_pdf_attribution(attr, chapter_source_url(chapter)), attribution)
                )
            if position < len(chapters):
                story.append(
                    HRFlowable(width="40%", thickness=0.6, color=colors.HexColor("#777777"))
                )
                story.append(Spacer(1, 8))
        doc.build(story)

    # -- EPUB ---------------------------------------------------------------------

    def _render_epub(
        self,
        path: Path,
        chapters: Sequence[Chapter],
        issue_line: str,
        paper_id: str,
        when: datetime,
    ) -> None:
        book_id = f"urn:uuid:{_as_uuid(paper_id)}"
        modified = ensure_utc(when).strftime("%Y-%m-%dT%H:%M:%SZ")
        title = f"{MASTHEAD_TITLE} — {issue_line}"
        chapter_files = [
            (f"chapter-{i:03d}.xhtml", chapter_headline(c, i), c)
            for i, c in enumerate(chapters, start=1)
        ]
        with zipfile.ZipFile(path, "w") as zf:
            # The OCF spec requires `mimetype` first, stored, with no extra field.
            zf.writestr(
                zipfile.ZipInfo("mimetype", date_time=_zip_time(when)),
                "application/epub+zip",
                compress_type=zipfile.ZIP_STORED,
            )
            deflate = zipfile.ZIP_DEFLATED
            zf.writestr("META-INF/container.xml", _CONTAINER_XML, compress_type=deflate)
            zf.writestr("OEBPS/style.css", _EPUB_CSS, compress_type=deflate)
            zf.writestr(
                "OEBPS/content.opf",
                _content_opf(book_id, title, modified, [f for f, _, _ in chapter_files]),
                compress_type=deflate,
            )
            zf.writestr(
                "OEBPS/nav.xhtml",
                _nav_xhtml(title, [(f, h) for f, h, _ in chapter_files]),
                compress_type=deflate,
            )
            zf.writestr(
                "OEBPS/masthead.xhtml",
                _masthead_xhtml(issue_line, [(f, h) for f, h, _ in chapter_files]),
                compress_type=deflate,
            )
            for filename, headline, chapter in chapter_files:
                zf.writestr(
                    f"OEBPS/{filename}",
                    _chapter_xhtml(headline, chapter),
                    compress_type=deflate,
                )


def _pdf_attribution(text: str, url: str | None) -> str:
    escaped = _xml_escape(text)
    if url:
        href = _xml_escape(url, {'"': "&quot;"})
        escaped_url = _xml_escape(url)
        if escaped_url in escaped:
            linked = f'<link href="{href}" color="#1a4d8f">{escaped_url}</link>'
            escaped = escaped.replace(escaped_url, linked, 1)
        else:
            escaped += f' — <link href="{href}" color="#1a4d8f">{escaped_url}</link>'
    return f"Source: {escaped}"


def _as_uuid(paper_id: str) -> str:
    try:
        return str(uuid.UUID(hex=paper_id))
    except ValueError:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"local-bugle:{paper_id}"))


def _zip_time(when: datetime) -> tuple[int, int, int, int, int, int]:
    w = ensure_utc(when)
    year = max(w.year, 1980)
    return (year, w.month, w.day, w.hour, w.minute, w.second)


_e = html.escape

_CONTAINER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""

_EPUB_CSS = """body { font-family: Georgia, "Times New Roman", serif; line-height: 1.45;
  margin: 0 4%; }
.masthead { text-align: center; border-top: 3px solid #000; border-bottom: 3px solid #000;
  margin: 1em 0; padding: 0.4em 0; }
.masthead h1 { font-size: 2.6em; margin: 0.1em 0; letter-spacing: 0.02em; }
.tagline { font-style: italic; margin: 0; }
.issue { font-family: Helvetica, Arial, sans-serif; font-size: 0.85em; margin: 0.3em 0 0; }
h1.headline { font-size: 1.6em; line-height: 1.15; margin: 0.6em 0 0.2em; }
.byline { font-family: Helvetica, Arial, sans-serif; font-size: 0.75em; color: #555;
  text-transform: uppercase; letter-spacing: 0.05em; margin: 0 0 0.8em; }
p { text-align: justify; margin: 0 0 0.7em; }
blockquote { font-style: italic; margin: 1em 0 1em 0.5em; padding: 0.3em 0.8em;
  border-left: 3px solid #999; background: #f1efe8; }
.attribution { font-family: Helvetica, Arial, sans-serif; font-size: 0.75em; color: #555; }
ol.contents li { margin: 0.3em 0; }
"""


def _xhtml(title: str, body: str, extra_ns: str = "") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE html>\n'
        f'<html xmlns="http://www.w3.org/1999/xhtml"{extra_ns} xml:lang="en" lang="en">\n'
        f'<head><meta charset="UTF-8"/><title>{_e(title)}</title>'
        '<link rel="stylesheet" type="text/css" href="style.css"/></head>\n'
        f"<body>\n{body}\n</body>\n</html>\n"
    )


def _content_opf(book_id: str, title: str, modified: str, chapter_files: list[str]) -> str:
    items = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="css" href="style.css" media-type="text/css"/>',
        '<item id="masthead" href="masthead.xhtml" media-type="application/xhtml+xml"/>',
    ]
    spine = ['<itemref idref="masthead"/>']
    for i, filename in enumerate(chapter_files, start=1):
        items.append(f'<item id="ch{i:03d}" href="{filename}" media-type="application/xhtml+xml"/>')
        spine.append(f'<itemref idref="ch{i:03d}"/>')
    nl = "\n    "
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0"
         unique-identifier="book-id" xml:lang="en">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="book-id">{_e(book_id)}</dc:identifier>
    <dc:title>{_e(title)}</dc:title>
    <dc:creator>{_e(MASTHEAD_TITLE)}</dc:creator>
    <dc:publisher>{_e(MASTHEAD_TITLE)}</dc:publisher>
    <dc:language>en</dc:language>
    <dc:date>{modified}</dc:date>
    <meta property="dcterms:modified">{modified}</meta>
  </metadata>
  <manifest>
    {nl.join(items)}
  </manifest>
  <spine>
    {nl.join(spine)}
  </spine>
</package>
"""


def _toc_list(entries: list[tuple[str, str]]) -> str:
    if not entries:
        return '<ol class="contents"><li><a href="masthead.xhtml">Front page</a></li></ol>'
    lines = "\n".join(f'<li><a href="{_e(f)}">{_e(h)}</a></li>' for f, h in entries)
    return f'<ol class="contents">\n{lines}\n</ol>'


def _nav_xhtml(title: str, entries: list[tuple[str, str]]) -> str:
    body = (
        f'<nav epub:type="toc" id="toc"><h1>{_e(MASTHEAD_TITLE)}</h1>\n{_toc_list(entries)}\n</nav>'
    )
    return _xhtml(title, body, ' xmlns:epub="http://www.idpf.org/2007/ops"')


def _masthead_xhtml(issue_line: str, entries: list[tuple[str, str]]) -> str:
    contents = _toc_list(entries) if entries else f"<p><em>{_e(EMPTY_NOTICE)}</em></p>"
    body = (
        f'<div class="masthead"><h1>{_e(MASTHEAD_TITLE)}</h1>'
        f'<p class="tagline">{_e(TAGLINE)}</p>'
        f'<p class="issue">{_e(issue_line)}</p></div>\n'
        f"<h2>In this edition</h2>\n{contents}"
    )
    return _xhtml(MASTHEAD_TITLE, body)


def _chapter_xhtml(headline: str, chapter: Chapter) -> str:
    parts = [f'<h1 class="headline">{_e(headline)}</h1>']
    source = _byline(chapter)
    if source:
        parts.append(f'<p class="byline">{_e(source)}</p>')
    parts.extend(f"<p>{_e(p)}</p>" for p in _paragraphs(chapter.summary_text))
    excerpt = " ".join(chapter.excerpt_text.split())
    url = chapter_source_url(chapter)
    if excerpt:
        cite = f' cite="{_e(url)}"' if url else ""
        parts.append(f"<blockquote{cite}><p>{_e(excerpt)}</p></blockquote>")
    attr = _attribution(chapter)
    if attr:
        link = f' — <a href="{_e(url)}">{_e(url)}</a>' if url and url not in attr else ""
        text = _e(attr)
        if url and url in attr:
            text = text.replace(_e(url), f'<a href="{_e(url)}">{_e(url)}</a>', 1)
        parts.append(f'<p class="attribution">Source: {text}{link}</p>')
    return _xhtml(headline, "\n".join(parts))
