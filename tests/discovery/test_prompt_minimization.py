"""SRS-BU-UBR-03: prompts carry only interest/article content, never host/run metadata."""

import getpass
import os
import socket

import httpx
import respx
from conftest import FakeLLM

from local_bugle.composition.composer import ChapterComposer
from local_bugle.config import CompositionPolicy
from local_bugle.discovery.budget import AIBudgetTracker
from local_bugle.discovery.relevance import RelevanceEngine
from local_bugle.models import Article, Interest

ARTICLE_HOST = "news.example-paper.org"


def _forbidden(run, store_path, tmp_path):
    items = {
        run.run_id,
        socket.gethostname(),
        os.getcwd(),
        str(tmp_path),
        str(store_path),
        ARTICLE_HOST,
        "http://",
        "https://",
        "127.0.0.1",
        "searxng",
        "local_bugle.db",
    }
    try:
        user = getpass.getuser()
        if len(user) > 3:
            items.add(user)
    except Exception:  # pragma: no cover
        pass
    return [i for i in items if i]


@respx.mock
def test_relevance_and_composition_prompts_are_content_only(tmp_path):
    from local_bugle.models import GenerationRun
    from local_bugle.persistence import StateStore

    db = tmp_path / "local_bugle.db"
    store = StateStore(db)
    run = GenerationRun()
    store.create_run(run)
    budget = AIBudgetTracker(store, run_id=run.run_id)
    interest = Interest(source_id="plex-1", value="Severance")
    article = Article(
        url=f"https://{ARTICLE_HOST}/tv/severance-finale?id=7",
        title="Severance finale explained",
        snippet="Severance season two ends with a twist for Mark.",
        interest_id=interest.interest_id,
        source_name=ARTICLE_HOST,
    )
    respx.get(article.url).mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/html"},
            html="<html><body><article><p>Severance season two ended on Friday with a "
            "remarkable twist for the innie version of Mark. Fans have spent weeks "
            "debating the meaning of the final scene.</p></article></body></html>",
        )
    )

    relevance_llm = FakeLLM("90")
    RelevanceEngine(relevance_llm, budget, semantic_threshold=0.0).score_all(interest, [article])
    composer_llm = FakeLLM("A summary paragraph.")
    ChapterComposer(composer_llm, budget, CompositionPolicy()).compose(article)

    prompts = relevance_llm.prompts + composer_llm.prompts
    assert len(prompts) == 2
    assert "Severance" in prompts[0] and article.title in prompts[1]
    for prompt in prompts:
        for needle in _forbidden(run, db, tmp_path):
            assert needle not in prompt, f"{needle!r} leaked into prompt"
        assert article.article_id not in prompt
        assert interest.interest_id not in prompt
        assert interest.source_id not in prompt
    store.close()
