"""Configuration model and loader.

Settings are merged, lowest to highest precedence, from:

1. built-in defaults (the :class:`Settings` field defaults);
2. an optional config file (``.json``, ``.toml``, ``.yaml``/``.yml``);
3. environment variables prefixed ``LOCAL_BUGLE_`` (nested keys separated by
   ``__``, e.g. ``LOCAL_BUGLE_LLM__MODEL``). Values from an optional env file
   count as environment variables, with the real process environment winning.

Secrets (NFR-04) are never stored in configuration. Config fields only name the
environment variable that holds a secret (``api_key_env``, ``token_env``, ...);
:meth:`Settings.resolve_secret` looks the value up at use time. Every settings
model forbids unknown keys, so an inline ``api_key: sk-...`` is rejected.
"""

from __future__ import annotations

import json
import math
import os
import re
import tomllib
from collections.abc import Mapping
from datetime import time
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

ENV_PREFIX = "LOCAL_BUGLE_"
CONFIG_PATH_ENV = "LOCAL_BUGLE_CONFIG"
ENV_FILE_ENV = "LOCAL_BUGLE_ENV_FILE"

#: Named generation-interval presets, in hours (Req. §1).
INTERVAL_PRESETS: dict[str, float] = {
    "daily": 24.0,
    "bi-daily": 48.0,
    "bidaily": 48.0,
    "weekly": 168.0,
}


class ConfigError(ValueError):
    """Raised when configuration cannot be read or is invalid."""


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class BudgetSettings(_Section):
    """AI spend ceilings (Req. §9). Both are optional and independent."""

    per_run_usd: float | None = Field(default=None, ge=0)
    per_period_usd: float | None = Field(default=None, ge=0)
    period_days: int = Field(default=30, ge=1)


class LLMSettings(_Section):
    """LLM backend selection (Strategy). ``*_env`` fields name a secret's env var.

    ``claude_code`` runs the local Claude Code CLI headlessly so a Claude
    subscription (no API key) can be used; it authenticates with the token named
    by ``oauth_token_env`` (from ``claude setup-token``) or, if that is unset, an
    existing ``claude login`` session.
    """

    backend: Literal["claude", "claude_code", "openai_compatible"] = "claude"
    model: str = "claude-sonnet-5-5"
    base_url: str | None = None
    api_key_env: str | None = "ANTHROPIC_API_KEY"
    #: ``claude_code`` only: the Claude Code executable (name on PATH or a path).
    cli_path: str = "claude"
    #: ``claude_code`` only: env var holding a ``claude setup-token`` OAuth token.
    oauth_token_env: str | None = "CLAUDE_CODE_OAUTH_TOKEN"
    max_tokens: int = Field(default=1024, ge=1)
    timeout_seconds: float = Field(default=60.0, gt=0)
    #: Prices per million tokens, used to compute ``LLMResponse.cost_usd``.
    input_cost_per_mtok: float = Field(default=3.0, ge=0)
    output_cost_per_mtok: float = Field(default=15.0, ge=0)


class SearchSettings(_Section):
    """Article-discovery provider (SearXNG self-hosted, or Brave Search API)."""

    provider: Literal["searxng", "brave"] = "searxng"
    base_url: str = "http://searxng:8080"
    api_key_env: str | None = None
    max_results: int = Field(default=10, ge=1)
    timeout_seconds: float = Field(default=20.0, gt=0)


class RelevanceSettings(_Section):
    """Two-stage relevance scoring knobs (semantic pass, then LLM on the top-k)."""

    semantic_threshold: float = Field(default=0.1, ge=0, le=1)
    llm_top_k: int = Field(default=3, ge=0)
    include_threshold: float = Field(default=0.5, ge=0, le=1)
    max_articles_per_interest: int = Field(default=2, ge=1)


class CompositionPolicy(_Section):
    """Summarize-vs-quote policy (Sec. 8): one summary paragraph + a short excerpt."""

    summary_paragraphs: int = Field(default=1, ge=1)
    summary_max_tokens: int = Field(default=300, ge=1)
    excerpt_max_sentences: int = Field(default=2, ge=0)
    excerpt_max_chars: int = Field(default=400, ge=0)
    #: Fraction of a chapter's text budget given to the AI summary (the rest is
    #: verbatim excerpt). 0.75 => excerpt budget = 1/3 of the summary budget.
    summary_ratio: float = Field(default=0.75, gt=0, le=1)


class NtfySettings(_Section):
    """ntfy notification channel. ``token_env`` names the access token's env var."""

    enabled: bool = False
    server_url: str = "https://ntfy.sh"
    topic: str | None = None
    token_env: str | None = None
    #: Base URL used to build the paper link in success notifications.
    paper_base_url: str | None = None


class ApiSettings(_Section):
    """Bind address of the configuration REST API (a deployment setting)."""

    host: str = "127.0.0.1"
    port: int = Field(default=8420, ge=1, le=65535)


class LoggingSettings(_Section):
    """Rotated plain-text event log (NFR-03)."""

    log_dir: Path | None = None
    when: str = "midnight"
    backup_count: int = Field(default=14, ge=0)


class Settings(BaseModel):
    """Global configuration (the ``settings`` table, plus deployment paths)."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    #: Hours between scheduled runs; accepts a preset name or a number.
    generation_interval: float = Field(default=24.0, gt=0)
    #: Optional local time of day ("HH:MM", in ``timezone``) that scheduled runs
    #: are aligned to: runs fire at ``schedule_start + n * generation_interval``,
    #: independent of restarts and manual runs. ``None`` keeps the floating
    #: cadence (each run ``generation_interval`` after the previous one).
    schedule_start: str | None = None
    #: IANA time zone for ``schedule_start``, e.g. ``"America/Chicago"``.
    timezone: str = "UTC"
    #: Abort a run that takes longer than this (Req. §1, SRS-BU-EVT-04).
    generation_timeout_minutes: float = Field(default=120.0, gt=0)
    #: Papers older than this are archived (never deleted) (Req. §3.5).
    paper_retention_days: int = Field(default=30, ge=0)

    budget: BudgetSettings = Field(default_factory=BudgetSettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    search: SearchSettings = Field(default_factory=SearchSettings)
    relevance: RelevanceSettings = Field(default_factory=RelevanceSettings)
    composition: CompositionPolicy = Field(default_factory=CompositionPolicy)
    ntfy: NtfySettings = Field(default_factory=NtfySettings)
    api: ApiSettings = Field(default_factory=ApiSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)

    data_dir: Path = Path("data")
    #: Defaults to ``<data_dir>/papers``.
    output_dir: Path | None = None
    #: Defaults to ``<data_dir>/archive``.
    archive_dir: Path | None = None
    #: Defaults to ``<data_dir>/local_bugle.db``.
    db_path: Path | None = None
    #: Optional KEY=VALUE file holding secrets (NFR-04).
    env_file: Path | None = None

    @field_validator("generation_interval", mode="before")
    @classmethod
    def _parse_interval(cls, value: Any) -> Any:
        if isinstance(value, str):
            key = value.strip().lower()
            if key in INTERVAL_PRESETS:
                return INTERVAL_PRESETS[key]
            if key.endswith("h"):
                key = key[:-1]
            try:
                return float(key)
            except ValueError:
                presets = ", ".join(sorted(INTERVAL_PRESETS))
                raise ValueError(
                    f"generation_interval must be hours or one of: {presets}"
                ) from None
        return value

    @field_validator("schedule_start", mode="before")
    @classmethod
    def _parse_schedule_start(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        if isinstance(value, time):
            return value.strftime("%H:%M")
        match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value))
        if not match or int(match[1]) > 23 or int(match[2]) > 59:
            raise ValueError('schedule_start must be a time of day "HH:MM" (24-hour)')
        return f"{int(match[1]):02d}:{match[2]}"

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(
                f"unknown time zone {value!r}; use an IANA name such as 'America/Chicago'"
            ) from None
        return value

    @model_validator(mode="after")
    def _check_schedule_alignment(self) -> Settings:
        if self.schedule_start is not None:
            hours = self.generation_interval
            divides_day = math.isclose(24 / hours, round(24 / hours))
            whole_days = math.isclose(hours / 24, round(hours / 24))
            if not (divides_day or whole_days):
                raise ValueError(
                    "with schedule_start set, generation_interval must divide a day"
                    " (e.g. 6, 8, 12) or be a whole number of days (24, 48, 168)"
                )
        return self

    def schedule_alignment(self) -> tuple[time, ZoneInfo] | None:
        """``(local start time, zone)`` for aligned scheduling, or ``None``."""
        if self.schedule_start is None:
            return None
        hh, mm = self.schedule_start.split(":")
        return time(int(hh), int(mm)), ZoneInfo(self.timezone)

    @model_validator(mode="after")
    def _derive_paths(self) -> Settings:
        # Assign via __dict__ to avoid re-triggering validate_assignment.
        if self.output_dir is None:
            self.__dict__["output_dir"] = self.data_dir / "papers"
        if self.archive_dir is None:
            self.__dict__["archive_dir"] = self.data_dir / "archive"
        if self.db_path is None:
            self.__dict__["db_path"] = self.data_dir / "local_bugle.db"
        if self.logging.log_dir is None:
            self.logging.__dict__["log_dir"] = self.data_dir / "logs"
        return self

    # Convenience accessors with non-optional types -------------------------

    @property
    def output_path(self) -> Path:
        assert self.output_dir is not None
        return self.output_dir

    @property
    def archive_path(self) -> Path:
        assert self.archive_dir is not None
        return self.archive_dir

    @property
    def database_path(self) -> Path:
        assert self.db_path is not None
        return self.db_path

    @property
    def log_path(self) -> Path:
        assert self.logging.log_dir is not None
        return self.logging.log_dir

    # Secrets ---------------------------------------------------------------

    def resolve_secret(
        self, env_name: str | None, environ: Mapping[str, str] | None = None
    ) -> str | None:
        """Return the secret stored in env var ``env_name`` (or the env file), if any."""
        return resolve_secret(env_name, env_file=self.env_file, environ=environ)


# ---------------------------------------------------------------------------
# Secrets / env files
# ---------------------------------------------------------------------------


def read_env_file(path: str | os.PathLike[str]) -> dict[str, str]:
    """Parse a simple ``KEY=VALUE`` env file (``#`` comments, optional quotes/export)."""
    values: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read env file {path}: {exc}") from exc
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def resolve_secret(
    env_name: str | None,
    env_file: str | os.PathLike[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Look up a secret by env-var name: process environment first, then the env file."""
    if not env_name:
        return None
    env = os.environ if environ is None else environ
    if env_name in env:
        return env[env_name]
    if env_file is not None and Path(env_file).is_file():
        return read_env_file(env_file).get(env_name)
    return None


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


def read_config_file(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Read a JSON, TOML or YAML config file into a dict."""
    p = Path(path)
    try:
        raw = p.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read config file {p}: {exc}") from exc
    suffix = p.suffix.lower()
    try:
        if suffix == ".json":
            data = json.loads(raw.decode("utf-8") or "{}")
        elif suffix == ".toml":
            data = tomllib.loads(raw.decode("utf-8"))
        elif suffix in (".yaml", ".yml"):
            try:
                import yaml
            except ImportError as exc:  # pragma: no cover - depends on install
                raise ConfigError(
                    "YAML config requires PyYAML: pip install 'local-bugle[yaml]'"
                ) from exc
            data = yaml.safe_load(raw.decode("utf-8"))
        else:
            raise ConfigError(f"unsupported config file type {suffix!r} (use json/toml/yaml)")
    except ConfigError:
        raise
    except Exception as exc:
        raise ConfigError(f"invalid config file {p}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"config file {p} must contain a mapping at top level")
    return data


def env_overrides(environ: Mapping[str, str], prefix: str = ENV_PREFIX) -> dict[str, Any]:
    """Turn ``LOCAL_BUGLE_A__B=v`` variables into a nested ``{"a": {"b": "v"}}`` dict.

    Empty values become ``None`` (to unset optional fields). The loader's own
    control variables (config path, env file) are ignored.
    """
    result: dict[str, Any] = {}
    for key, value in environ.items():
        if not key.startswith(prefix) or key in (CONFIG_PATH_ENV,):
            continue
        parts = [part.lower() for part in key[len(prefix) :].split("__") if part]
        if not parts:
            continue
        node = result
        for part in parts[:-1]:
            child = node.setdefault(part, {})
            if not isinstance(child, dict):
                child = node[part] = {}
            node = child
        node[parts[-1]] = value if value != "" else None
    return result


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively merge ``override`` into a copy of ``base``."""
    merged: dict[str, Any] = dict(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_settings(
    config_path: str | os.PathLike[str] | None = None,
    *,
    env_file: str | os.PathLike[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Build :class:`Settings` from defaults, an optional file and the environment.

    ``config_path`` defaults to ``$LOCAL_BUGLE_CONFIG``; ``env_file`` defaults to
    ``$LOCAL_BUGLE_ENV_FILE`` or the file's ``env_file`` key. Raises
    :class:`ConfigError` on unreadable files or invalid values.
    """
    process_env: Mapping[str, str] = os.environ if environ is None else environ

    if config_path is None:
        config_path = process_env.get(CONFIG_PATH_ENV) or None
    file_data = read_config_file(config_path) if config_path is not None else {}

    if env_file is None:
        env_file = process_env.get(ENV_FILE_ENV) or file_data.get("env_file") or None
    env: dict[str, str] = {}
    if env_file is not None:
        env.update(read_env_file(env_file))
    env.update(process_env)

    merged = deep_merge(file_data, env_overrides(env))
    if env_file is not None:
        merged["env_file"] = str(env_file)
    try:
        return Settings.model_validate(merged)
    except ValidationError as exc:
        raise ConfigError(f"invalid configuration: {exc}") from exc
