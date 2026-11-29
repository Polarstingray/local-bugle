import pytest
from conftest import FakeLLM

from local_bugle.config import Settings
from local_bugle.discovery.budget import AIBudgetTracker, BudgetExhausted
from local_bugle.discovery.llm import LLMBackendError
from local_bugle.discovery.relevance import (
    Embedder,
    HashingEmbedder,
    RelevanceEngine,
    build_relevance_prompt,
    cosine_similarity,
    parse_llm_score,
    tokenize,
)
from local_bugle.models import Article, ArticleDecision, Interest

D = ArticleDecision


def _interest(value="Severance"):
    return Interest(source_id="src", value=value)


def _articles():
    return [
        Article(url="https://e.com/1", title="Severance season two finale explained",
                snippet="Severance finale twists for Mark and Helly."),
        Article(url="https://e.com/2", title="Severance cast talks season three",
                snippet="The Severance stars tease what comes next."),
        Article(url="https://e.com/3", title="Why Severance is the best show on TV",
                snippet="A look at Lumon and Severance."),
        Article(url="https://e.com/4", title="Severance mentioned briefly",
                snippet="Many unrelated words about gardening tomatoes compost soil."),
        Article(url="https://e.com/5", title="Stock market rallies on rate cut hopes",
                snippet="Investors cheered the central bank."),
    ]  # fmt: skip


def _engine(llm, budget, **kw):
    kw.setdefault("semantic_threshold", 0.05)
    kw.setdefault("llm_top_k", 3)
    kw.setdefault("include_threshold", 0.5)
    kw.setdefault("max_articles_per_interest", 2)
    return RelevanceEngine(llm, budget, **kw)


# -- embedder ----------------------------------------------------------------


def test_tokenize_and_cosine():
    assert tokenize("The Books of Dune, and IT") == ["book", "dune"]
    assert cosine_similarity({1: 1.0}, {1: 2.0}) == pytest.approx(1.0)
    assert cosine_similarity({1: 1.0}, {2: 1.0}) == 0.0
    assert cosine_similarity({}, {1: 1.0}) == 0.0
    assert cosine_similarity([1.0, 0.0], [1.0, 1.0]) == pytest.approx(2**-0.5)
    with pytest.raises(ValueError):
        cosine_similarity([1.0], [1.0, 2.0])
    with pytest.raises(TypeError):
        cosine_similarity({1: 1.0}, [1.0])


def test_hashing_embedder_is_stable_and_ranks_related_text_higher():
    e = HashingEmbedder()
    assert e.embed("Brandon Sanderson") == HashingEmbedder().embed("Brandon Sanderson")
    related = e.similarity("Brandon Sanderson", "Brandon Sanderson announces new Mistborn novel")
    unrelated = e.similarity("Brandon Sanderson", "Stock market rallies on rate cut hopes")
    assert related > 0.2 > unrelated == 0.0
    e.fit(["Brandon Sanderson news", "Sanderson Mistborn", "market news"])
    assert e.similarity("Sanderson", "Sanderson Mistborn") > 0
    e.fit([])
    with pytest.raises(ValueError):
        HashingEmbedder(dimensions=1)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("85", 0.85), ("Score: 85/100", 0.85), ("8/10", 0.8), ("0.4", 0.4), ("70%", 0.7),
     ("1", 0.01), ("150", 1.0), ("no idea", None), ("", None)],
)  # fmt: skip
def test_parse_llm_score(text, expected):
    assert parse_llm_score(text) == (pytest.approx(expected) if expected is not None else None)


# -- two-stage scoring ---------------------------------------------------------


def test_semantic_threshold_excludes_without_llm(store, run):
    llm = FakeLLM("90")
    budget = AIBudgetTracker(store, run_id=run.run_id)
    engine = _engine(llm, budget, llm_top_k=10)
    arts = _articles()
    engine.score_all(_interest(), arts)
    assert arts[4].decision is D.EXCLUDED
    assert arts[4].relevance_score == 0.0
    # The unrelated article never reached the LLM.
    assert not any("Stock market" in p for p in llm.prompts)
    assert len(llm.prompts) == 4


def test_llm_only_judges_top_k(store, run):
    llm = FakeLLM(lambda p: "90" if "finale" in p or "cast" in p else "20")
    budget = AIBudgetTracker(store, run_id=run.run_id)
    engine = _engine(llm, budget, llm_top_k=2, max_articles_per_interest=5)
    arts = _articles()
    sem = {a.url: engine.semantic_score(a, _interest()) for a in arts}
    result = engine.score_all(_interest(), arts)
    assert result == arts  # same objects, same order
    assert len(llm.prompts) == 2
    judged = [a for a in arts if any(a.title in p for p in llm.prompts)]
    # The two judged ones are the semantic top-2 among the candidates.
    top2 = sorted(sem, key=sem.get, reverse=True)[:2]
    assert sorted(a.url for a in judged) == sorted(top2)
    for a in judged:
        assert a.relevance_score in (0.9, 0.2)
    not_judged = [a for a in arts if a not in judged]
    assert all(a.decision is D.EXCLUDED for a in not_judged)
    # Usage was recorded for every LLM call.
    assert len(store.list_cost_entries(run.run_id)) == 2
    assert budget.spent == pytest.approx(0.02)


def test_include_threshold_and_per_interest_cap(store, run):
    scores = iter(["95", "60", "85"])
    llm = FakeLLM(lambda p: next(scores))
    engine = _engine(llm, AIBudgetTracker(store, run_id=run.run_id), llm_top_k=3,
                     max_articles_per_interest=2, include_threshold=0.7)  # fmt: skip
    arts = engine.score_all(_interest(), _articles())
    included = [a for a in arts if a.decision is D.INCLUDED]
    assert sorted(a.relevance_score for a in included) == [0.85, 0.95]
    assert sum(a.decision is D.EXCLUDED for a in arts) == 3
    assert not any(a.decision is D.SKIPPED for a in arts)


def test_cap_applies_even_above_threshold(store, run):
    llm = FakeLLM("99")
    engine = _engine(llm, AIBudgetTracker(store, run_id=run.run_id), max_articles_per_interest=1)
    arts = engine.score_all(_interest(), _articles())
    assert sum(a.decision is D.INCLUDED for a in arts) == 1


def test_scenario3_budget_exhausted_mid_scoring_skips_remaining(store, run):
    """Scenario 3: ceiling hit during relevance -> remaining SKIPPED, no fallback."""
    llm = FakeLLM("90", cost=0.01)
    budget = AIBudgetTracker(store, run_id=run.run_id, per_run_usd=0.01)
    engine = _engine(llm, budget, llm_top_k=3, max_articles_per_interest=3)
    arts = engine.score_all(_interest(), _articles())
    assert len(llm.prompts) == 1  # one call, then the ceiling is reached
    judged = [a for a in arts if a.decision is D.INCLUDED]
    skipped = [a for a in arts if a.decision is D.SKIPPED]
    assert len(judged) == 1 and judged[0].relevance_score == pytest.approx(0.9)
    assert len(skipped) == 2
    # Skipped articles keep their semantic score; they were NOT included via a cheaper path.
    assert all(0 < a.relevance_score < 1 for a in skipped)
    assert budget.exhausted

    # The next interest in the same run makes no LLM calls at all.
    more = [Article(url="https://e.com/9", title="Dune Part Two review", snippet="Dune")]
    engine.score_all(_interest("Dune"), more)
    assert more[0].decision is D.SKIPPED
    assert len(llm.prompts) == 1


def test_budget_exhausted_before_start(store, run):
    llm = FakeLLM()
    engine = _engine(llm, AIBudgetTracker(store, run_id=run.run_id, per_run_usd=0))
    arts = engine.score_all(_interest(), _articles())
    assert llm.prompts == []
    assert not any(a.decision is D.INCLUDED for a in arts)
    assert sum(a.decision is D.SKIPPED for a in arts) == 3


def test_llm_failure_or_unparseable_excludes_that_article(store, run):
    replies = iter(["garbage", "90", "90"])
    llm = FakeLLM(lambda p: next(replies))
    engine = _engine(llm, AIBudgetTracker(store, run_id=run.run_id), max_articles_per_interest=5)
    arts = engine.score_all(_interest(), _articles())
    assert sum(a.decision is D.INCLUDED for a in arts) == 2

    class Broken(FakeLLM):
        def complete(self, prompt, max_tokens):
            raise LLMBackendError("down")

    engine = _engine(Broken(), AIBudgetTracker(store, run_id=run.run_id))
    arts = engine.score_all(_interest(), _articles())
    assert all(a.decision is D.EXCLUDED for a in arts)


def test_semantic_only_mode(store):
    engine = RelevanceEngine(None, None, llm_top_k=0, semantic_threshold=0.05,
                             include_threshold=0.2, max_articles_per_interest=10)  # fmt: skip
    arts = engine.score_all(_interest(), _articles())
    assert arts[4].decision is D.EXCLUDED
    assert any(a.decision is D.INCLUDED for a in arts)
    assert engine.score(arts[0], _interest()) == pytest.approx(
        engine.semantic_score(arts[0], _interest())
    )


def test_score_single_article(store, run):
    llm = FakeLLM("75")
    engine = _engine(llm, AIBudgetTracker(store, run_id=run.run_id, per_run_usd=0.01))
    arts = _articles()
    assert engine.score(arts[4], _interest()) == 0.0  # below threshold: no LLM
    assert llm.prompts == []
    assert engine.score(arts[0], _interest()) == pytest.approx(0.75)
    with pytest.raises(BudgetExhausted):
        engine.score(arts[1], _interest())
    assert arts[0].decision is None  # score() has no side effects on the article


def test_empty_and_validation(store):
    engine = RelevanceEngine(None, None, llm_top_k=0)
    assert engine.score_all(_interest(), []) == []
    with pytest.raises(ValueError):
        RelevanceEngine(None, None, llm_top_k=3)
    with pytest.raises(ValueError):
        RelevanceEngine(None, None, llm_top_k=-1)
    with pytest.raises(ValueError):
        RelevanceEngine(None, None, llm_top_k=0, max_articles_per_interest=0)
    with pytest.raises(LLMBackendError):
        engine.llm_score(Article(url="u", title="t"), _interest())


def test_from_settings_and_custom_embedder(store, run):
    class ConstEmbedder(Embedder):
        def embed(self, text):
            return [1.0, 1.0]

    s = Settings(relevance={"semantic_threshold": 0.3, "llm_top_k": 1, "include_threshold": 0.6,
                            "max_articles_per_interest": 1})  # fmt: skip
    llm = FakeLLM("70")
    engine = RelevanceEngine.from_settings(
        s, llm, AIBudgetTracker(store, run_id=run.run_id), embedder=ConstEmbedder()
    )
    assert (engine.semantic_threshold, engine.llm_top_k) == (0.3, 1)
    arts = engine.score_all(_interest(), _articles())
    # Constant similarity 1.0 for all -> exactly one LLM call (top-1).
    assert len(llm.prompts) == 1
    assert sum(a.decision is D.INCLUDED for a in arts) == 1


def test_prompt_builder_truncates_and_handles_missing_snippet():
    p = build_relevance_prompt("Dune", "Title\nwith  newline", "x" * 5000)
    assert "Title with newline" in p
    assert len(p) < 1200
    assert "(none)" in build_relevance_prompt("Dune", "T", "")
