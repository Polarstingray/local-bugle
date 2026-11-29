import json

import httpx
import pytest
import respx

from local_bugle.config import ConfigError, Settings
from local_bugle.discovery.llm import (
    ANTHROPIC_API_URL,
    ClaudeBackend,
    LLMBackendError,
    OpenAICompatibleBackend,
    build_llm_backend,
    compute_cost,
)

CLAUDE_URL = f"{ANTHROPIC_API_URL}/v1/messages"
LOCAL = "http://llm.local:11434/v1"


def test_compute_cost():
    assert compute_cost(1_000_000, 0, 3.0, 15.0) == pytest.approx(3.0)
    assert compute_cost(1000, 2000, 3.0, 15.0) == pytest.approx(0.003 + 0.03)


@respx.mock
def test_claude_request_and_usage():
    route = respx.post(CLAUDE_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "content": [
                    {"type": "text", "text": " Hello"},
                    {"type": "tool_use", "id": "x"},
                    {"type": "text", "text": " world "},
                ],
                "usage": {"input_tokens": 1000, "output_tokens": 200},
            },
        )
    )
    backend = ClaudeBackend("sk-test", model="claude-sonnet-5-5")
    resp = backend.complete("the prompt", 50)
    req = route.calls.last.request
    assert req.headers["x-api-key"] == "sk-test"
    assert req.headers["anthropic-version"] == "2023-06-01"
    body = json.loads(req.content)
    assert body == {
        "model": "claude-sonnet-5-5",
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "the prompt"}],
    }
    assert resp.text == "Hello world"
    assert (resp.input_tokens, resp.output_tokens, resp.total_tokens) == (1000, 200, 1200)
    assert resp.cost_usd == pytest.approx((1000 * 3 + 200 * 15) / 1e6)
    assert "sk-test" not in repr(backend)


@respx.mock
@pytest.mark.parametrize(
    "response",
    [httpx.Response(529), httpx.Response(200, text="nope"), httpx.Response(200, json={})],
)
def test_claude_errors(response):
    respx.post(CLAUDE_URL).mock(return_value=response)
    with pytest.raises(LLMBackendError):
        ClaudeBackend("k").complete("p", 5)


@respx.mock
def test_openai_compatible_with_and_without_key():
    route = respx.post(f"{LOCAL}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": " 42 "}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            },
        )
    )
    local = OpenAICompatibleBackend(LOCAL + "/", model="llama3", input_cost_per_mtok=1.0,
                                    output_cost_per_mtok=2.0)  # fmt: skip
    resp = local.complete("p", 7)
    req = route.calls.last.request
    assert "Authorization" not in req.headers
    assert json.loads(req.content)["max_tokens"] == 7
    assert json.loads(req.content)["model"] == "llama3"
    assert resp.text == "42"
    assert resp.cost_usd == pytest.approx((10 * 1 + 2 * 2) / 1e6)

    OpenAICompatibleBackend(LOCAL, model="m", api_key="tok").complete("p", 7)
    assert route.calls.last.request.headers["Authorization"] == "Bearer tok"


@respx.mock
def test_openai_compatible_legacy_text_and_missing_usage():
    respx.post(f"{LOCAL}/chat/completions").mock(
        return_value=httpx.Response(200, json={"choices": [{"text": "hi"}]})
    )
    resp = OpenAICompatibleBackend(LOCAL, model="m").complete("p", 7)
    assert resp.text == "hi" and resp.total_tokens == 0 and resp.cost_usd == 0


@respx.mock
def test_openai_compatible_errors():
    route = respx.post(f"{LOCAL}/chat/completions")
    route.mock(return_value=httpx.Response(200, json={"choices": []}))
    with pytest.raises(LLMBackendError):
        OpenAICompatibleBackend(LOCAL, model="m").complete("p", 7)
    route.mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(LLMBackendError):
        OpenAICompatibleBackend(LOCAL, model="m").complete("p", 7)


def test_factory():
    s = Settings(llm={"backend": "claude", "api_key_env": "AK", "model": "claude-haiku-5-5"})
    b = build_llm_backend(s, environ={"AK": "x"})
    assert isinstance(b, ClaudeBackend) and b.model == "claude-haiku-5-5"
    b.close()
    with pytest.raises(ConfigError, match="AK"):
        build_llm_backend(s, environ={})

    llm = {"backend": "openai_compatible", "base_url": LOCAL, "api_key_env": None}
    s = Settings(llm={**llm, "model": "llama3", "input_cost_per_mtok": 0})
    b = build_llm_backend(s.llm, environ={})
    assert isinstance(b, OpenAICompatibleBackend) and b.base_url == LOCAL

    with pytest.raises(ConfigError, match="base_url"):
        build_llm_backend(Settings(llm={"backend": "openai_compatible"}), environ={})


def test_constructor_validation():
    with pytest.raises(ValueError):
        ClaudeBackend("")
    with pytest.raises(ValueError):
        OpenAICompatibleBackend("", model="m")
    with pytest.raises(ValueError):
        OpenAICompatibleBackend(LOCAL, model="")
