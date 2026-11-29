from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from local_bugle.interests import InterestSource, InterestSourceError, InterestStore
from local_bugle.models import (
    Interest,
    InterestsDropped,
    InterestSourceConfig,
    SourceType,
)
from local_bugle.observability import EventBus, Logger
from local_bugle.persistence import StateStore

T0 = datetime(2026, 11, 1, 6, 0, tzinfo=UTC)


class FakeSource(InterestSource):
    source_type = SourceType.FILE

    def __init__(self, source_id, values, retention_days=30):
        super().__init__(source_id, retention_days)
        self.values = values
        self.calls = 0

    def fetch(self):
        self.calls += 1
        if isinstance(self.values, Exception):
            raise self.values
        return self._make_interests(self.values) + [
            Interest(self.source_id, v)
            for v in self.values  # raw duplicates too
        ]


@pytest.fixture
def state():
    store = StateStore()
    yield store
    store.close()


def register(state, source):
    state.save_interest_source(
        InterestSourceConfig(SourceType.FILE, {"path": "x"}, source.retention_days,
                             source.source_id)
    )  # fmt: skip
    return source


def values(interests):
    return sorted(i.value for i in interests)


def test_poll_all_merges_and_persists_with_expiry(state):
    a = register(state, FakeSource("a", ["Chess", "chess ", "Go"], retention_days=7))
    b = register(state, FakeSource("b", ["Chess", "Opera"], retention_days=2))
    store = InterestStore(state, [a, b], clock=lambda: T0)
    result = store.poll_all()
    assert result.ok and result.succeeded == ["a", "b"]
    # Dedupe is per source and case-insensitive; the same value in two sources is kept twice.
    assert values(state.list_interests("a")) == ["Chess", "Go"]
    assert values(state.list_interests("b")) == ["Chess", "Opera"]
    assert len(store.interests) == 4
    for i in state.list_interests("a"):
        assert i.discovered_at == T0 and i.expires_at == T0 + timedelta(days=7)
    for i in state.list_interests("b"):
        assert i.expires_at == T0 + timedelta(days=2)


def test_repoll_refreshes_expiry_and_keeps_identity_case_insensitively(state):
    src = register(state, FakeSource("a", ["Machine Learning"], retention_days=5))
    store = InterestStore(state, [src])
    store.poll_all(now=T0)
    (first,) = state.list_interests("a")
    src.values = ["machine learning", "Robotics"]
    later = T0 + timedelta(days=3)
    store.poll_all(now=later)
    stored = {i.value: i for i in state.list_interests("a")}
    assert set(stored) == {"Machine Learning", "Robotics"}
    ml = stored["Machine Learning"]
    assert ml.interest_id == first.interest_id
    assert ml.discovered_at == T0
    assert ml.expires_at == later + timedelta(days=5)
    assert stored["Robotics"].discovered_at == later


def test_one_failing_source_does_not_block_others(state, caplog):
    bad = register(state, FakeSource("bad", InterestSourceError("plex down")))
    crash = register(state, FakeSource("crash", RuntimeError()))
    good = register(state, FakeSource("good", ["Astronomy"]))
    store = InterestStore(state, [bad, crash, good])
    result = store.poll_all(now=T0)
    assert result.failures == {"bad": "plex down", "crash": "RuntimeError"}
    assert result.succeeded == ["good"] and not result.ok
    assert values(result.interests) == ["Astronomy"]
    assert values(store.active_interests(T0)) == ["Astronomy"]
    assert "plex down" in caplog.text
    assert good.calls == bad.calls == 1


def test_storage_failure_isolated(state):
    unregistered = FakeSource("ghost", ["X"])  # FK violation: no interest_sources row
    good = register(state, FakeSource("good", ["Y"]))
    result = InterestStore(state, [unregistered, good]).poll_all(now=T0)
    assert "could not store" in result.failures["ghost"]
    assert result.succeeded == ["good"]


def test_expire_stale_drops_and_returns_expired(state):
    short = register(state, FakeSource("short", ["Old news"], retention_days=1))
    long = register(state, FakeSource("long", ["Evergreen"], retention_days=30))
    store = InterestStore(state, [short, long])
    store.poll_all(now=T0)
    assert store.expire_stale(T0 + timedelta(hours=23)) == []
    dropped = store.expire_stale(T0 + timedelta(days=1))
    assert values(dropped) == ["Old news"]
    assert values(state.list_interests()) == ["Evergreen"]
    assert values(store.interests.values()) == ["Evergreen"]
    assert values(store.active_interests(T0 + timedelta(days=1))) == ["Evergreen"]
    assert store.expire_stale(T0 + timedelta(days=2)) == []


def test_zero_retention_expires_at_once(state):
    src = register(state, FakeSource("now", ["Fleeting"], retention_days=0))
    store = InterestStore(state, [src])
    store.poll_all(now=T0)
    assert store.active_interests(T0) == []
    assert values(store.expire_stale(T0)) == ["Fleeting"]


def test_dropped_interests_logged_via_event(state, tmp_path):
    src = register(state, FakeSource("s", ["Stale topic"], retention_days=1))
    store = InterestStore(state, [src])
    store.poll_all(now=T0)
    bus, logger = EventBus(), Logger(tmp_path)
    bus.subscribe(logger)
    try:
        dropped = store.expire_stale(T0 + timedelta(days=2))
        bus.publish(InterestsDropped(interests=dropped))
        lines = logger.tail()
    finally:
        logger.close()
    assert any("InterestsDropped" in line and "Stale topic" in line for line in lines)


def test_reload_and_source_management(state):
    state.save_interest_source(InterestSourceConfig(SourceType.FILE, {}, 30, "pre"))
    state.upsert_interests([Interest("pre", "Existing", T0, T0 + timedelta(days=1))])
    store = InterestStore(state)
    assert values(store.interests.values()) == ["Existing"]
    src = FakeSource("x", [])
    store.add_source(src)
    assert store.sources == [src]
    assert store.remove_source("x") and not store.remove_source("x")
    assert store.poll_all(now=T0).succeeded == []


@respx.mock
def test_from_state_store_end_to_end(state, tmp_path):
    topics = tmp_path / "topics.txt"
    topics.write_text("# mine\nSourdough\n")
    state.save_interest_source(
        InterestSourceConfig(SourceType.FILE, {"path": str(topics)}, 14, "file")
    )
    state.save_interest_source(
        InterestSourceConfig(SourceType.RSS, {"feed_urls": ["https://f.example/rss"]}, 3, "rss")
    )
    state.save_interest_source(
        InterestSourceConfig(SourceType.PLEX, {"base_url": "http://p", "token_env": "NOPE"}, 3,
                             "plex")
    )  # fmt: skip
    respx.get("https://f.example/rss").mock(
        return_value=httpx.Response(
            200,
            content=b"<rss version='2.0'><channel><item><title>Bread science</title>"
            b"</item></channel></rss>",
        )
    )
    errors = {}
    store = InterestStore.from_state_store(state, secret_resolver=lambda n: None, errors=errors)
    assert "plex" in errors
    assert {s.source_id for s in store.sources} == {"file", "rss"}
    result = store.poll_all(now=T0)
    assert result.ok
    active = {i.value: i for i in store.active_interests(T0)}
    assert set(active) == {"Sourdough", "Bread science"}
    assert active["Sourdough"].expires_at == T0 + timedelta(days=14)
    assert active["Bread science"].expires_at == T0 + timedelta(days=3)
