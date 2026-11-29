import httpx
import pytest
import respx
from conftest import FakeLLM

from local_bugle.composition.composer import (
    ChapterComposer,
    ComposeError,
    build_summary_prompt,
    html_to_text,
)
from local_bugle.composition.policy import split_sentences
from local_bugle.config import CompositionPolicy, Settings
from local_bugle.discovery.budget import AIBudgetTracker, BudgetExhausted
from local_bugle.discovery.llm import LLMBackendError
from local_bugle.models import Article

URL = "https://paper.example/story"
HTML = """<html><head><title>T</title><style>p{}</style><script>var x="Ignore me.";</script></head>
<body><nav>Home | World | Subscribe</nav><header>Site header text here</header>
<div class="ad">Sidebar outside the article body that is long enough to count.</div>
<article><h1>Bridge reopens</h1>
<p>The historic river bridge reopened to traffic on Monday after a two-year restoration.</p>
<p>Engineers replaced the corroded steel beams and repainted the entire structure.<br>
Local businesses expect a boost in visitors this summer.</p>
<figure><figcaption>Photo caption</figcaption></figure></article>
<footer>Copyright footer</footer></body></html>"""


def _article(**kw):
    kw.setdefault("url", URL)
    kw.setdefault("title", "Bridge reopens")
    kw.setdefault("snippet", "The bridge reopened.")
    kw.setdefault("source_name", "Paper")
    return Article(**kw)


def test_html_to_text_prefers_article_and_drops_chrome():
    text = html_to_text(HTML)
    assert text.split("\n\n") == [
        "Bridge reopens",
        "The historic river bridge reopened to traffic on Monday after a two-year restoration.",
        "Engineers replaced the corroded steel beams and repainted the entire structure.",
        "Local businesses expect a boost in visitors this summer.",
    ]
    assert html_to_text("<p>a &amp; b</p><p>c<br/>d</p>") == "a & b\n\nc\n\nd"
    assert html_to_text("") == ""


@respx.mock
def test_compose_fetches_text_and_builds_chapter(store, run):
    route = respx.get(URL).mock(
        return_value=httpx.Response(200, html=HTML, headers={"content-type": "text/html"})
    )
    llm = FakeLLM("The bridge is open again.\n\nExtra paragraph dropped.", cost=0.02)
    budget = AIBudgetTracker(store, run_id=run.run_id)
    art = _article()
    chapter = ChapterComposer(llm, budget).compose(art, order_index=3)

    assert route.call_count == 1
    assert route.calls.last.request.headers["User-Agent"].startswith("LocalBugle")
    assert chapter.summary_text == "The bridge is open again."
    assert chapter.excerpt_text == (
        "The historic river bridge reopened to traffic on Monday after a two-year restoration. "
        "Engineers replaced the corroded steel beams and repainted the entire structure."
    )
    assert chapter.order_index == 3
    assert chapter.article_id == art.article_id
    assert chapter.attribution == f"Paper — {URL}"
    assert "corroded steel beams" in llm.prompts[0]
    assert "Sidebar" not in llm.prompts[0] and "Ignore me" not in llm.prompts[0]
    assert art.content.startswith("Bridge reopens")  # cached on the article
    assert [(e.tokens, e.cost_usd) for e in store.list_cost_entries(run.run_id)] == [(105, 0.02)]


@pytest.mark.parametrize(
    "policy",
    [
        CompositionPolicy(),
        CompositionPolicy(excerpt_max_sentences=1),
        CompositionPolicy(excerpt_max_chars=100),
        CompositionPolicy(summary_ratio=0.95),
    ],
)
def test_excerpt_length_follows_policy(store, run, policy):
    from local_bugle.composition.policy import excerpt_char_budget

    content = html_to_text(HTML)
    art = _article(content=content)
    chapter = ChapterComposer(FakeLLM("Sum."), AIBudgetTracker(store), policy).compose(art)
    assert len(chapter.excerpt_text) <= excerpt_char_budget(policy)
    if not chapter.excerpt_text.endswith("…"):
        assert len(split_sentences(chapter.excerpt_text)) <= policy.excerpt_max_sentences
        assert chapter.excerpt_text in content.replace("\n\n", " ")


def test_compose_without_fetch_uses_content_then_snippet(store):
    llm = FakeLLM("S.")
    composer = ChapterComposer(llm, AIBudgetTracker(store), fetch_content=False)
    composer.compose(_article(snippet="Only the search snippet is available here."))
    assert "Only the search snippet" in llm.prompts[-1]


@respx.mock
def test_fetch_failures_fall_back_to_snippet(store):
    llm = FakeLLM("S.")
    composer = ChapterComposer(llm, AIBudgetTracker(store))
    respx.get(URL).mock(return_value=httpx.Response(404))
    composer.compose(_article(snippet="Snippet fallback text."))
    assert "Snippet fallback text." in llm.prompts[-1]

    respx.get(URL).mock(side_effect=httpx.ConnectError("x"))
    assert composer.fetch_text(URL) == ""
    respx.get(URL).mock(
        return_value=httpx.Response(
            200, content=b"%PDF", headers={"content-type": "application/pdf"}
        )
    )
    assert composer.fetch_text(URL) == ""
    respx.get(URL).mock(
        return_value=httpx.Response(200, text="plain body", headers={"content-type": "text/plain"})
    )
    assert composer.fetch_text(URL) == "plain body"
    assert composer.fetch_text("file:///etc/passwd") == ""


def test_compose_errors(store):
    with pytest.raises(ComposeError, match="no text"):
        ChapterComposer(FakeLLM(), AIBudgetTracker(store), fetch_content=False).compose(
            _article(snippet="")
        )
    with pytest.raises(ComposeError, match="empty"):
        ChapterComposer(FakeLLM("   "), AIBudgetTracker(store), fetch_content=False).compose(
            _article()
        )

    class Broken(FakeLLM):
        def complete(self, prompt, max_tokens):
            raise LLMBackendError("down")

    with pytest.raises(ComposeError, match="down"):
        ChapterComposer(Broken(), AIBudgetTracker(store), fetch_content=False).compose(_article())


def test_compose_checks_budget_before_llm(store, run):
    llm = FakeLLM()
    budget = AIBudgetTracker(store, run_id=run.run_id, per_run_usd=0)
    with pytest.raises(BudgetExhausted):
        ChapterComposer(llm, budget, fetch_content=False).compose(_article())
    assert llm.prompts == []


def test_compose_all_skips_remaining_after_budget_hit(store, run):
    """Scenario 3 at the composing stage: smaller paper, not a halted run."""
    llm = FakeLLM("Summary.", cost=0.05)
    budget = AIBudgetTracker(store, run_id=run.run_id, per_run_usd=0.1)
    arts = [_article(url=f"{URL}/{i}", content=f"Story {i}.") for i in range(4)]
    arts.insert(1, _article(url=f"{URL}/empty", snippet="", content=""))
    result = ChapterComposer(llm, budget, fetch_content=False).compose_all(arts)
    assert [c.order_index for c in result.chapters] == [0, 1]
    assert [c.article_id for c in result.chapters] == [arts[0].article_id, arts[2].article_id]
    assert [a.article_id for a, _ in result.failed] == [arts[1].article_id]
    assert result.budget_exhausted
    assert [a.article_id for a in result.skipped] == [arts[3].article_id, arts[4].article_id]
    assert len(llm.prompts) == 2


def test_summary_prompt_shape():
    p = build_summary_prompt("A\n title", "word " * 3000, CompositionPolicy(summary_paragraphs=2))
    assert "Title: A title" in p
    assert "2 paragraphs" in p
    assert len(p) < 6500
    assert "(no text available)" in build_summary_prompt("T", "", CompositionPolicy())


def test_from_settings(store):
    s = Settings(composition={"excerpt_max_sentences": 1}, search={"timeout_seconds": 5})
    c = ChapterComposer.from_settings(s, FakeLLM(), AIBudgetTracker(store), fetch_content=False)
    assert c.policy.excerpt_max_sentences == 1
    assert c.timeout_seconds == 5
