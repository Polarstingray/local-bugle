"""Discovery & Relevance.

ArticleDiscoverer, SearchProvider, RelevanceEngine, AIBudgetTracker, LLMBackend.
"""

from local_bugle.discovery.budget import AIBudgetTracker, BudgetExhausted
from local_bugle.discovery.discoverer import (
    ArticleDiscoverer,
    DiscoveryCancelled,
    build_query,
    normalize_url,
)
from local_bugle.discovery.llm import (
    ClaudeBackend,
    ClaudeCodeBackend,
    LLMBackend,
    LLMBackendError,
    OpenAICompatibleBackend,
    build_llm_backend,
    compute_cost,
)
from local_bugle.discovery.relevance import (
    Embedder,
    HashingEmbedder,
    RelevanceEngine,
    build_relevance_prompt,
    cosine_similarity,
    parse_llm_score,
)
from local_bugle.discovery.search import (
    BraveSearchProvider,
    SearchProvider,
    SearchProviderError,
    SearxngProvider,
    build_search_provider,
)

__all__ = [
    "AIBudgetTracker",
    "ArticleDiscoverer",
    "BraveSearchProvider",
    "BudgetExhausted",
    "ClaudeBackend",
    "ClaudeCodeBackend",
    "DiscoveryCancelled",
    "Embedder",
    "HashingEmbedder",
    "LLMBackend",
    "LLMBackendError",
    "OpenAICompatibleBackend",
    "RelevanceEngine",
    "SearchProvider",
    "SearchProviderError",
    "SearxngProvider",
    "build_llm_backend",
    "build_query",
    "build_relevance_prompt",
    "build_search_provider",
    "compute_cost",
    "cosine_similarity",
    "normalize_url",
    "parse_llm_score",
]
