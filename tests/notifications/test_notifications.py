from __future__ import annotations

import base64
import logging

import httpx
import pytest
import respx

from local_bugle.config import Settings
from local_bugle.models import (
    AbortReason,
    ExportExhausted,
    Paper,
    RunFailed,
    RunNotice,
    RunSucceeded,
)
from local_bugle.notifications import (
    NotificationBackend,
    NotificationError,
    NotificationService,
    NtfyBackend,
    build_notification_service,
)
from local_bugle.observability import EventBus

NTFY = "https://ntfy.example"


@respx.mock
def test_ntfy_payload_and_headers():
    route = respx.post(f"{NTFY}/bugle-topic").mock(return_value=httpx.Response(200))
    backend = NtfyBackend(f"{NTFY}/", "bugle-topic", token="tk_secret")
    backend.send(
        RunNotice(
            title="The Local Bugle: new edition",
            message="A new edition is ready — enjoy.",
            success=True,
            link="https://bugle.local/papers/abc",
            tags=["newspaper", "tada"],
        )
    )
    req = route.calls.last.request
    assert req.content.decode("utf-8") == "A new edition is ready — enjoy."
    assert req.headers["Title"] == "The Local Bugle: new edition"
    assert req.headers["Tags"] == "newspaper,tada"
    assert req.headers["Click"] == "https://bugle.local/papers/abc"
    assert req.headers["Priority"] == "default"
    assert req.headers["Authorization"] == "Bearer tk_secret"


@respx.mock
def test_ntfy_failure_notice_without_token_or_link_and_utf8_title():
    route = respx.post(f"{NTFY}/t").mock(return_value=httpx.Response(200))
    NtfyBackend(NTFY, "t").send(RunNotice(title="Échec", message="failed", success=False))
    req = route.calls.last.request
    assert "Authorization" not in req.headers and "Click" not in req.headers
    assert req.headers["Priority"] == "high"
    assert req.headers["Tags"] == "warning"
    encoded = req.headers["Title"]
    assert encoded.startswith("=?UTF-8?B?")
    assert base64.b64decode(encoded[10:-2]).decode() == "Échec"


@respx.mock
def test_ntfy_http_error_raises():
    respx.post(f"{NTFY}/t").mock(return_value=httpx.Response(500))
    with pytest.raises(NotificationError, match="HTTP 500"):
        NtfyBackend(NTFY, "t").send(RunNotice(title="x", message="y", success=True))


class RecordingBackend(NotificationBackend):
    def __init__(self, fail: bool = False):
        self.sent: list[RunNotice] = []
        self.fail = fail

    def send(self, notice):
        if self.fail:
            raise ConnectionError("ntfy unreachable")
        self.sent.append(notice)


class RecordingLogger:
    def __init__(self):
        self.lines = []

    def log(self, event_type, detail, run_id=None):
        self.lines.append((event_type, detail, run_id))


def test_service_on_success_includes_paper_link():
    backend = RecordingBackend()
    service = NotificationService(backend, paper_base_url="https://bugle.local/papers/")
    paper = Paper(run_id="r1", pdf_path="/x.pdf", paper_id="p1")
    service.on_event(RunSucceeded(run_id="r1", paper=paper, partial_failures=["email-1"]))
    (notice,) = backend.sent
    assert notice.success and notice.link == "https://bugle.local/papers/p1"
    assert notice.run_id == "r1"
    assert "email-1" in notice.message and "warning" in notice.tags


def test_service_prefers_explicit_paper_link():
    backend = RecordingBackend()
    service = NotificationService(backend, paper_base_url="https://ignored")
    service.on_event(RunSucceeded(run_id="r", paper_link="https://bugle.local/latest"))
    assert backend.sent[0].link == "https://bugle.local/latest"


def test_service_on_failure_and_ignores_other_events():
    backend = RecordingBackend()
    service = NotificationService(backend)
    service.on_event(ExportExhausted(paper_id="p", destination_id="d", attempts=3))
    assert backend.sent == []
    service.on_event(RunFailed(run_id="r", reason=AbortReason.ALL_DESTINATIONS_EXHAUSTED))
    (notice,) = backend.sent
    assert not notice.success and "every export destination failed" in notice.message
    assert notice.link is None


def test_service_swallows_and_logs_backend_failures(caplog):
    logger = RecordingLogger()
    service = NotificationService(RecordingBackend(fail=True), logger=logger)
    with caplog.at_level(logging.WARNING):
        service.on_event(RunFailed(run_id="r9", reason=AbortReason.TIMEOUT))  # must not raise
        assert service.notify(RunNotice(title="t", message="m", success=True)) is False
    assert "notification delivery failed" in caplog.text
    assert logger.lines[0][0] == "NotificationFailed" and logger.lines[0][2] == "r9"


@respx.mock
def test_service_on_event_bus_with_real_ntfy_failure():
    respx.post(f"{NTFY}/t").mock(side_effect=httpx.ConnectError("refused"))
    bus = EventBus()
    service = NotificationService(NtfyBackend(NTFY, "t"))
    bus.subscribe(service)
    other = []

    class Collector:
        def on_event(self, e):
            other.append(e)

    bus.subscribe(Collector())
    bus.publish(RunSucceeded(run_id="r"))  # does not raise; other observers still notified
    assert len(other) == 1


def test_build_notification_service(monkeypatch):
    assert build_notification_service(Settings()) is None
    monkeypatch.setenv("LB_TEST_NTFY_TOKEN", "tok")
    settings = Settings(
        ntfy={
            "enabled": True,
            "server_url": NTFY,
            "topic": "bugle",
            "token_env": "LB_TEST_NTFY_TOKEN",
            "paper_base_url": "https://bugle.local/papers",
        }
    )
    service = build_notification_service(settings)
    assert isinstance(service.backend, NtfyBackend)
    assert service.backend._token == "tok"
    assert service.paper_base_url == "https://bugle.local/papers"
