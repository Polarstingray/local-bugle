import json
from pathlib import Path

import pytest

from local_bugle.config import (
    ConfigError,
    Settings,
    deep_merge,
    env_overrides,
    load_settings,
    read_env_file,
    resolve_secret,
)


def test_defaults_and_derived_paths():
    s = load_settings(environ={})
    assert s.generation_interval == 24
    assert s.paper_retention_days == 30
    assert s.budget.per_run_usd is None and s.budget.per_period_usd is None
    assert s.output_path == Path("data/papers")
    assert s.archive_path == Path("data/archive")
    assert s.database_path == Path("data/local_bugle.db")
    assert s.log_path == Path("data/logs")


@pytest.mark.parametrize(
    ("value", "hours"),
    [("daily", 24), ("bi-daily", 48), ("Weekly", 168), ("6", 6), ("12h", 12), (36, 36)],
)
def test_interval_presets(value, hours):
    assert Settings(generation_interval=value).generation_interval == hours


@pytest.mark.parametrize("value", ["fortnightly", 0, -3])
def test_interval_invalid(value):
    with pytest.raises(ValueError):
        Settings(generation_interval=value)


def test_json_file(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"generation_interval": "weekly", "data_dir": str(tmp_path)}))
    s = load_settings(cfg, environ={})
    assert s.generation_interval == 168
    assert s.archive_path == tmp_path / "archive"


def test_toml_file(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('paper_retention_days = 7\n[budget]\nper_run_usd = 0.5\n[llm]\nmodel = "m"\n')
    s = load_settings(cfg, environ={})
    assert s.paper_retention_days == 7
    assert s.budget.per_run_usd == 0.5
    assert s.llm.model == "m"


def test_yaml_file(tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("search:\n  provider: brave\n  api_key_env: BRAVE_KEY\n")
    s = load_settings(cfg, environ={})
    assert s.search.provider == "brave"
    assert s.search.api_key_env == "BRAVE_KEY"


def test_env_overrides_beat_file(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"generation_interval": 6, "llm": {"model": "file"}}))
    env = {
        "LOCAL_BUGLE_GENERATION_INTERVAL": "bi-daily",
        "LOCAL_BUGLE_LLM__MODEL": "env",
        "LOCAL_BUGLE_BUDGET__PER_PERIOD_USD": "10",
        "LOCAL_BUGLE_API__PORT": "9000",
        "UNRELATED": "x",
    }
    s = load_settings(cfg, environ=env)
    assert s.generation_interval == 48
    assert s.llm.model == "env"
    assert s.budget.per_period_usd == 10
    assert s.api.port == 9000


def test_config_path_from_env(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text('{"paper_retention_days": 3}')
    s = load_settings(environ={"LOCAL_BUGLE_CONFIG": str(cfg)})
    assert s.paper_retention_days == 3


def test_env_file_values_and_precedence(tmp_path):
    env_file = tmp_path / "bugle.env"
    env_file.write_text(
        "# secrets\nexport ANTHROPIC_API_KEY='sk-file'\nLOCAL_BUGLE_PAPER_RETENTION_DAYS=9\n"
        'OTHER="quoted"\nnot a pair\n'
    )
    assert read_env_file(env_file) == {
        "ANTHROPIC_API_KEY": "sk-file",
        "LOCAL_BUGLE_PAPER_RETENTION_DAYS": "9",
        "OTHER": "quoted",
    }
    s = load_settings(env_file=env_file, environ={"LOCAL_BUGLE_PAPER_RETENTION_DAYS": "4"})
    assert s.paper_retention_days == 4  # real environment wins
    assert s.env_file == env_file
    assert s.resolve_secret("ANTHROPIC_API_KEY", environ={}) == "sk-file"
    assert s.resolve_secret("ANTHROPIC_API_KEY", environ={"ANTHROPIC_API_KEY": "sk-env"}) == (
        "sk-env"
    )
    assert s.resolve_secret("MISSING", environ={}) is None
    assert s.resolve_secret(None) is None


def test_resolve_secret_without_env_file():
    assert resolve_secret("K", environ={"K": "v"}) == "v"
    assert resolve_secret("K", env_file="/nonexistent/x.env", environ={}) is None


def test_inline_secrets_rejected(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"llm": {"api_key": "sk-inline"}}))
    with pytest.raises(ConfigError):
        load_settings(cfg, environ={})


def test_invalid_values_and_files(tmp_path):
    with pytest.raises(ConfigError):
        load_settings(environ={"LOCAL_BUGLE_PAPER_RETENTION_DAYS": "-1"})
    bad = tmp_path / "c.ini"
    bad.write_text("x")
    with pytest.raises(ConfigError):
        load_settings(bad, environ={})
    broken = tmp_path / "c.json"
    broken.write_text("{nope")
    with pytest.raises(ConfigError):
        load_settings(broken, environ={})
    listy = tmp_path / "l.json"
    listy.write_text("[1]")
    with pytest.raises(ConfigError):
        load_settings(listy, environ={})
    with pytest.raises(ConfigError):
        load_settings(tmp_path / "missing.json", environ={})


def test_empty_env_value_unsets_optional():
    s = load_settings(environ={"LOCAL_BUGLE_LLM__API_KEY_ENV": ""})
    assert s.llm.api_key_env is None


def test_helpers():
    assert env_overrides({"LOCAL_BUGLE_A__B": "1", "LOCAL_BUGLE_C": "2"}) == {
        "a": {"b": "1"},
        "c": "2",
    }
    assert deep_merge({"a": {"b": 1, "c": 2}}, {"a": {"c": 3}}) == {"a": {"b": 1, "c": 3}}


def test_llm_claude_code_settings():
    s = Settings(llm={"backend": "claude_code", "cli_path": "/opt/claude", "oauth_token_env": "T"})
    assert s.llm.backend == "claude_code" and s.llm.cli_path == "/opt/claude"
    assert Settings().llm.oauth_token_env == "CLAUDE_CODE_OAUTH_TOKEN"
    with pytest.raises(ValueError):  # pydantic ValidationError
        Settings(llm={"backend": "claude-code"})
