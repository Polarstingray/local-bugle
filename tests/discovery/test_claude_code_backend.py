"""ClaudeCodeBackend: Claude via the Claude Code CLI with subscription auth."""

import json
import os
import subprocess

import pytest

from local_bugle.config import ConfigError, Settings
from local_bugle.discovery import llm as llm_mod
from local_bugle.discovery.llm import (
    CLAUDE_CODE_SYSTEM_PROMPT,
    ClaudeCodeBackend,
    LLMBackendError,
    build_llm_backend,
)

OK = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": " ok \n",
    "total_cost_usd": 0.0123,
    "usage": {
        "input_tokens": 2,
        "cache_creation_input_tokens": 600,
        "cache_read_input_tokens": 30,
        "output_tokens": 4,
    },
}


class FakeRunner:
    def __init__(self, stdout="", stderr="", returncode=0, exc=None):
        self.stdout, self.stderr, self.returncode, self.exc = stdout, stderr, returncode, exc
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        # The temp working directory exists, and is empty, while the CLI runs.
        assert os.path.isdir(kwargs["cwd"]) and os.listdir(kwargs["cwd"]) == []
        if self.exc is not None:
            raise self.exc
        return subprocess.CompletedProcess(args, self.returncode, self.stdout, self.stderr)


def _backend(runner, **kw):
    base = {"PATH": "/usr/bin", "HOME": "/data", "ANTHROPIC_API_KEY": "sk-ant-should-not-leak",
            "ANTHROPIC_BASE_URL": "http://elsewhere", "LANG": "C.UTF-8"}  # fmt: skip
    return ClaudeCodeBackend(model="claude-sonnet-5-5", runner=runner, base_environ=base, **kw)


def test_request_shape_and_parsing():
    runner = FakeRunner(stdout=json.dumps(OK))
    resp = _backend(runner, oauth_token="oat-secret", timeout_seconds=90).complete("the prompt", 77)

    args, kw = runner.calls[0]
    assert args[0] == "claude"
    assert "--bare" not in args  # --bare would disable subscription (OAuth) auth
    assert args[args.index("--output-format") + 1] == "json"
    assert args[args.index("--model") + 1] == "claude-sonnet-5-5"
    assert args[args.index("--system-prompt") + 1] == CLAUDE_CODE_SYSTEM_PROMPT
    assert args[args.index("--tools") + 1] == ""
    assert args[args.index("--setting-sources") + 1] == ""
    assert args[args.index("--max-turns") + 1] == "1"
    for flag in ("--print", "--strict-mcp-config", "--no-session-persistence",
                 "--disable-slash-commands"):  # fmt: skip
        assert flag in args
    # Prompt only on stdin, never in argv.
    assert kw["input"] == "the prompt" and "the prompt" not in args
    assert kw["timeout"] == 90 and kw["check"] is False
    assert os.path.realpath(kw["cwd"]) != os.path.realpath(os.getcwd())
    assert not os.path.exists(kw["cwd"])  # cleaned up afterwards

    env = kw["env"]
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_BASE_URL" not in env
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oat-secret"
    assert env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "77"
    assert env["HOME"] == "/data" and env["PATH"] == "/usr/bin"

    assert resp.text == "ok"
    assert (resp.input_tokens, resp.output_tokens) == (632, 4)
    assert resp.cost_usd == pytest.approx(0.0123)


def test_without_token_uses_existing_login():
    runner = FakeRunner(stdout=json.dumps(OK))
    _backend(runner).complete("p", 5)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in runner.calls[0][1]["env"]


def test_repr_hides_token():
    b = _backend(FakeRunner(), oauth_token="oat-secret")
    assert "oat-secret" not in repr(b)


@pytest.mark.parametrize(
    ("runner", "match"),
    [
        (FakeRunner(exc=FileNotFoundError()), "not found"),
        (FakeRunner(exc=subprocess.TimeoutExpired("claude", 60)), "timed out"),
        (FakeRunner(exc=PermissionError("denied")), "could not start"),
        (FakeRunner(returncode=1, stderr="Invalid API key · oat-secret"), "exited 1"),
        (FakeRunner(stdout="not json"), "invalid JSON"),
        (
            FakeRunner(stdout=json.dumps({**OK, "is_error": True, "result": "Not logged in"})),
            "Not logged in",
        ),  # fmt: skip
        (FakeRunner(stdout=json.dumps({**OK, "subtype": "error_max_turns"})), "error_max_turns"),
        (FakeRunner(stdout=json.dumps({**OK, "result": None})), "no result"),
    ],
)
def test_errors(runner, match):
    with pytest.raises(LLMBackendError, match=match) as info:
        _backend(runner, oauth_token="oat-secret").complete("p", 5)
    assert "oat-secret" not in str(info.value)


def test_missing_usage_and_cost_are_zero():
    runner = FakeRunner(stdout=json.dumps({"subtype": "success", "result": "hi"}))
    resp = _backend(runner).complete("p", 5)
    assert resp.text == "hi" and resp.total_tokens == 0 and resp.cost_usd == 0


def test_factory(monkeypatch):
    monkeypatch.setattr(llm_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    s = Settings(llm={"backend": "claude_code", "model": "claude-haiku-5-5",
                      "cli_path": "my-claude", "timeout_seconds": 120})  # fmt: skip
    # api_key_env (default ANTHROPIC_API_KEY) is not required for this backend.
    b = build_llm_backend(s, environ={"CLAUDE_CODE_OAUTH_TOKEN": "oat-x"})
    assert isinstance(b, ClaudeCodeBackend)
    assert (b.model, b.cli_path, b.timeout_seconds) == ("claude-haiku-5-5", "my-claude", 120)
    assert b._oauth_token == "oat-x"

    b = build_llm_backend(s, environ={})
    assert b._oauth_token is None

    s = Settings(llm={"backend": "claude_code", "oauth_token_env": "MY_TOK"})
    assert build_llm_backend(s.llm, environ={"MY_TOK": "t"})._oauth_token == "t"

    monkeypatch.setattr(llm_mod.shutil, "which", lambda name: None)
    with pytest.raises(ConfigError, match="not found"):
        build_llm_backend(s, environ={})


def test_constructor_validation():
    with pytest.raises(ValueError):
        ClaudeCodeBackend(model="")
    with pytest.raises(ValueError):
        ClaudeCodeBackend(model="m", cli_path="")
