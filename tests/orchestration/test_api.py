"""Configuration API via FastAPI's TestClient."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from orch_fakes import FakeDiscoverer, FakeFactory, register_source

from local_bugle.api.app import ERASE_CONFIRMATION, create_app
from local_bugle.config import Settings
from local_bugle.daemon import PaperGeneratorDaemon
from local_bugle.models import Interest, Paper, utcnow
from local_bugle.observability import EventBus, Logger
from local_bugle.persistence import StateStore

SECRET = "sk-super-secret-value-123"


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_PLEX_TOKEN", SECRET)
    settings = Settings(data_dir=tmp_path / "data")
    settings.data_dir.mkdir(parents=True)
    store = StateStore(settings.database_path)
    bus = EventBus()
    logger = Logger(settings.log_path)
    factory = FakeFactory(store, bus, settings.output_path, destinations=[])
    d = PaperGeneratorDaemon(
        settings, store, bus, component_factory=factory, logger=logger, monitor_poll_seconds=0.02
    )
    d.factory = factory
    d.load_settings()
    yield d
    d.close()


@pytest.fixture
def client(daemon):
    with TestClient(create_app(daemon)) as c:
        yield c


def _all_text(client) -> str:
    parts = []
    for path in (
        "/settings",
        "/interest-sources",
        "/export-destinations",
        "/interests",
        "/runs",
        "/logs",
        "/status",
        "/papers",
    ):
        r = client.get(path)
        assert r.status_code == 200, path
        parts.append(r.text)
    return "\n".join(parts)


# -- settings ------------------------------------------------------------------------------


def test_settings_round_trip(client, daemon):
    r = client.get("/settings")
    assert r.status_code == 200
    body = r.json()
    assert body["generation_interval"] == 24.0
    assert "data_dir" in body["_read_only"]

    body["generation_interval"] = "weekly"
    body["generation_timeout_minutes"] = 45
    body["budget"]["per_run_usd"] = 1.5
    body["ntfy"]["topic"] = "my-bugle"
    r = client.put("/settings", json=body)  # full document back, deployment unchanged
    assert r.status_code == 200, r.text
    assert r.json()["generation_interval"] == 168.0

    again = client.get("/settings").json()
    assert again["generation_timeout_minutes"] == 45
    assert again["budget"]["per_run_usd"] == 1.5
    assert again["ntfy"]["topic"] == "my-bugle"
    stored = daemon.store.load_settings()
    assert stored.generation_interval == 168.0


def test_settings_partial_update_and_validation(client):
    r = client.put("/settings", json={"paper_retention_days": 7, "archive_dir": "/tmp/arch"})
    assert r.status_code == 200
    assert r.json()["paper_retention_days"] == 7
    assert r.json()["archive_dir"] == "/tmp/arch"

    r = client.put("/settings", json={"generation_interval": "fortnightly"})
    assert r.status_code == 422
    r = client.put("/settings", json={"budget": {"per_run_usd": -1}})
    assert r.status_code == 422


def test_settings_reject_deployment_changes(client):
    r = client.put("/settings", json={"data_dir": "/etc"})
    assert r.status_code == 400
    assert "read-only" in r.json()["detail"]
    r = client.put("/settings", json={"api": {"port": 9999}})
    assert r.status_code == 400


def test_inline_secret_in_settings_rejected_and_not_echoed(client):
    r = client.put("/settings", json={"llm": {"api_key": SECRET}})
    assert r.status_code == 422
    assert SECRET not in r.text
    assert SECRET not in _all_text(client)


# -- interest sources / destinations -------------------------------------------------


def test_interest_source_crud(client):
    r = client.post(
        "/interest-sources",
        json={"source_type": "rss", "config": {"feed_urls": ["https://x.example/feed"]}},
    )
    assert r.status_code == 201, r.text
    sid = r.json()["source_id"]
    assert client.get(f"/interest-sources/{sid}").json()["source_type"] == "rss"

    r = client.put(
        f"/interest-sources/{sid}",
        json={"source_type": "file", "config": {"path": "/topics.txt"}, "retention_days": 5},
    )
    assert r.status_code == 200
    assert r.json()["retention_days"] == 5
    ids = [s["source_id"] for s in client.get("/interest-sources").json()]
    assert sid in ids

    assert client.delete(f"/interest-sources/{sid}").status_code == 204
    assert client.get(f"/interest-sources/{sid}").status_code == 404
    assert client.delete(f"/interest-sources/{sid}").status_code == 404
    missing = {"source_type": "file", "config": {"path": "/a"}}
    assert client.put("/interest-sources/nope", json=missing).status_code == 404


def test_interest_source_validation_and_secret_handling(client):
    r = client.post(
        "/interest-sources",
        json={"source_type": "plex", "config": {"base_url": "http://plex", "token": SECRET}},
    )
    assert r.status_code == 422
    assert SECRET not in r.text
    r = client.post("/interest-sources", json={"source_type": "carrier-pigeon"})
    assert r.status_code == 422
    r = client.post(
        "/interest-sources",
        json={
            "source_type": "plex",
            "config": {"base_url": "http://plex:32400", "token_env": "TEST_PLEX_TOKEN"},
        },
    )
    assert r.status_code == 201
    assert r.json()["config"]["token_env"] == "TEST_PLEX_TOKEN"
    assert SECRET not in _all_text(client)


def test_export_destination_crud(client):
    body = {
        "destination_type": "email",
        "config": {
            "smtp_host": "smtp.example",
            "from_addr": "bugle@example.org",
            "to_addrs": ["me@example.org"],
            "password_env": "SMTP_PASSWORD",
        },
    }
    r = client.post("/export-destinations", json=body)
    assert r.status_code == 201, r.text
    did = r.json()["destination_id"]
    body["config"]["subject_prefix"] = "[Bugle]"
    assert client.put(f"/export-destinations/{did}", json=body).status_code == 200
    got = client.get(f"/export-destinations/{did}").json()
    assert got["config"]["subject_prefix"] == "[Bugle]"
    assert len(client.get("/export-destinations").json()) == 1

    bad = {**body, "config": {**body["config"], "password": SECRET}}
    r = client.post("/export-destinations", json=bad)
    assert r.status_code == 422 and SECRET not in r.text

    assert client.delete(f"/export-destinations/{did}").status_code == 204
    assert client.get(f"/export-destinations/{did}").status_code == 404
    assert client.delete(f"/export-destinations/{did}").status_code == 404
    assert client.put("/export-destinations/nope", json=body).status_code == 404


# -- interests / runs / logs / papers ---------------------------------------------------


def test_interests_runs_logs_and_latest_paper(client, daemon):
    assert client.get("/papers/latest").status_code == 404
    register_source(daemon.store)
    outcome = daemon.run_once()
    assert outcome.succeeded

    interests = client.get("/interests").json()
    assert {i["value"] for i in interests} == {"Chess", "Rust lang"}

    runs = client.get("/runs").json()
    assert runs[0]["status"] == "succeeded" and runs[0]["trigger_type"] == "scheduled"
    detail = client.get(f"/runs/{outcome.run_id}").json()
    assert detail["chapters"] == 2 and detail["articles"]["included"] == 2
    assert client.get("/runs/unknown").status_code == 404

    lines = client.get("/logs", params={"limit": 50}).json()["lines"]
    assert any("event=RunSucceeded" in line for line in lines)

    r = client.get("/papers/latest")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/pdf"
    assert r.content.startswith(b"%PDF")
    r = client.get("/papers/latest", params={"format": "epub"})
    assert r.status_code == 200 and r.headers["content-type"] == "application/epub+zip"
    pid = outcome.paper.paper_id
    assert client.get(f"/papers/{pid}").status_code == 200
    assert client.get("/papers").json()[0]["paper_id"] == pid
    assert client.get("/papers/unknown").status_code == 404


def test_paper_outside_output_dir_or_archived_is_not_served(client, daemon, tmp_path):
    from local_bugle.models import GenerationRun

    run = GenerationRun()
    daemon.store.create_run(run)
    outside = tmp_path / "elsewhere.pdf"
    outside.write_bytes(b"%PDF secret")
    p1 = Paper(run_id=run.run_id, pdf_path=str(outside))
    p2 = Paper(run_id=run.run_id, pdf_path="/data/archive/a.tar.gz#x/a.pdf", archived_at=utcnow())
    daemon.store.save_paper(p1)
    daemon.store.save_paper(p2)
    assert client.get(f"/papers/{p1.paper_id}").status_code == 404
    assert client.get(f"/papers/{p2.paper_id}").status_code == 410
    assert client.get(f"/papers/{p1.paper_id}", params={"format": "epub"}).status_code == 404


def test_manual_run_trigger_and_conflict(client, daemon):
    register_source(daemon.store)
    r = client.post("/runs")
    assert r.status_code == 202
    for t in daemon._manual_threads:
        t.join(5)
    assert client.get("/status").json()["last_outcome"]["succeeded"] is True

    disc = FakeDiscoverer(hang=True, cooperative=False)
    daemon.factory.discoverer = disc
    assert client.post("/runs").status_code == 202
    import time

    deadline = time.monotonic() + 5
    while disc.calls == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert client.post("/runs").status_code == 409
    status = client.get("/status").json()
    assert status["run_in_progress"] is True
    assert status["current_run"]["status"] == "discovering"
    # erasure is refused while a run is in progress
    assert client.post("/erase", json={"confirm": ERASE_CONFIRMATION}).status_code == 409
    disc.release.set()
    for t in daemon._manual_threads:
        t.join(5)


# -- erasure ------------------------------------------------------------------------------


def test_erase_requires_confirmation(client, daemon):
    register_source(daemon.store)
    daemon.store.upsert_interests([Interest("src", "Chess")])
    assert client.post("/erase", json={}).status_code == 400
    assert client.post("/erase", json={"confirm": "yes"}).status_code == 400
    assert daemon.store.count_rows("interests") == 1

    daemon.run_once()
    output = daemon.settings.output_path
    assert any(output.iterdir())
    r = client.post("/erase", json={"confirm": ERASE_CONFIRMATION})
    assert r.status_code == 200, r.text
    assert r.json()["erased"] is True
    for table in ("interests", "interest_sources", "generation_runs", "papers", "settings"):
        assert daemon.store.count_rows(table) == 0
    assert not any(output.iterdir())
    # the daemon keeps working with its bootstrap settings
    assert client.get("/settings").status_code == 200
    assert any("event=DataErased" in line for line in client.get("/logs").json()["lines"])


def test_health_and_openapi(client):
    assert client.get("/health").json()["status"] == "ok"
    spec = client.get("/openapi.json").json()
    assert "/erase" in spec["paths"] and "/settings" in spec["paths"]
    assert json.dumps(spec).count(SECRET) == 0
