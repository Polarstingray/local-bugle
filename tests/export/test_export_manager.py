"""ExportManager retry policy (Scenario 2, SRS-BU-EVT-05)."""

from __future__ import annotations

from typing import ClassVar

import pytest

from local_bugle.export import ExportDestination, ExportError, ExportManager
from local_bugle.models import (
    DeliveryResult,
    DestinationType,
    ExportAttempted,
    ExportAttemptStatus,
    ExportDestinationConfig,
    ExportExhausted,
)


class FakeDestination(ExportDestination):
    destination_type: ClassVar[DestinationType] = DestinationType.KAVITA

    def __init__(self, destination_id, outcomes, dtype=DestinationType.KAVITA):
        super().__init__(destination_id)
        self.destination_type = dtype  # type: ignore[misc]
        self.outcomes = list(outcomes)
        self.calls = 0

    def deliver(self, paper) -> DeliveryResult:
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else self.outcomes_default()
        if isinstance(outcome, Exception):
            raise outcome
        return self.ok("ok") if outcome else self.failed("soft failure")

    def outcomes_default(self):
        return False


def register(store, *dests):
    for d in dests:
        store.save_export_destination(
            ExportDestinationConfig(d.destination_type, {}, destination_id=d.destination_id)
        )


def test_scenario2_email_exhausted_kavita_succeeds(store, bus, paper):
    email = FakeDestination(
        "email-1",
        [ExportError("SMTP timeout")] * 3,
        DestinationType.EMAIL,
    )
    kavita = FakeDestination("kavita-1", [True])
    register(store, email, kavita)
    sleeps: list[float] = []
    manager = ExportManager([email, kavita], store, bus, backoff_seconds=0, sleep=sleeps.append)

    report = manager.deliver_all(paper)
    results, all_exhausted = report

    assert all_exhausted is False
    assert email.calls == 3 and kavita.calls == 1
    by_id = {r.destination_id: r for r in results}
    assert by_id["email-1"].success is False and by_id["email-1"].attempts == 3
    assert by_id["kavita-1"].success is True and by_id["kavita-1"].attempts == 1
    assert report.failed_destinations == ["email-1"]
    assert report.succeeded_destinations == ["kavita-1"]
    assert sleeps == []  # backoff 0 => never sleeps

    attempts = store.list_export_attempts(paper.paper_id)
    assert [(a.destination_id, a.attempt_number, a.status) for a in attempts] == [
        ("email-1", 1, ExportAttemptStatus.FAILURE),
        ("email-1", 2, ExportAttemptStatus.FAILURE),
        ("email-1", 3, ExportAttemptStatus.FAILURE),
        ("kavita-1", 1, ExportAttemptStatus.SUCCESS),
    ]
    assert "SMTP timeout" in attempts[0].detail

    attempted = [e for e in bus.events if isinstance(e, ExportAttempted)]
    exhausted = [e for e in bus.events if isinstance(e, ExportExhausted)]
    assert len(attempted) == 4
    assert [e.success for e in attempted] == [False, False, False, True]
    assert all(e.run_id == paper.run_id for e in bus.events)
    assert len(exhausted) == 1 and exhausted[0].destination_id == "email-1"
    assert exhausted[0].attempts == 3
    # Exhaustion is published before the next destination is tried.
    assert bus.events.index(exhausted[0]) < bus.events.index(attempted[-1])


def test_success_on_third_attempt(store, bus, paper):
    flaky = FakeDestination("k", [RuntimeError("boom"), False, True])
    register(store, flaky)
    report = ExportManager([flaky], store, bus, backoff_seconds=0).deliver_all(paper)
    assert report.results[0].success and report.results[0].attempts == 3
    assert not any(isinstance(e, ExportExhausted) for e in bus.events)
    assert report.all_exhausted is False


def test_all_destinations_exhausted(store, bus, paper):
    a = FakeDestination("a", [False] * 3)
    b = FakeDestination("b", [ExportError("down")] * 3)
    register(store, a, b)
    report = ExportManager([a, b], store, bus, backoff_seconds=0).deliver_all(paper)
    assert report.all_exhausted is True
    assert a.calls == 3 and b.calls == 3
    assert len([e for e in bus.events if isinstance(e, ExportExhausted)]) == 2


def test_no_destinations_is_not_exhaustion(store, bus, paper):
    report = ExportManager([], store, bus).deliver_all(paper)
    assert report.results == [] and report.all_exhausted is False


def test_backoff_schedule_and_configurable_attempts(paper):
    sleeps: list[float] = []
    d = FakeDestination("d", [False] * 5)
    manager = ExportManager(
        [d], max_attempts=4, backoff_seconds=1.5, backoff_factor=2, sleep=sleeps.append
    )
    report = manager.deliver_all(paper)
    assert d.calls == 4 and report.results[0].attempts == 4
    assert sleeps == [1.5, 3.0, 6.0]  # no sleep after the final attempt


def test_recording_failure_does_not_block_delivery(store, bus, paper):
    # Destination not registered in export_destinations => FK violation on record.
    d = FakeDestination("unregistered", [True])
    report = ExportManager([d], store, bus, backoff_seconds=0).deliver_all(paper)
    assert report.results[0].success
    assert any(isinstance(e, ExportAttempted) for e in bus.events)


def test_invalid_parameters():
    with pytest.raises(ValueError):
        ExportManager([], max_attempts=0)
    with pytest.raises(ValueError):
        ExportManager([], backoff_seconds=-1)
