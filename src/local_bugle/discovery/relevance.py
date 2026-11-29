"""RelevanceEngine: two-stage relevance scoring (design §5.3, resolved decision §8.1).

Stage 1 — semantic similarity of every candidate to the interest, via a small
:class:`Embedder` interface. The default :class:`HashingEmbedder` is a
dependency-free hashed bag-of-words (unigrams + bigrams, sublinear TF, optional
IDF fitted on the candidate pool) with cosine similarity: no model download,
no GPU (NFR-02).

Stage 2 — an LLM-judged pass on only the top-K candidates per interest that
cleared the semantic threshold. ``AIBudgetTracker.check_ceiling()`` is called
before every LLM call; once it reports the ceiling reached, every remaining
top-K candidate is marked ``SKIPPED`` (no cheaper fallback, Scenario 3) while
already-judged articles keep their verdicts.

Decisions per candidate (``Article.relevance_score`` / ``Article.decision``):

* semantic score < ``semantic_threshold`` -> EXCLUDED (score = semantic score)
* cleared the threshold but not in the top-K -> EXCLUDED (score = semantic)
* top-K, judged by the LLM -> INCLUDED if LLM score >= ``include_threshold``
  (score = LLM score, 0..1), else EXCLUDED
* top-K, budget exhausted -> SKIPPED (score = semantic)
* with ``llm_top_k == 0`` the semantic score is the final score.

At most ``max_articles_per_interest`` articles are INCLUDED per interest (the
best scores win; the rest become EXCLUDED).

Prompts (SRS-BU-UBR-03) are built by :func:`build_relevance_prompt` from only
the interest text and the article's title and snippet — never URLs, host,
network, path or run metadata.
"""

from __future__ import annotations

import logging
import math
import re
import zlib
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence

from local_bugle.config import Settings
from local_bugle.discovery.budget import AIBudgetTracker, BudgetExhausted
from local_bugle.discovery.llm import LLMBackend, LLMBackendError
from local_bugle.models import Article, ArticleDecision, Interest

__all__ = [
    "Embedder",
    "HashingEmbedder",
    "RelevanceEngine",
    "Vector",
    "build_relevance_prompt",
    "cosine_similarity",
    "parse_llm_score",
    "tokenize",
]

log = logging.getLogger(__name__)

#: Sparse (``{index: weight}``) or dense vector.
Vector = Mapping[int, float] | Sequence[float]

_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
_STOPWORDS = frozenset(
    """a an and are as at be been but by for from has have he her his i in is it its
    of on or our she that the their them they this to was we were what when where which
    who will with you your new news says said after over into about than then more most
    also just how why all can one two out up""".split()  # noqa: SIM905
)


def tokenize(text: str) -> list[str]:
    """Lower-cased word tokens without stopwords; trailing plural ``s`` folded."""
    tokens: list[str] = []
    for raw in _TOKEN.findall(text.casefold()):
        if raw in _STOPWORDS or (len(raw) < 2 and not raw.isdigit()):
            continue
        if len(raw) > 3 and raw.endswith("s") and not raw.endswith("ss"):
            raw = raw[:-1]
        tokens.append(raw)
    return tokens


def cosine_similarity(a: Vector, b: Vector) -> float:
    """Cosine similarity of two sparse or dense vectors, clamped to ``[0, 1]``."""
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        if len(a) > len(b):
            a, b = b, a
        dot = sum(w * b.get(k, 0.0) for k, w in a.items())
        na = math.sqrt(sum(w * w for w in a.values()))
        nb = math.sqrt(sum(w * w for w in b.values()))
    else:
        va = _dense(a)
        vb = _dense(b)
        if len(va) != len(vb):
            raise ValueError("dense vectors must have equal length")
        dot = sum(x * y for x, y in zip(va, vb, strict=True))
        na = math.sqrt(sum(x * x for x in va))
        nb = math.sqrt(sum(y * y for y in vb))
    if na == 0 or nb == 0:
        return 0.0
    return max(0.0, min(1.0, dot / (na * nb)))


def _dense(v: Vector) -> list[float]:
    if isinstance(v, Mapping):
        raise TypeError("cannot compare a sparse vector with a dense one")
    return [float(x) for x in v]


class Embedder(ABC):
    """Text -> vector, for the semantic stage. Swap in a real embedding model if desired."""

    def fit(self, texts: Iterable[str]) -> None:  # noqa: B027 - optional hook
        """Optionally adapt to the candidate pool (e.g. IDF weights). Default: no-op."""

    @abstractmethod
    def embed(self, text: str) -> Vector:
        """Return a sparse ``{index: weight}`` mapping or a dense sequence."""

    def similarity(self, a: str, b: str) -> float:
        return cosine_similarity(self.embed(a), self.embed(b))


class HashingEmbedder(Embedder):
    """Hashed bag-of-words (unigrams + bigrams) with sublinear TF and optional IDF.

    Hashing uses CRC32 so vectors are stable across processes (unlike ``hash``).
    """

    def __init__(self, dimensions: int = 1 << 18, *, bigrams: bool = True) -> None:
        if dimensions < 2:
            raise ValueError("dimensions must be >= 2")
        self.dimensions = int(dimensions)
        self.bigrams = bigrams
        self._idf: dict[int, float] | None = None
        self._default_idf = 1.0

    def _features(self, text: str) -> list[int]:
        tokens = tokenize(text)
        feats = list(tokens)
        if self.bigrams:
            feats.extend(f"{a} {b}" for a, b in zip(tokens, tokens[1:], strict=False))
        return [zlib.crc32(f.encode("utf-8")) % self.dimensions for f in feats]

    def fit(self, texts: Iterable[str]) -> None:
        docs = [set(self._features(t)) for t in texts]
        n = len(docs)
        if n == 0:
            self._idf = None
            return
        df: Counter[int] = Counter()
        for d in docs:
            df.update(d)
        # Smoothed IDF (always > 0, so features unseen in the pool still count).
        self._idf = {k: math.log((1 + n) / (1 + c)) + 1.0 for k, c in df.items()}
        self._default_idf = math.log(1 + n) + 1.0

    def embed(self, text: str) -> dict[int, float]:
        counts = Counter(self._features(text))
        vec: dict[int, float] = {}
        for idx, count in counts.items():
            weight = 1.0 + math.log(count)
            if self._idf is not None:
                weight *= self._idf.get(idx, self._default_idf)
            vec[idx] = weight
        return vec


#: Characters of snippet sent to the LLM judge (keeps prompts small and cheap).
SNIPPET_PROMPT_CHARS = 600


def _one_line(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_relevance_prompt(interest_text: str, title: str, snippet: str) -> str:
    """The stage-2 judging prompt: interest text + article title/snippet only."""
    return (
        "Rate how relevant the news article below is to a reader interested in the "
        "given topic. Reply with only an integer from 0 (unrelated) to 100 (clearly "
        "about the topic).\n\n"
        f"Topic: {_one_line(interest_text, 200)}\n"
        f"Article title: {_one_line(title, 300)}\n"
        f"Article snippet: {_one_line(snippet, SNIPPET_PROMPT_CHARS) or '(none)'}\n\n"
        "Score:"
    )


_NUMBER = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(%|/\s*(?:100|10)\b)?")


def parse_llm_score(text: str) -> float | None:
    """Parse the judge's reply into ``[0, 1]``; ``None`` if no number is present.

    Accepts ``"85"``, ``"85/100"``, ``"8/10"``, ``"0.85"``, ``"85%"``.
    """
    match = _NUMBER.search(text or "")
    if not match:
        return None
    raw = match.group(1)
    value = float(raw)
    suffix = (match.group(2) or "").replace(" ", "")
    if suffix == "/10":
        value /= 10
    elif suffix in ("/100", "%") or "." not in raw or value > 1:
        # The prompt asks for an integer 0-100; only a decimal <= 1 is a fraction.
        value /= 100
    return max(0.0, min(1.0, value))


class RelevanceEngine:
    """Two-stage scorer: cheap semantic pass, then LLM judgment for the top-K only."""

    def __init__(
        self,
        llm: LLMBackend | None,
        budget: AIBudgetTracker | None,
        *,
        embedder: Embedder | None = None,
        semantic_threshold: float = 0.1,
        llm_top_k: int = 3,
        include_threshold: float = 0.5,
        max_articles_per_interest: int = 2,
        llm_max_tokens: int = 8,
    ) -> None:
        if llm_top_k < 0:
            raise ValueError("llm_top_k must be >= 0")
        if max_articles_per_interest < 1:
            raise ValueError("max_articles_per_interest must be >= 1")
        if llm_top_k > 0 and (llm is None or budget is None):
            raise ValueError("an LLM backend and budget tracker are required when llm_top_k > 0")
        self.llm = llm
        self.budget = budget
        self.embedder = embedder or HashingEmbedder()
        self.semantic_threshold = float(semantic_threshold)
        self.llm_top_k = int(llm_top_k)
        self.include_threshold = float(include_threshold)
        self.max_articles_per_interest = int(max_articles_per_interest)
        self.llm_max_tokens = int(llm_max_tokens)

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        llm: LLMBackend | None,
        budget: AIBudgetTracker | None,
        *,
        embedder: Embedder | None = None,
    ) -> RelevanceEngine:
        r = settings.relevance
        return cls(
            llm,
            budget,
            embedder=embedder,
            semantic_threshold=r.semantic_threshold,
            llm_top_k=r.llm_top_k,
            include_threshold=r.include_threshold,
            max_articles_per_interest=r.max_articles_per_interest,
        )

    # -- stage 1 -------------------------------------------------------------------

    @staticmethod
    def _article_text(article: Article) -> str:
        return f"{article.title}. {article.snippet}"

    def semantic_score(self, article: Article, interest: Interest) -> float:
        """Stage 1 only: cosine similarity of interest text vs. title + snippet."""
        return self.embedder.similarity(interest.value, self._article_text(article))

    # -- stage 2 -------------------------------------------------------------------

    def llm_score(self, article: Article, interest: Interest) -> float:
        """Stage 2 only: one budget-checked LLM judgment, in ``[0, 1]``.

        Raises :class:`BudgetExhausted` if the ceiling is reached (no call is made)
        and :class:`LLMBackendError` if the backend fails or replies without a score.
        """
        if self.llm is None or self.budget is None:
            raise LLMBackendError("no LLM backend configured")
        self.budget.ensure_available()
        prompt = build_relevance_prompt(interest.value, article.title, article.snippet)
        response = self.llm.complete(prompt, self.llm_max_tokens)
        self.budget.record_usage(response.total_tokens, response.cost_usd)
        value = parse_llm_score(response.text)
        if value is None:
            raise LLMBackendError("LLM relevance reply contained no score")
        return value

    # -- public API ----------------------------------------------------------------

    def score(self, article: Article, interest: Interest) -> float:
        """Score one article: semantic pass, then the LLM if it clears the threshold.

        Returns the semantic score when it is below ``semantic_threshold`` or when
        ``llm_top_k == 0``; otherwise the LLM score. Raises :class:`BudgetExhausted`
        when an LLM judgment is needed but the budget is exhausted (the caller marks
        the article SKIPPED). Does not modify ``article``.
        """
        semantic = self.semantic_score(article, interest)
        if semantic < self.semantic_threshold or self.llm_top_k == 0:
            return semantic
        return self.llm_score(article, interest)

    def score_all(self, interest: Interest, articles: Sequence[Article]) -> list[Article]:
        """Score every candidate for ``interest``, setting ``relevance_score``/``decision``.

        Returns the same article objects in their original order.
        """
        if not articles:
            return []
        self.embedder.fit([interest.value, *(self._article_text(a) for a in articles)])
        semantic = {a.article_id: self.semantic_score(a, interest) for a in articles}

        passed: list[Article] = []
        for article in articles:
            article.relevance_score = semantic[article.article_id]
            if semantic[article.article_id] < self.semantic_threshold:
                article.decision = ArticleDecision.EXCLUDED
            else:
                passed.append(article)
        passed.sort(key=lambda a: semantic[a.article_id], reverse=True)

        candidates: list[Article] = []  # eligible for inclusion, with final scores set
        if self.llm_top_k == 0:
            candidates = passed
        else:
            top, rest = passed[: self.llm_top_k], passed[self.llm_top_k :]
            for article in rest:
                article.decision = ArticleDecision.EXCLUDED
            for index, article in enumerate(top):
                try:
                    article.relevance_score = self.llm_score(article, interest)
                except BudgetExhausted as exc:
                    log.info(
                        "skipping %d article(s) for interest %s: %s",
                        len(top) - index,
                        interest.interest_id,
                        exc.reason,
                    )
                    for skipped in top[index:]:
                        skipped.decision = ArticleDecision.SKIPPED
                    break
                except LLMBackendError as exc:
                    log.warning("relevance LLM call failed for %s: %s", article.article_id, exc)
                    article.decision = ArticleDecision.EXCLUDED
                    continue
                candidates.append(article)

        candidates.sort(key=lambda a: a.relevance_score or 0.0, reverse=True)
        included = 0
        for article in candidates:
            score = article.relevance_score or 0.0
            if score >= self.include_threshold and included < self.max_articles_per_interest:
                article.decision = ArticleDecision.INCLUDED
                included += 1
            else:
                article.decision = ArticleDecision.EXCLUDED
        return list(articles)
