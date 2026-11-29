"""ChapterComposer: article -> Chapter (AI summary + short verbatim excerpt).

Per SRS-BU-EVT-02 an article is never wholesale AI-rewritten: the chapter mixes
an :class:`LLMBackend` summary with a verbatim, attributed excerpt chosen by
the :class:`CompositionPolicy`. The AIBudgetTracker is checked before every
LLM call; when the ceiling is reached :class:`BudgetExhausted` is raised so the
pipeline skips the remaining articles (Scenario 3) and assembles what it has.

Article text is optionally fetched over HTTP and reduced to plain text with the
stdlib :mod:`html.parser`. The summary prompt (:func:`build_summary_prompt`)
contains only the article title and text — no URL, host, path or run metadata
(SRS-BU-UBR-03).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx

from local_bugle.composition.policy import (
    CompositionPolicy,
    select_excerpt,
    summary_word_target,
    trim_summary,
)
from local_bugle.config import Settings
from local_bugle.discovery.budget import AIBudgetTracker, BudgetExhausted
from local_bugle.discovery.llm import LLMBackend, LLMBackendError
from local_bugle.models import Article, Chapter

__all__ = [
    "BudgetExhausted",
    "ChapterComposer",
    "ComposeError",
    "CompositionResult",
    "build_summary_prompt",
    "html_to_text",
]

log = logging.getLogger(__name__)

USER_AGENT = "LocalBugle/0.1 (+self-hosted)"
#: Max article characters sent to the LLM (bounds prompt cost).
PROMPT_CONTENT_CHARS = 6000
#: Max bytes read from an article page.
MAX_FETCH_BYTES = 2_000_000

_WS = re.compile(r"[ \t\r\f\v]+")


class ComposeError(RuntimeError):
    """A chapter could not be composed for one article (other articles may proceed)."""


# ---------------------------------------------------------------------------
# HTML -> text
# ---------------------------------------------------------------------------

_SKIP_TAGS = frozenset(
    {"script", "style", "noscript", "template", "svg", "nav", "header", "footer", "aside", "form",
     "button", "iframe", "select", "figure", "figcaption", "head", "title"}
)  # fmt: skip
_BLOCK_TAGS = frozenset(
    {"p", "div", "section", "article", "main", "br", "li", "ul", "ol", "blockquote", "pre",
     "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "dd", "dt"}
)  # fmt: skip
_VOID_TAGS = frozenset({"br", "img", "hr", "meta", "link", "input", "source", "wbr", "area"})


class _TextExtractor(HTMLParser):
    """Collect visible block text, preferring the ``<article>`` element when present."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._article_depth = 0
        self._all: list[str] = []
        self._in_article: list[str] = []
        self._current: list[str] = []
        self._current_in_article = False

    def _flush(self) -> None:
        text = _WS.sub(" ", "".join(self._current)).strip()
        if text:
            self._all.append(text)
            if self._current_in_article:
                self._in_article.append(text)
        self._current = []
        self._current_in_article = self._article_depth > 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _VOID_TAGS:
            if tag == "br":
                self._flush()
            return
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if tag in _BLOCK_TAGS:
            self._flush()
        if tag == "article":
            self._article_depth += 1
            self._current_in_article = True

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br":
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID_TAGS:
            return
        if tag in _SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if tag in _BLOCK_TAGS:
            self._flush()
        if tag == "article":
            self._article_depth = max(0, self._article_depth - 1)
            self._current_in_article = self._article_depth > 0

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            if not self._current:
                self._current_in_article = self._article_depth > 0
            self._current.append(data)

    def text(self) -> str:
        self._flush()
        blocks = self._in_article or self._all
        return "\n\n".join(blocks)


def html_to_text(markup: str) -> str:
    """Visible text of an HTML document, one block per paragraph."""
    parser = _TextExtractor()
    try:
        parser.feed(markup or "")
        parser.close()
    except Exception:  # pragma: no cover - html.parser is very lenient
        log.debug("html parse error", exc_info=True)
    return parser.text()


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------


def build_summary_prompt(title: str, text: str, policy: CompositionPolicy) -> str:
    """Summary prompt containing only the article title and text."""
    body = (text or "").strip()
    if len(body) > PROMPT_CONTENT_CHARS:
        body = body[:PROMPT_CONTENT_CHARS].rsplit(" ", 1)[0] + " …"
    paragraphs = policy.summary_paragraphs
    unit = "paragraph" if paragraphs == 1 else "paragraphs"
    clean_title = re.sub(r"\s+", " ", title or "").strip()
    return (
        f"Summarize the news article below in {paragraphs} {unit} of neutral prose, "
        f"at most about {summary_word_target(policy)} words in total. Do not add a "
        "headline, preamble, quotations or facts that are not in the article.\n\n"
        f"Title: {clean_title}\n\n"
        f"Article:\n{body or '(no text available)'}\n"
    )


# ---------------------------------------------------------------------------
# Composer
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class CompositionResult:
    """Outcome of :meth:`ChapterComposer.compose_all`."""

    chapters: list[Chapter] = field(default_factory=list)
    #: Articles not composed because the budget ceiling was reached (Scenario 3).
    skipped: list[Article] = field(default_factory=list)
    #: Articles that failed individually (fetch/LLM error), with the reason.
    failed: list[tuple[Article, str]] = field(default_factory=list)
    budget_exhausted: bool = False


class ChapterComposer:
    """Builds a :class:`Chapter` from an AI summary plus a policy-chosen verbatim excerpt."""

    def __init__(
        self,
        llm: LLMBackend,
        budget: AIBudgetTracker,
        policy: CompositionPolicy | None = None,
        *,
        fetch_content: bool = True,
        client: httpx.Client | None = None,
        timeout_seconds: float = 20.0,
    ) -> None:
        self.llm = llm
        self.budget = budget
        self.policy = policy or CompositionPolicy()
        self.fetch_content = fetch_content
        self.timeout_seconds = float(timeout_seconds)
        self._client = client

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        llm: LLMBackend,
        budget: AIBudgetTracker,
        *,
        fetch_content: bool = True,
        client: httpx.Client | None = None,
    ) -> ChapterComposer:
        return cls(
            llm,
            budget,
            settings.composition,
            fetch_content=fetch_content,
            client=client,
            timeout_seconds=settings.search.timeout_seconds,
        )

    # -- content -------------------------------------------------------------------

    def fetch_text(self, url: str) -> str:
        """GET ``url`` and return its plain text ("" on any failure or non-text type)."""
        if urlsplit(url).scheme not in ("http", "https"):
            return ""
        owned = self._client is None
        client = self._client or httpx.Client(
            timeout=self.timeout_seconds,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )
        try:
            response = client.get(url, headers={"Accept": "text/html,text/plain;q=0.9"})
            response.raise_for_status()
            ctype = response.headers.get("content-type", "text/html").lower()
            if "html" not in ctype and "text/plain" not in ctype:
                return ""
            raw = response.content[:MAX_FETCH_BYTES].decode(
                response.encoding or "utf-8", errors="replace"
            )
        except httpx.HTTPError as exc:
            log.info("article fetch failed (%s): %s", type(exc).__name__, exc)
            return ""
        finally:
            if owned:
                client.close()
        return raw.strip() if "text/plain" in ctype else html_to_text(raw)

    def article_text(self, article: Article) -> str:
        """Article body: ``content`` if present, else fetched (cached on the article),
        else the search snippet."""
        if not article.content and self.fetch_content:
            article.content = self.fetch_text(article.url)
        return article.content or article.snippet

    # -- compose -------------------------------------------------------------------

    def compose(self, article: Article, order_index: int = 0) -> Chapter:
        """Compose one chapter.

        Raises :class:`BudgetExhausted` (before any LLM call) when the ceiling is
        reached and :class:`ComposeError` if the article has no usable text or the
        backend fails.
        """
        self.budget.ensure_available()
        text = self.article_text(article)
        if not text.strip():
            raise ComposeError("article has no text to summarize")
        excerpt = select_excerpt(text, self.policy)
        prompt = build_summary_prompt(article.title, text, self.policy)
        # Re-check right before the call: fetching may have taken a while and other
        # threads may have spent budget meanwhile.
        self.budget.ensure_available()
        try:
            response = self.llm.complete(prompt, self.policy.summary_max_tokens)
        except LLMBackendError as exc:
            raise ComposeError(f"summary generation failed: {exc}") from exc
        self.budget.record_usage(response.total_tokens, response.cost_usd)
        summary = trim_summary(response.text, self.policy)
        if not summary:
            raise ComposeError("LLM returned an empty summary")
        return Chapter.for_article(article, summary, excerpt, order_index)

    def compose_all(self, articles: Iterable[Article]) -> CompositionResult:
        """Compose chapters in order; on budget exhaustion skip every remaining article."""
        result = CompositionResult()
        pending = list(articles)
        for position, article in enumerate(pending):
            try:
                chapter = self.compose(article, order_index=len(result.chapters))
            except BudgetExhausted as exc:
                log.info("budget exhausted; skipping %d article(s): %s",
                         len(pending) - position, exc.reason)  # fmt: skip
                result.budget_exhausted = True
                result.skipped.extend(pending[position:])
                break
            except ComposeError as exc:
                result.failed.append((article, str(exc)))
                continue
            result.chapters.append(chapter)
        return result
