from __future__ import annotations

import pytest

from local_bugle.discovery.llm import LLMBackend
from local_bugle.models import GenerationRun, LLMResponse
from local_bugle.persistence import StateStore


class FakeLLM(LLMBackend):
    """Records prompts; replies from a callable or a fixed text, with fixed cost."""

    model = "fake"

    def __init__(self, reply="80", *, cost=0.01, input_tokens=100, output_tokens=5):
        self.reply = reply
        self.cost = cost
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.prompts: list[str] = []

    def complete(self, prompt: str, max_tokens: int) -> LLMResponse:
        self.prompts.append(prompt)
        text = self.reply(prompt) if callable(self.reply) else self.reply
        return LLMResponse(text, self.input_tokens, self.output_tokens, self.cost)


@pytest.fixture
def store():
    s = StateStore(":memory:")
    yield s
    s.close()


@pytest.fixture
def run(store):
    r = GenerationRun()
    store.create_run(r)
    return r


@pytest.fixture
def fake_llm():
    return FakeLLM()
