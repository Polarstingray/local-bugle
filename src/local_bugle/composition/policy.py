"""CompositionPolicy: the summarize-vs-quote rule (design §8.1).

Default: one AI-generated summary paragraph plus a short (1-2 sentence)
attributed verbatim excerpt per chapter. Configurable knobs (all on
:class:`~local_bugle.config.CompositionPolicy`, the ``composition`` settings
section):

* ``summary_paragraphs`` / ``summary_max_tokens`` — summary length;
* ``excerpt_max_sentences`` / ``excerpt_max_chars`` — excerpt cap (0 disables);
* ``summary_ratio`` — share of the chapter's text budget given to the summary;
  the excerpt may use at most ``(1 - ratio) / ratio`` of the summary's budget.

This module holds the pure, deterministic policy helpers; the
:class:`~local_bugle.composition.composer.ChapterComposer` applies them.
"""

from __future__ import annotations

import re

from local_bugle.config import CompositionPolicy

__all__ = [
    "CHARS_PER_TOKEN",
    "CompositionPolicy",
    "excerpt_char_budget",
    "select_excerpt",
    "split_sentences",
    "summary_word_target",
    "trim_summary",
]

#: Rough English average, used to convert token budgets to character budgets.
CHARS_PER_TOKEN = 4
#: Sentences shorter than this are usually captions, bylines or UI fragments.
MIN_EXCERPT_SENTENCE_CHARS = 40

_SENTENCE_END = re.compile(r"(?:(?<=[.!?])|(?<=[.!?][\"'”’)\]]))\s+(?=[\"'“‘(\[]?[A-Z0-9])")
_WS = re.compile(r"\s+")
_BOILERPLATE = re.compile(
    r"(cookie|subscribe|sign up|newsletter|advertisement|all rights reserved|"
    r"click here|read more|javascript|log in|terms of (use|service)|privacy policy)",
    re.IGNORECASE,
)


def split_sentences(text: str) -> list[str]:
    """Split prose into sentences (paragraph breaks always end a sentence)."""
    sentences: list[str] = []
    for paragraph in re.split(r"\n\s*\n|\n", text or ""):
        paragraph = _WS.sub(" ", paragraph).strip()
        if paragraph:
            sentences.extend(s.strip() for s in _SENTENCE_END.split(paragraph) if s.strip())
    return sentences


def excerpt_char_budget(policy: CompositionPolicy) -> int:
    """Max excerpt characters: ``excerpt_max_chars`` further capped by ``summary_ratio``."""
    if policy.excerpt_max_sentences == 0 or policy.excerpt_max_chars == 0:
        return 0
    ratio = policy.summary_ratio
    if ratio >= 1:
        return 0
    by_ratio = int(policy.summary_max_tokens * CHARS_PER_TOKEN * (1 - ratio) / ratio)
    return max(0, min(policy.excerpt_max_chars, by_ratio))


def summary_word_target(policy: CompositionPolicy) -> int:
    """Approximate word target for the summary (≈0.75 words per token)."""
    return max(20, int(policy.summary_max_tokens * 0.75))


def _is_quotable(sentence: str) -> bool:
    return len(sentence) >= MIN_EXCERPT_SENTENCE_CHARS and not _BOILERPLATE.search(sentence)


def _truncate_words(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return ""
    cut = text[: limit - 1]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:") + "…"


def select_excerpt(text: str, policy: CompositionPolicy) -> str:
    """Pick a short verbatim excerpt: the first run of up to ``excerpt_max_sentences``
    consecutive quotable sentences fitting the character budget.

    If no whole sentence fits, the first quotable sentence is cut at a word
    boundary with an ellipsis. Returns ``""`` when excerpts are disabled or the
    text has nothing quotable.
    """
    budget = excerpt_char_budget(policy)
    if budget == 0:
        return ""
    sentences = split_sentences(text)
    quotable = [i for i, s in enumerate(sentences) if _is_quotable(s)]
    for start in quotable:
        if len(sentences[start]) > budget:
            continue
        chosen = [sentences[start]]
        length = len(sentences[start])
        for nxt in sentences[start + 1 : start + policy.excerpt_max_sentences]:
            if not _is_quotable(nxt) or length + 1 + len(nxt) > budget:
                break
            chosen.append(nxt)
            length += 1 + len(nxt)
        return " ".join(chosen)
    if quotable:
        return _truncate_words(sentences[quotable[0]], budget)
    return ""


def trim_summary(text: str, policy: CompositionPolicy) -> str:
    """Normalize the LLM summary to at most ``summary_paragraphs`` paragraphs."""
    paragraphs = [_WS.sub(" ", p).strip() for p in re.split(r"\n\s*\n", (text or "").strip())]
    paragraphs = [p for p in paragraphs if p]
    return "\n\n".join(paragraphs[: policy.summary_paragraphs])
