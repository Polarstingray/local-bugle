"""Composition: ChapterComposer and CompositionPolicy application."""

from local_bugle.composition.composer import (
    BudgetExhausted,
    ChapterComposer,
    ComposeError,
    CompositionResult,
    build_summary_prompt,
    html_to_text,
)
from local_bugle.composition.policy import (
    CompositionPolicy,
    excerpt_char_budget,
    select_excerpt,
    split_sentences,
    trim_summary,
)

__all__ = [
    "BudgetExhausted",
    "ChapterComposer",
    "ComposeError",
    "CompositionPolicy",
    "CompositionResult",
    "build_summary_prompt",
    "excerpt_char_budget",
    "html_to_text",
    "select_excerpt",
    "split_sentences",
    "trim_summary",
]
