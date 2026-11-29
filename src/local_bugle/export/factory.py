"""Build :class:`ExportDestination` instances from ``export_destinations`` rows.

Secrets never go into the JSON ``config``. It only names the environment
variable that holds each one (NFR-04). This factory resolves each secret and
hands it to exactly one destination instance (SRS-BU-UBR-04). It rejects inline
secrets and unknown keys.

Recognised ``config`` keys per type (``*`` = required)::

    kavita:  base_url*, api_key_env*, library_id*, and exactly one of
             library_path | upload_url; upload_token_env, upload_method (put|post),
             series_folder, formats (["pdf"] | ["epub"] | both), scan,
             timeout_seconds, verify_tls
    calibre: base_url*, username*, password_env*, formats, timeout_seconds, verify_tls
    email:   smtp_host*, from_addr*, to_addrs* (list or str), smtp_port,
             security (starttls|ssl|none), username, password_env,
             subject_prefix, attach_epub, timeout_seconds

``per_destination_retention_days`` comes from the row itself, not from ``config``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

import httpx

from local_bugle.config import resolve_secret as _resolve_env_secret
from local_bugle.export.base import ExportDestination
from local_bugle.export.calibre import CalibreExport
from local_bugle.export.email import EmailExport
from local_bugle.export.kavita import KavitaExport
from local_bugle.models import DestinationType, ExportDestinationConfig

if TYPE_CHECKING:
    from local_bugle.config import Settings

__all__ = [
    "ALLOWED_KEYS",
    "ExportDestinationConfigError",
    "build_destination",
    "build_destinations",
    "validate_destination_config",
]

SecretResolver = Callable[[str], str | None]

ALLOWED_KEYS: dict[DestinationType, frozenset[str]] = {
    DestinationType.KAVITA: frozenset(
        {
            "base_url",
            "api_key_env",
            "library_id",
            "library_path",
            "upload_url",
            "upload_token_env",
            "upload_method",
            "series_folder",
            "formats",
            "scan",
            "timeout_seconds",
            "verify_tls",
        }
    ),
    DestinationType.CALIBRE: frozenset(
        {"base_url", "username", "password_env", "formats", "timeout_seconds", "verify_tls"}
    ),
    DestinationType.EMAIL: frozenset(
        {
            "smtp_host",
            "smtp_port",
            "security",
            "username",
            "password_env",
            "from_addr",
            "to_addrs",
            "subject_prefix",
            "attach_epub",
            "timeout_seconds",
        }
    ),
}

_INLINE_SECRET_KEYS = {"password", "api_key", "apikey", "token", "secret", "upload_token"}


class ExportDestinationConfigError(ValueError):
    """An ``export_destinations`` row is invalid or its secret is not set."""


def validate_destination_config(row: ExportDestinationConfig) -> DestinationType:
    try:
        dtype = DestinationType(row.destination_type)
    except ValueError as exc:
        raise ExportDestinationConfigError(
            f"unknown destination_type {row.destination_type!r}"
        ) from exc
    if not isinstance(row.config, Mapping):
        raise ExportDestinationConfigError("destination config must be a JSON object")
    keys = set(row.config)
    inline = sorted(k for k in keys if k.lower() in _INLINE_SECRET_KEYS)
    if inline:
        raise ExportDestinationConfigError(
            f"inline secrets are not allowed ({', '.join(inline)}); "
            "store the secret in an environment variable and reference it via *_env"
        )
    unknown = sorted(keys - ALLOWED_KEYS[dtype])
    if unknown:
        raise ExportDestinationConfigError(
            f"unknown {dtype.value} config keys: {', '.join(unknown)}"
        )
    if dtype is DestinationType.EMAIL and row.per_destination_retention_days is not None:
        raise ExportDestinationConfigError(
            "email destinations cannot be pruned; leave per_destination_retention_days unset"
        )
    return dtype


def _require(cfg: Mapping[str, Any], key: str, dtype: DestinationType) -> Any:
    value = cfg.get(key)
    if value in (None, "", []):
        raise ExportDestinationConfigError(f"{dtype.value} destination requires '{key}'")
    return value


def _secret(
    cfg: Mapping[str, Any],
    key: str,
    dtype: DestinationType,
    resolver: SecretResolver,
    *,
    required: bool = True,
) -> str | None:
    env_name = cfg.get(key)
    if not env_name:
        if required:
            raise ExportDestinationConfigError(f"{dtype.value} destination requires '{key}'")
        return None
    if not isinstance(env_name, str):
        raise ExportDestinationConfigError(f"'{key}' must name an environment variable")
    value = resolver(env_name)
    if not value:
        raise ExportDestinationConfigError(
            f"{dtype.value} secret environment variable {env_name!r} is not set"
        )
    return value


def _opts(cfg: Mapping[str, Any], *names: str) -> dict[str, Any]:
    return {n: cfg[n] for n in names if n in cfg and cfg[n] is not None}


def _formats(cfg: Mapping[str, Any]) -> dict[str, Any]:
    if "formats" not in cfg:
        return {}
    raw = cfg["formats"]
    formats = [raw] if isinstance(raw, str) else list(raw)
    bad = [f for f in formats if f not in ("pdf", "epub")]
    if bad or not formats:
        raise ExportDestinationConfigError("formats must be a non-empty list of 'pdf'/'epub'")
    return {"formats": formats}


def build_destination(
    row: ExportDestinationConfig,
    *,
    settings: Settings | None = None,
    secret_resolver: SecretResolver | None = None,
    client: httpx.Client | None = None,
) -> ExportDestination:
    """Construct the concrete destination for one ``export_destinations`` row."""
    dtype = validate_destination_config(row)
    cfg = row.config
    if secret_resolver is not None:
        resolver = secret_resolver
    elif settings is not None:
        resolver = settings.resolve_secret
    else:
        resolver = _resolve_env_secret
    retention = row.per_destination_retention_days
    try:
        if dtype is DestinationType.KAVITA:
            library_id = _require(cfg, "library_id", dtype)
            return KavitaExport(
                row.destination_id,
                base_url=_require(cfg, "base_url", dtype),
                api_key=_secret(cfg, "api_key_env", dtype, resolver) or "",
                library_id=int(library_id),
                upload_token=_secret(cfg, "upload_token_env", dtype, resolver, required=False),
                **_opts(
                    cfg,
                    "library_path",
                    "upload_url",
                    "upload_method",
                    "series_folder",
                    "scan",
                    "timeout_seconds",
                    "verify_tls",
                ),
                **_formats(cfg),
                retention_days=retention,
                client=client,
            )
        if dtype is DestinationType.CALIBRE:
            return CalibreExport(
                row.destination_id,
                base_url=_require(cfg, "base_url", dtype),
                username=_require(cfg, "username", dtype),
                password=_secret(cfg, "password_env", dtype, resolver) or "",
                **_opts(cfg, "timeout_seconds", "verify_tls"),
                **_formats(cfg),
                retention_days=retention,
                client=client,
            )
        password = _secret(cfg, "password_env", dtype, resolver, required=False)
        username = cfg.get("username") or None
        if (username is None) != (password is None):
            raise ExportDestinationConfigError(
                "email destination needs both 'username' and 'password_env' (or neither)"
            )
        return EmailExport(
            row.destination_id,
            smtp_host=_require(cfg, "smtp_host", dtype),
            from_addr=_require(cfg, "from_addr", dtype),
            to_addrs=_require(cfg, "to_addrs", dtype),
            username=username,
            password=password,
            **_opts(
                cfg, "smtp_port", "security", "subject_prefix", "attach_epub", "timeout_seconds"
            ),
            retention_days=None,
        )
    except ExportDestinationConfigError:
        raise
    except (TypeError, ValueError) as exc:
        raise ExportDestinationConfigError(f"invalid {dtype.value} destination: {exc}") from exc


def build_destinations(
    rows: Iterable[ExportDestinationConfig],
    *,
    settings: Settings | None = None,
    secret_resolver: SecretResolver | None = None,
    client: httpx.Client | None = None,
    on_error: Callable[[ExportDestinationConfig, Exception], None] | None = None,
) -> list[ExportDestination]:
    """Build every row. A bad row is reported to ``on_error`` and skipped, or raises if
    no ``on_error`` is given."""
    built: list[ExportDestination] = []
    for row in rows:
        try:
            built.append(
                build_destination(
                    row, settings=settings, secret_resolver=secret_resolver, client=client
                )
            )
        except ExportDestinationConfigError as exc:
            if on_error is None:
                raise
            on_error(row, exc)
    return built
