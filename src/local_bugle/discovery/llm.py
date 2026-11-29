"""LLM backends (Strategy, design §4.1 "LLM Backend Interface").

``LLMBackend.complete(prompt, max_tokens) -> LLMResponse`` is used identically
by the RelevanceEngine and the ChapterComposer. Concrete backends:

* :class:`ClaudeBackend` — Anthropic Messages API (``POST /v1/messages``).
* :class:`ClaudeCodeBackend` — Claude through the locally installed Claude Code
  CLI in headless mode (``claude -p``), authenticated with a Claude
  *subscription* (``claude setup-token`` OAuth token or ``claude login``) for
  users who have no API key.
* :class:`OpenAICompatibleBackend` — any OpenAI-compatible
  ``POST {base_url}/chat/completions`` endpoint, which covers self-hosted /
  local models (Ollama, llama.cpp, vLLM, LM Studio, ...).

The HTTP backends compute ``cost_usd`` from configurable per-million-token prices and
report token usage so the AIBudgetTracker can enforce ceilings. The API key is
held only by the one backend instance it was resolved for (SRS-BU-UBR-04), and
requests contain nothing but the caller's prompt — no system prompt carrying
host, network or run metadata (SRS-BU-UBR-03).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from local_bugle.config import ConfigError, LLMSettings, Settings, resolve_secret
from local_bugle.models import LLMResponse

__all__ = [
    "ANTHROPIC_API_URL",
    "ANTHROPIC_VERSION",
    "CLAUDE_CODE_SYSTEM_PROMPT",
    "ClaudeBackend",
    "ClaudeCodeBackend",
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


#: Replaces Claude Code's default system prompt, which would otherwise carry the
#: host's working directory, platform, OS version and date (SRS-BU-UBR-03).
CLAUDE_CODE_SYSTEM_PROMPT = (
    "Follow the user's instructions and reply with only the requested output."
)

#: Env vars that would make the CLI bill an API key instead of the subscription,
#: or route it elsewhere; never passed to the subprocess.
_CLAUDE_CODE_STRIPPED_ENV = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
    }
)
_SECRETISH = re.compile(r"(sk-ant-[A-Za-z0-9_\-]+|[A-Za-z0-9_\-]{40,})")

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class ClaudeCodeBackend(LLMBackend):
    """Claude via the Claude Code CLI in headless (``-p``) mode.

    Lets Claude *subscription* users, who cannot get an API key, run the
    pipeline. Each call is one isolated, single-turn, tool-less CLI session:

    * the default system prompt is replaced (no host/cwd/OS metadata);
    * built-in tools, MCP servers, settings files, slash commands and session
      persistence are all disabled, and it runs in an empty temp directory so
      no ``CLAUDE.md`` is discovered;
    * the prompt is sent on stdin (never in argv, so it is not visible in ``ps``);
    * ``ANTHROPIC_API_KEY`` and friends are stripped from the child's environment
      so usage is charged to the subscription, not silently to an API key.

    ``--bare`` is deliberately *not* used: it disables OAuth/subscription auth.
    ``cost_usd`` is the CLI's reported ``total_cost_usd`` (the API-equivalent
    cost), so budget ceilings still throttle subscription usage.
    """

    def __init__(
        self,
        *,
        model: str,
        cli_path: str = "claude",
        oauth_token: str | None = None,
        timeout_seconds: float = 60.0,
        runner: Runner | None = None,
        base_environ: Mapping[str, str] | None = None,
    ) -> None:
        if not model:
            raise ValueError("model is required")
        if not cli_path:
            raise ValueError("cli_path is required")
        self.model = model
        self.cli_path = cli_path
        self.timeout_seconds = float(timeout_seconds)
        self._oauth_token = oauth_token or None
        self._runner: Runner = runner or subprocess.run
        self._base_environ = base_environ

    def command(self) -> list[str]:
        """The argv for one call (the prompt itself goes on stdin)."""
        return [
            self.cli_path,
            "--print",
            "--output-format",
            "json",
            "--model",
            self.model,
            "--system-prompt",
            CLAUDE_CODE_SYSTEM_PROMPT,
            "--tools",
            "",
            "--strict-mcp-config",
            "--setting-sources",
            "",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--max-turns",
            "1",
        ]

    def child_env(self, max_tokens: int) -> dict[str, str]:
        """Environment for the CLI: the parent's, minus API-key routing, plus auth."""
        base = os.environ if self._base_environ is None else self._base_environ
        env = {k: v for k, v in base.items() if k not in _CLAUDE_CODE_STRIPPED_ENV}
        if self._oauth_token:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = self._oauth_token
        env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(max(1, int(max_tokens)))
        env["DISABLE_AUTOUPDATER"] = "1"
        env["DISABLE_TELEMETRY"] = "1"
        env["DISABLE_ERROR_REPORTING"] = "1"
        return env

    def _scrub(self, text: str) -> str:
        if self._oauth_token:
            text = text.replace(self._oauth_token, "***")
        text = _SECRETISH.sub("***", text)
        text = " ".join(text.split())
        return text[-300:]

    def complete(self, prompt: str, max_tokens: int) -> LLMResponse:
        name = type(self).__name__
        with tempfile.TemporaryDirectory(prefix="local-bugle-llm-") as workdir:
            try:
                proc = self._runner(
                    self.command(),
                    input=prompt,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_seconds,
                    cwd=workdir,
                    env=self.child_env(max_tokens),
                    check=False,
                )
            except FileNotFoundError as exc:
                raise LLMBackendError(
                    f"{name}: Claude Code CLI {self.cli_path!r} not found"
                ) from exc
            except subprocess.TimeoutExpired as exc:
                raise LLMBackendError(
                    f"{name}: CLI timed out after {self.timeout_seconds:g}s"
                ) from exc
            except OSError as exc:
                raise LLMBackendError(f"{name}: could not start CLI: {exc}") from exc

        try:
            data = json.loads(proc.stdout or "")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            detail = self._scrub(proc.stderr or proc.stdout or "")
            if proc.returncode != 0:
                raise LLMBackendError(f"{name}: CLI exited {proc.returncode}: {detail}")
            raise LLMBackendError(f"{name}: CLI returned invalid JSON")
        subtype = str(data.get("subtype", "success"))
        if data.get("is_error") or subtype != "success":
            parts = [subtype] if subtype != "success" else []
            if data.get("result"):
                parts.append(str(data["result"]))
            detail = self._scrub(": ".join(parts) or "error")
            raise LLMBackendError(f"{name}: CLI reported an error: {detail}")
        text = data.get("result")
        if not isinstance(text, str):
            raise LLMBackendError(f"{name}: CLI response has no result text")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        input_tokens = (
            _int(usage.get("input_tokens"))
            + _int(usage.get("cache_creation_input_tokens"))
            + _int(usage.get("cache_read_input_tokens"))
        )
        try:
            cost = max(0.0, float(data.get("total_cost_usd") or 0.0))
        except (TypeError, ValueError):
            cost = 0.0
        return LLMResponse(
            text=text.strip(),
            input_tokens=input_tokens,
            output_tokens=_int(usage.get("output_tokens")),
            cost_usd=cost,
        )

    def __repr__(self) -> str:  # never include the token
        return f"{type(self).__name__}(model={self.model!r}, cli_path={self.cli_path!r})"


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
    Claude Code is selected and its CLI is not installed, or an
    OpenAI-compatible backend has no ``base_url``.
    """
    if isinstance(settings, Settings):
        env_file = env_file or (str(settings.env_file) if settings.env_file else None)
        llm = settings.llm
    else:
        llm = settings
    if llm.backend == "claude_code":
        # Subscription auth: api_key_env is ignored; the OAuth token is optional
        # (without it the CLI uses an existing `claude login` session).
        if shutil.which(llm.cli_path) is None:
            raise ConfigError(
                f"claude_code backend: Claude Code CLI {llm.cli_path!r} not found on PATH"
            )
        token = resolve_secret(llm.oauth_token_env, env_file=env_file, environ=environ)
        return ClaudeCodeBackend(
            model=llm.model,
            cli_path=llm.cli_path,
            oauth_token=token,
            timeout_seconds=llm.timeout_seconds,
        )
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
