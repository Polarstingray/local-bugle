import httpx
import pytest
import respx

from local_bugle.config import Settings
from local_bugle.interests import (
    InterestSourceConfigError,
    KavitaSource,
    PlexSource,
    RssSource,
    StaticFileSource,
    build_source,
    build_sources,
)
from local_bugle.models import InterestSourceConfig, SourceType

SECRETS = {"PLEX_TOKEN": "plex-secret", "KAVITA_KEY": "kavita-secret"}


def resolver(name):
    return SECRETS.get(name)


def row(source_type, config, retention_days=30, source_id=None):
    kw = {"source_id": source_id} if source_id else {}
    return InterestSourceConfig(source_type, config, retention_days, **kw)


def test_builds_each_type_with_scoped_secret(tmp_path):
    plex = build_source(
        row(
            SourceType.PLEX,
            {"base_url": "http://p", "token_env": "PLEX_TOKEN", "recent_limit": 5},
            retention_days=10,
        ),
        secret_resolver=resolver,
    )
    assert isinstance(plex, PlexSource)
    assert plex.retention_days == 10 and plex.recent_limit == 5
    assert plex._token == "plex-secret"
    assert not hasattr(plex, "_api_key")

    kavita = build_source(
        row("kavita", {"base_url": "http://k", "api_key_env": "KAVITA_KEY", "max_series": 3}),
        secret_resolver=resolver,
    )
    assert isinstance(kavita, KavitaSource)
    assert kavita._api_key == "kavita-secret" and kavita.max_series == 3
    assert not hasattr(kavita, "_token")

    rss = build_source(
        row("rss", {"feed_urls": ["http://a"], "feed_url": "http://b", "verify_tls": False}),
        secret_resolver=resolver,
    )
    assert isinstance(rss, RssSource)
    assert rss.feed_urls == ["http://a", "http://b"] and rss.verify_tls is False
    assert build_source(row("rss", {"feed_urls": "http://c"})).feed_urls == ["http://c"]

    f = build_source(row("file", {"path": str(tmp_path / "t.txt")}))
    assert isinstance(f, StaticFileSource)


def test_settings_resolve_secret_from_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("PLEX_TOKEN", raising=False)
    env = tmp_path / "secrets.env"
    env.write_text("PLEX_TOKEN=from-file\n")
    settings = Settings(env_file=str(env))
    src = build_source(
        row("plex", {"base_url": "http://p", "token_env": "PLEX_TOKEN"}), settings=settings
    )
    assert src._token == "from-file"


def test_default_resolver_uses_process_env(monkeypatch):
    monkeypatch.setenv("LB_TEST_PLEX", "env-token")
    src = build_source(row("plex", {"base_url": "http://p", "token_env": "LB_TEST_PLEX"}))
    assert src._token == "env-token"


@pytest.mark.parametrize(
    ("source_type", "config", "match"),
    [
        ("plex", {"base_url": "http://p", "token": "inline"}, "inline secrets"),
        ("kavita", {"base_url": "http://k", "api_key": "inline"}, "inline secrets"),
        ("rss", {"feed_urls": ["http://a"], "bogus": 1}, "unknown rss config keys"),
        ("plex", {"base_url": "http://p", "token_env": "MISSING_VAR"}, "is not set"),
        ("plex", {"token_env": "PLEX_TOKEN"}, "requires 'base_url'"),
        ("plex", {"base_url": "http://p", "token_env": 5}, "must name"),
        ("kavita", {"base_url": "http://k"}, "requires 'api_key_env'"),
        ("rss", {}, "requires 'feed_urls'"),
        ("file", {}, "requires 'path'"),
        ("plex", {"base_url": "http://p", "token_env": "PLEX_TOKEN", "recent_limit": "x"},
         "invalid plex config"),
        ("email", {}, "unknown source_type"),
    ],
)  # fmt: skip
def test_invalid_configs_rejected(source_type, config, match):
    with pytest.raises(InterestSourceConfigError, match=match):
        build_source(row(source_type, config), secret_resolver=resolver)


def test_non_dict_config_rejected():
    with pytest.raises(InterestSourceConfigError, match="JSON object"):
        build_source(row("file", ["path"]))


def test_build_sources_skips_bad_rows(tmp_path):
    errors = {}
    sources = build_sources(
        [
            row("file", {"path": str(tmp_path / "a")}, source_id="good"),
            row("plex", {"base_url": "http://p", "token": "x"}, source_id="bad"),
        ],
        secret_resolver=resolver,
        errors=errors,
    )
    assert [s.source_id for s in sources] == ["good"]
    assert "inline secrets" in errors["bad"]


@respx.mock
def test_injected_client_passed_to_http_sources():
    respx.get("http://a/").mock(return_value=httpx.Response(200, content=b"<rss/>"))
    with httpx.Client() as client:
        src = build_source(row("rss", {"feed_urls": ["http://a/"]}), client=client)
        assert src._client is client
