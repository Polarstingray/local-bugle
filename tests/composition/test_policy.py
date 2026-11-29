import pytest

from local_bugle.composition.policy import (
    CompositionPolicy,
    excerpt_char_budget,
    select_excerpt,
    split_sentences,
    summary_word_target,
    trim_summary,
)

TEXT = (
    "Subscribe to our newsletter for daily updates and offers today!\n\n"
    "Short caption.\n\n"
    "The city council voted on Tuesday to expand the downtown bike lane network. "
    "Supporters said the change would make commuting safer for thousands of riders. "
    "Opponents argued that the plan would worsen traffic on several major roads. "
    "A final review is expected next month."
)


def test_split_sentences():
    s = split_sentences('He said "Yes." Then he left! Did he? 3 more. lower case stays.')
    assert s == ['He said "Yes."', "Then he left!", "Did he?", "3 more. lower case stays."]
    assert split_sentences("") == []
    assert split_sentences("Para one.\n\nPara two") == ["Para one.", "Para two"]


def test_default_policy_is_one_paragraph_and_two_sentences():
    p = CompositionPolicy()
    assert p.summary_paragraphs == 1
    assert p.excerpt_max_sentences == 2
    assert excerpt_char_budget(p) == 400  # 300 tokens * 4 chars * (1/3)
    assert summary_word_target(p) == 225


def test_ratio_caps_excerpt_budget():
    assert excerpt_char_budget(CompositionPolicy(summary_ratio=0.9)) == int(1200 * 0.1 / 0.9)
    assert excerpt_char_budget(CompositionPolicy(summary_ratio=0.5, excerpt_max_chars=500)) == 500
    assert excerpt_char_budget(CompositionPolicy(summary_ratio=1.0)) == 0
    assert excerpt_char_budget(CompositionPolicy(excerpt_max_sentences=0)) == 0
    assert excerpt_char_budget(CompositionPolicy(excerpt_max_chars=0)) == 0
    with pytest.raises(ValueError):
        CompositionPolicy(summary_ratio=0)


def test_excerpt_skips_boilerplate_and_respects_sentence_cap():
    excerpt = select_excerpt(TEXT, CompositionPolicy())
    assert excerpt == (
        "The city council voted on Tuesday to expand the downtown bike lane network. "
        "Supporters said the change would make commuting safer for thousands of riders."
    )
    assert excerpt in " ".join(split_sentences(TEXT))  # verbatim
    one = select_excerpt(TEXT, CompositionPolicy(excerpt_max_sentences=1))
    assert len(split_sentences(one)) == 1


@pytest.mark.parametrize("max_chars", [60, 100, 160, 400])
def test_excerpt_never_exceeds_char_budget(max_chars):
    policy = CompositionPolicy(excerpt_max_chars=max_chars, excerpt_max_sentences=3)
    excerpt = select_excerpt(TEXT, policy)
    assert 0 < len(excerpt) <= max_chars


def test_excerpt_truncates_overlong_sentence_at_word_boundary():
    text = "This single extremely long sentence " + "goes on and on " * 40 + "until it ends."
    excerpt = select_excerpt(text, CompositionPolicy(excerpt_max_chars=80))
    assert len(excerpt) <= 80
    assert excerpt.endswith("…")
    assert text.startswith(excerpt[:-1].rstrip())


def test_excerpt_empty_cases():
    assert select_excerpt(TEXT, CompositionPolicy(excerpt_max_sentences=0)) == ""
    assert select_excerpt("Too short. Tiny.", CompositionPolicy()) == ""
    assert select_excerpt("", CompositionPolicy()) == ""


def test_trim_summary():
    p = CompositionPolicy()
    assert trim_summary("  First  para.\n\nSecond para.\n", p) == "First para."
    assert trim_summary("A.\n\n\nB.\n\nC.", CompositionPolicy(summary_paragraphs=2)) == "A.\n\nB."
    assert trim_summary("", p) == ""
