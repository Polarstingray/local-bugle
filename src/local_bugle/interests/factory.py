"""Build :class:`InterestSource` instances from ``interest_sources`` rows.

Each row (:class:`~local_bugle.models.InterestSourceConfig`) carries a
``source_type``, a JSON ``config`` dict and ``retention_days``. Secrets are
never stored in ``config``: it only names the environment variable holding
them (``token_env`` for Plex, ``api_key_env`` for Kavita, NFR-04). The factory
resolves each secret and hands it to exactly one source instance
(SRS-BU-UBR-04). Inline secrets and unknown keys are rejected.

Recognised ``config`` keys per type::

    plex:   base_url*, token_env*, account_id, recent_limit, most_watched_limit,
            history_size, include_item_titles, timeout_seconds, verify_tls
    kavita: base_url*, api_key_env*, max_series, include_in_progress,
            include_recently_read, include_completed, include_authors,
            timeout_seconds, verify_tls
    rss:    feed_urls* (list) or feed_url* (str), max_entries_per_feed,
            include_categories, timeout_seconds, verify_tls
    file:   path*, encoding
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

import httpx

from local_bugle.config import resolve_secret as _resolve_env_secret
from local_bugle.interests.base import InterestSource
from local_bugle.interests.kavita import KavitaSource
from local_bugle.interests.plex import PlexSource
from local_bugle.interests.rss import RssSource
from local_bugle.interests.static_file import StaticFileSource
from local_bugle.models import InterestSourceConfig, SourceType

if TYPE_CHECKING:
    from local_bugle.config import Settings

__all__ = [
    "ALLOWED_KEYS",
    "InterestSourceConfigError",
    "SecretResolver",
    "build_source",
    "build_sources",
    "default_secret_resolver",
    "validate_source_config",
]

log = logging.getLogger(__name__)

SecretResolver = Callable[[str], str | None]

_HTTP_KEYS = {"timeout_seconds", "verify_tls"}
ALLOWED_KEYS: dict[SourceType, frozenset[str]] = {
    SourceType.PLEX: frozenset(
        {
            "base_url",
            "token_env",
            "account_id",
            "recent_limit",
            "most_watched_limit",
            "history_size",
            "include_item_titles",
        }
        | _HTTP_KEYS
    ),
    SourceType.KAVITA: frozenset(
        {
            "base_url",
            "api_key_env",
            "max_series",
            "include_in_progress",
            "include_recently_read",
            "include_completed",
            "include_authors",
        }
        | _HTTP_KEYS
    ),
    SourceType.RSS: frozenset(
        {"feed_urls", "feed_url", "max_entries_per_feed", "include_categories"} | _HTTP_KEYS
    ),
    SourceType.FILE: frozenset({"path", "encoding"}),
}

_INLINE_SECRET_KEYS = {"token", "api_key", "apikey", "password", "secret", "plex_token", "jwt"}


class InterestSourceConfigError(ValueError):
    """An ``interest_sources`` row is invalid or its secret cannot be resolved."""


def default_secret_resolver(settings: Settings | None = None) -> SecretResolver:
    """Resolve env-var names via ``settings`` (env + env file) or the process env."""
    if settings is not None:
        return lambda name: settings.resolve_secret(name)
    return lambda name: _resolve_env_secret(name)


def validate_source_config(row: InterestSourceConfig) -> SourceType:
    """Check type and keys of a row (no secret lookup). Returns the parsed type."""
    try:
        source_type = SourceType(row.source_type)
    except ValueError as exc:
        raise InterestSourceConfigError(f"unknown source_type {row.source_type!r}") from exc
    if not isinstance(row.config, Mapping):
        raise InterestSourceConfigError("source config must be a JSON object")
    keys = set(row.config)
    inline = sorted(k for k in keys if k.lower() in _INLINE_SECRET_KEYS)
    if inline:
        raise InterestSourceConfigError(
            f"inline secrets are not allowed ({', '.join(inline)}); "
            "store the secret in an environment variable and reference it via *_env"
        )
    unknown = sorted(keys - ALLOWED_KEYS[source_type])
    if unknown:
        raise InterestSourceConfigError(
            f"unknown {source_type.value} config keys: {', '.join(unknown)}"
        )
    return source_type


def _require(cfg: Mapping[str, Any], key: str, source_type: SourceType) -> Any:
    value = cfg.get(key)
    if value in (None, "", []):
        raise InterestSourceConfigError(f"{source_type.value} source requires '{key}'")
    return value


def _secret(cfg: Mapping[str, Any], key: str, st: SourceType, resolver: SecretResolver) -> str:
    env_name = _require(cfg, key, st)
    if not isinstance(env_name, str):
        raise InterestSourceConfigError(f"'{key}' must name an environment variable")
    value = resolver(env_name)
    if not value:
        raise InterestSourceConfigError(
            f"{st.value} secret environment variable {env_name!r} is not set"
        )
    return value


def _opts(cfg: Mapping[str, Any], *names: str) -> dict[str, Any]:
    return {n: cfg[n] for n in names if n in cfg and cfg[n] is not None}


def build_source(
    row: InterestSourceConfig,
    *,
    settings: Settings | None = None,
    secret_resolver: SecretResolver | None = None,
    client: httpx.Client | None = None,
) -> InterestSource:
    """Construct the concrete source for one ``interest_sources`` row."""
    source_type = validate_source_config(row)
    cfg = row.config
    resolver = secret_resolver or default_secret_resolver(settings)
    common: dict[str, Any] = {"retention_days": row.retention_days}
    http = {**_opts(cfg, "timeout_seconds", "verify_tls"), "client": client}
    try:
        if source_type is SourceType.PLEX:
            return PlexSource(
                row.source_id,
                base_url=_require(cfg, "base_url", source_type),
                token=_secret(cfg, "token_env", source_type, resolver),
                **_opts(
                    cfg,
                    "account_id",
                    "recent_limit",
                    "most_watched_limit",
                    "history_size",
                    "include_item_titles",
                ),
                **common,
                **http,
            )
        if source_type is SourceType.KAVITA:
            return KavitaSource(
                row.source_id,
                base_url=_require(cfg, "base_url", source_type),
                api_key=_secret(cfg, "api_key_env", source_type, resolver),
                **_opts(
                    cfg,
                    "max_series",
                    "include_in_progress",
                    "include_recently_read",
                    "include_completed",
                    "include_authors",
                ),
                **common,
                **http,
            )
        if source_type is SourceType.RSS:
            listed = cfg.get("feed_urls") or []
            urls = [listed] if isinstance(listed, str) else list(listed)
            if cfg.get("feed_url"):
                urls.append(cfg["feed_url"])
            if not urls:
                raise InterestSourceConfigError("rss source requires 'feed_urls'")
            return RssSource(
                row.source_id,
                feed_urls=list(urls),
                **_opts(cfg, "max_entries_per_feed", "include_categories"),
                **common,
                **http,
            )
        return StaticFileSource(
            row.source_id,
            path=_require(cfg, "path", source_type),
            **_opts(cfg, "encoding"),
            **common,
        )
    except InterestSourceConfigError:
        raise
    except (TypeError, ValueError) as exc:
        raise InterestSourceConfigError(f"invalid {source_type.value} config: {exc}") from exc


def build_sources(
    rows: Iterable[InterestSourceConfig],
    *,
    settings: Settings | None = None,
    secret_resolver: SecretResolver | None = None,
    client: httpx.Client | None = None,
    errors: dict[str, str] | None = None,
) -> list[InterestSource]:
    """Build every buildable source; invalid rows are logged (and recorded in ``errors``)
    and skipped, so one misconfigured source never blocks the others."""
    sources: list[InterestSource] = []
    for row in rows:
        try:
            sources.append(
                build_source(row, settings=settings, secret_resolver=secret_resolver, client=client)
            )
        except InterestSourceConfigError as exc:
            log.error("interest source %s skipped: %s", row.source_id, exc)
            if errors is not None:
                errors[row.source_id] = str(exc)
    return sources
