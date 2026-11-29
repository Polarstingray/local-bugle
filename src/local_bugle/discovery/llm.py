"""LLM backends (Strategy, design §4.1 "LLM Backend Interface").

``LLMBackend.complete(prompt, max_tokens) -> LLMResponse`` is used identically
by the RelevanceEngine and the ChapterComposer. Concrete backends:

* :class:`ClaudeBackend` — Anthropic Messages API (``POST /v1/messages``).
* :class:`OpenAICompatibleBackend` — any OpenAI-compatible
  ``POST {base_url}/chat/completions`` endpoint, which covers self-hosted /
  local models (Ollama, llama.cpp, vLLM, LM Studio, ...).

Both compute ``cost_usd`` from configurable per-million-token prices and
report token usage so the AIBudgetTracker can enforce ceilings. The API key is
held only by the one backend instance it was resolved for (SRS-BU-UBR-04), and
requests contain nothing but the caller's prompt — no system prompt carrying
host, network or run metadata (SRS-BU-UBR-03).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any

import httpx

from local_bugle.config import ConfigError, LLMSettings, Settings, resolve_secret
from local_bugle.models import LLMResponse

__all__ = [
    "ANTHROPIC_API_URL",
    "ANTHROPIC_VERSION",
    "ClaudeBackend",
    "LLMBackend",
    "LLMBackendError",
    "OpenAICompatibleBackend",
    "build_llm_backend",
    "compute_cost",
]

ANTHROPIC_API_URL = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"
USER_AGENT = "LocalBugle/0.1 (+self-hosted)"


class LLMBackendError(RuntimeError):
    """The backend could not be reached or returned an unusable response."""


def compute_cost(
    input_tokens: int, output_tokens: int, input_cost_per_mtok: float, output_cost_per_mtok: float
) -> float:
    """USD cost of one call from per-million-token prices."""
    return (input_tokens * input_cost_per_mtok + output_tokens * output_cost_per_mtok) / 1_000_000


def _int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


class LLMBackend(ABC):
    """Abstract LLM backend (Strategy)."""

    model: str = ""

    @abstractmethod
    def complete(self, prompt: str, max_tokens: int) -> LLMResponse:
        """Send ``prompt`` as a single user message; raise :class:`LLMBackendError` on failure."""

    def close(self) -> None:  # noqa: B027  # pragma: no cover - optional hook
        """Release resources."""


class _HttpLLMBackend(LLMBackend):
    def __init__(
        self,
        *,
        model: str,
        input_cost_per_mtok: float = 0.0,
        output_cost_per_mtok: float = 0.0,
        timeout_seconds: float = 60.0,
        client: httpx.Client | None = None,
    ) -> None:
        if not model:
            raise ValueError("model is required")
        self.model = model
        self.input_cost_per_mtok = float(input_cost_per_mtok)
        self.output_cost_per_mtok = float(output_cost_per_mtok)
        self.timeout_seconds = float(timeout_seconds)
        self._client = client
        self._owned: httpx.Client | None = None

    def _http(self) -> httpx.Client:
        if self._client is not None:
            return self._client
        if self._owned is None:
            self._owned = httpx.Client(
                timeout=self.timeout_seconds, headers={"User-Agent": USER_AGENT}
            )
        return self._owned

    def _post(self, url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        try:
            response = self._http().post(url, json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            raise LLMBackendError(f"{type(self).__name__} HTTP {exc.response.status_code}") from exc
        except httpx.HTTPError as exc:
            raise LLMBackendError(f"{type(self).__name__} request failed: {exc}") from exc
        except ValueError as exc:
            raise LLMBackendError(f"{type(self).__name__} returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise LLMBackendError(f"{type(self).__name__} returned a non-object response")
        return data

    def _response(self, text: str, input_tokens: int, output_tokens: int) -> LLMResponse:
        return LLMResponse(
            text=text,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=compute_cost(
                input_tokens, output_tokens, self.input_cost_per_mtok, self.output_cost_per_mtok
            ),
        )

    def close(self) -> None:
        if self._owned is not None:
            self._owned.close()
            self._owned = None

    def __repr__(self) -> str:  # never include the key
        return f"{type(self).__name__}(model={self.model!r})"


class ClaudeBackend(_HttpLLMBackend):
    """Claude via the Anthropic Messages API."""

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "claude-sonnet-5-5",
        base_url: str = ANTHROPIC_API_URL,
        anthropic_version: str = ANTHROPIC_VERSION,
        input_cost_per_mtok: float = 3.0,
        output_cost_per_mtok: float = 15.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            model=model,
            input_cost_per_mtok=input_cost_per_mtok,
            output_cost_per_mtok=output_cost_per_mtok,
            **kwargs,
        )
        if not api_key:
            raise ValueError("Anthropic API key is required")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.anthropic_version = anthropic_version

    def complete(self, prompt: str, max_tokens: int) -> LLMResponse:
        data = self._post(
            f"{self.base_url}/v1/messages",
            {
                "model": self.model,
                "max_tokens": int(max_tokens),
                "messages": [{"role": "user", "content": prompt}],
            },
            {
                "x-api-key": self._api_key,
                "anthropic-version": self.anthropic_version,
                "content-type": "application/json",
            },
        )
        blocks = data.get("content")
        if not isinstance(blocks, list):
            raise LLMBackendError("ClaudeBackend response has no content")
        text = "".join(
            str(b.get("text", ""))
            for b in blocks
            if isinstance(b, dict) and b.get("type") == "text"
        )
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return self._response(
            text.strip(), _int(usage.get("input_tokens")), _int(usage.get("output_tokens"))
        )


class OpenAICompatibleBackend(_HttpLLMBackend):
    """Any OpenAI-compatible chat-completions endpoint (cloud or local)."""

    def __init__(
        self,
        base_url: str,
        *,
        model: str,
        api_key: str | None = None,
        input_cost_per_mtok: float = 0.0,
        output_cost_per_mtok: float = 0.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            model=model,
            input_cost_per_mtok=input_cost_per_mtok,
            output_cost_per_mtok=output_cost_per_mtok,
            **kwargs,
        )
        if not base_url:
            raise ValueError("base_url is required for an OpenAI-compatible backend")
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key or None

    def complete(self, prompt: str, max_tokens: int) -> LLMResponse:
        headers = {"content-type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        data = self._post(
            f"{self.base_url}/chat/completions",
            {
                "model": self.model,
                "max_tokens": int(max_tokens),
                "messages": [{"role": "user", "content": prompt}],
            },
            headers,
        )
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise LLMBackendError("OpenAICompatibleBackend response has no choices")
        message = choices[0].get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if content is None:
            content = choices[0].get("text", "")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return self._response(
            str(content or "").strip(),
            _int(usage.get("prompt_tokens")),
            _int(usage.get("completion_tokens")),
        )


def build_llm_backend(
    settings: Settings | LLMSettings,
    *,
    environ: Mapping[str, str] | None = None,
    env_file: str | None = None,
    client: httpx.Client | None = None,
) -> LLMBackend:
    """Build the configured backend, resolving its key from the environment.

    Raises :class:`ConfigError` if Claude is selected and no key is available,
    or an OpenAI-compatible backend has no ``base_url``.
    """
    if isinstance(settings, Settings):
        env_file = env_file or (str(settings.env_file) if settings.env_file else None)
        llm = settings.llm
    else:
        llm = settings
    key = resolve_secret(llm.api_key_env, env_file=env_file, environ=environ)
    common: dict[str, Any] = {
        "model": llm.model,
        "input_cost_per_mtok": llm.input_cost_per_mtok,
        "output_cost_per_mtok": llm.output_cost_per_mtok,
        "timeout_seconds": llm.timeout_seconds,
        "client": client,
    }
    if llm.backend == "claude":
        if not key:
            raise ConfigError(f"Claude backend needs an API key in env var {llm.api_key_env}")
        return ClaudeBackend(key, base_url=llm.base_url or ANTHROPIC_API_URL, **common)
    if llm.backend == "openai_compatible":
        if not llm.base_url:
            raise ConfigError("openai_compatible backend requires llm.base_url")
        return OpenAICompatibleBackend(llm.base_url, api_key=key, **common)
    raise ConfigError(f"unknown LLM backend {llm.backend!r}")  # pragma: no cover
