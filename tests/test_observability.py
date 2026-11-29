import logging
import re
from datetime import UTC, datetime

import pytest

from local_bugle.models import (
    AbortReason,
    ExportExhausted,
    PipelineStage,
    RunFailed,
    StageAdvanced,
)
from local_bugle.observability import EventBus, Logger, format_line

NOW = datetime(2026, 11, 28, 6, 0, tzinfo=UTC)


class Recorder:
    def __init__(self):
        self.events = []

    def on_event(self, event):
        self.events.append(event)


class Exploder:
    def on_event(self, event):
        raise RuntimeError("boom")


def test_publish_delivers_in_order():
    bus, a, b = EventBus(), Recorder(), Recorder()
    bus.subscribe(a)
    bus.subscribe(b)
    bus.subscribe(a)  # duplicate ignored
    e = StageAdvanced(run_id="r", stage=PipelineStage.POLL)
    bus.publish(e)
    assert a.events == [e] and b.events == [e]
    assert len(bus.subscribers) == 2


def test_subscriber_exception_is_isolated_and_logged(caplog):
    bus, before, after = EventBus(), Recorder(), Recorder()
    bus.subscribe(before)
    bus.subscribe(Exploder())
    bus.subscribe(after)
    e = RunFailed(run_id="r", reason=AbortReason.TIMEOUT)
    with caplog.at_level(logging.ERROR, logger="local_bugle.observability.event_bus"):
        bus.publish(e)  # must not raise
    assert before.events == [e] and after.events == [e]
    assert any("RunFailed" in r.getMessage() for r in caplog.records)


def test_unsubscribe_and_type_check():
    bus, a = EventBus(), Recorder()
    bus.subscribe(a)
    bus.unsubscribe(a)
    bus.publish(StageAdvanced(stage=PipelineStage.POLL))
    assert a.events == []
    with pytest.raises(TypeError):
        bus.subscribe(object())


LINE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}\+00:00 run=\S+ event=\w+( .*)?$")


def test_format_line():
    assert format_line(NOW, "r1", "RunFailed", "reason=timeout") == (
        "2026-11-28T06:00:00.000000+00:00 run=r1 event=RunFailed reason=timeout"
    )
    assert format_line(NOW, None, "X") == "2026-11-28T06:00:00.000000+00:00 run=- event=X"
    assert format_line(NOW, "r", "X", "a\nb\tc").endswith("event=X a b c")


def test_logger_writes_one_line_per_event(tmp_path):
    log = Logger(tmp_path / "logs")
    bus = EventBus()
    bus.subscribe(log)
    bus.publish(StageAdvanced(run_id="r1", stage=PipelineStage.DISCOVER, occurred_at=NOW))
    bus.publish(
        ExportExhausted(
            run_id="r1",
            paper_id="p",
            destination_id="email",
            attempts=3,
            message="smtp\ntimeout",
            occurred_at=NOW,
        )
    )
    log.log("DataErased", "all tables wiped")
    lines = (tmp_path / "logs" / "local-bugle.log").read_text().splitlines()
    assert lines[0] == "2026-11-28T06:00:00.000000+00:00 run=r1 event=StageAdvanced stage=discover"
    assert lines[1].startswith("2026-11-28T06:00:00.000000+00:00 run=r1 event=ExportExhausted ")
    assert "destination=email attempts=3" in lines[1]
    assert "run=- event=DataErased all tables wiped" in lines[2]
    assert len(lines) == 3
    assert all(LINE_RE.match(line) for line in lines)
    assert log.tail(2) == lines[1:]
    log.close()


def test_logger_uses_rotating_handler(tmp_path):
    from logging.handlers import TimedRotatingFileHandler

    log = Logger(tmp_path, when="H", backup_count=3)
    assert isinstance(log._handler, TimedRotatingFileHandler)
    assert log._handler.backupCount == 3
    assert log.tail() == []
    log.close()


def test_logger_does_not_propagate_to_root(tmp_path, caplog):
    log = Logger(tmp_path)
    with caplog.at_level(logging.DEBUG):
        log.on_event(StageAdvanced(run_id="r", stage=PipelineStage.POLL))
    assert not [r for r in caplog.records if "StageAdvanced" in r.getMessage()]
    log.close()
