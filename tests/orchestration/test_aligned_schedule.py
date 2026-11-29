"""Clock-aligned scheduling: settings.schedule_start + timezone."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from test_api import client, daemon  # noqa: F401  (fixtures)

from local_bugle.config import Settings
from local_bugle.scheduling import GenerationScheduler
from local_bugle.scheduling.scheduler import aligned_next_fire

CHI = ZoneInfo("America/Chicago")
DAY = timedelta(days=1)


def chi(*args: int) -> datetime:
    """A Chicago wall-clock time as an aware UTC datetime."""
    return datetime(*args, tzinfo=CHI).astimezone(UTC)


def nxt(interval, *, last=None, started, now=None, start=time(6, 30), tz=CHI):
    return aligned_next_fire(
        interval=interval, start=start, tz=tz, last_fire=last,
        started_at=started, now=now or started,
    )  # fmt: skip


def test_first_run_is_next_start_time_after_daemon_start():
    # Daemon starts 13:16 local: first run tomorrow 06:30, not 24h after start.
    assert nxt(DAY, started=chi(2026, 11, 29, 13, 16)) == chi(2026, 11, 30, 6, 30)
    # Starts before 06:30: today.
    assert nxt(DAY, started=chi(2026, 11, 29, 5, 0)) == chi(2026, 11, 29, 6, 30)
    # Exactly on the slot.
    assert nxt(DAY, started=chi(2026, 11, 29, 6, 30)) == chi(2026, 11, 29, 6, 30)


def test_cadence_continues_from_previous_slot():
    started = chi(2026, 11, 1, 0, 0)
    last = chi(2026, 11, 29, 6, 30, 2)  # fired 2s after its slot
    now = chi(2026, 11, 29, 6, 31)
    assert nxt(DAY, last=last, started=started, now=now) == chi(2026, 11, 30, 6, 30)
    assert nxt(2 * DAY, last=last, started=started, now=now) == chi(2026, 12, 1, 6, 30)
    week = nxt(7 * DAY, last=last, started=started, now=now)
    assert week == chi(2026, 12, 6, 6, 30)


def test_sub_daily_interval_aligns_to_start_time():
    six = timedelta(hours=6)
    # Slots 00:30, 06:30, 12:30, 18:30 local.
    assert nxt(six, started=chi(2026, 11, 29, 13, 16)) == chi(2026, 11, 29, 18, 30)
    assert nxt(six, started=chi(2026, 11, 29, 1, 0)) == chi(2026, 11, 29, 6, 30)
    last = chi(2026, 11, 29, 18, 30, 1)
    assert nxt(six, last=last, started=chi(2026, 11, 1), now=last) == chi(2026, 11, 30, 0, 30)


def test_wall_clock_is_kept_across_dst():
    # US DST ends 2026-11-01: 06:30 CDT (11:30Z) -> next day 06:30 CST (12:30Z).
    last = chi(2026, 10, 31, 6, 30)
    got = nxt(DAY, last=last, started=chi(2026, 10, 1), now=last)
    assert got == chi(2026, 11, 1, 6, 30)
    assert (got - last) == timedelta(hours=25)


def test_slot_missed_during_downtime_fires_now_and_grid_is_kept():
    last = chi(2026, 11, 27, 6, 30)
    started = chi(2026, 11, 29, 9, 0)  # daemon was down through the 28th's and 29th's slots
    due = nxt(DAY, last=last, started=started, now=started)
    assert due == chi(2026, 11, 28, 6, 30) and due < started  # overdue -> fires at once
    # The catch-up run started at 09:00; the next run is back on the grid.
    caught_up = chi(2026, 11, 29, 9, 0, 5)
    assert nxt(DAY, last=caught_up, started=started, now=caught_up) == chi(2026, 11, 30, 6, 30)


def test_schedule_changed_while_running_does_not_fire_a_past_slot():
    # Daemon up since the 20th; last run 13:16 yesterday under the old floating schedule.
    # Switching to 06:30 at 14:00 today must not fire today's already-past 06:30 slot.
    started = chi(2026, 11, 20, 0, 0)
    last = chi(2026, 11, 28, 13, 16)
    now = chi(2026, 11, 29, 14, 0)
    assert nxt(DAY, last=last, started=started, now=now) == chi(2026, 11, 30, 6, 30)


def test_scheduler_uses_alignment_provider():
    clock = {"now": chi(2026, 11, 29, 13, 16)}
    align = {"value": (time(6, 30), CHI)}
    sched = GenerationScheduler(
        lambda: None,
        lambda: DAY,
        alignment_provider=lambda: align["value"],
        clock=lambda: clock["now"],
    )
    assert sched.next_fire_at() == chi(2026, 11, 30, 6, 30)
    align["value"] = None  # back to the floating cadence
    assert sched.next_fire_at() == chi(2026, 11, 30, 13, 16)


# -- settings ------------------------------------------------------------------------


def test_settings_validation():
    s = Settings(schedule_start="6:30", timezone="America/Chicago")
    assert s.schedule_start == "06:30"
    assert s.schedule_alignment() == (time(6, 30), CHI)
    assert Settings().schedule_alignment() is None
    assert Settings(schedule_start="").schedule_start is None
    Settings(schedule_start="06:30", generation_interval="weekly")
    Settings(schedule_start="06:30", generation_interval=8)
    for bad in ({"schedule_start": "25:00"}, {"schedule_start": "6pm"},
                {"timezone": "Mars/Olympus"},
                {"schedule_start": "06:30", "generation_interval": 36},
                {"schedule_start": "06:30", "generation_interval": 5}):  # fmt: skip
        with pytest.raises(ValueError):
            Settings(**bad)


def test_api_sets_start_time_and_reports_local_next_fire(client):  # noqa: F811
    r = client.put("/settings", json={"schedule_start": "06:30", "timezone": "America/Chicago"})
    assert r.status_code == 200, r.text
    assert r.json()["schedule_start"] == "06:30"
    status = client.get("/status").json()
    local = datetime.fromisoformat(status["next_fire_at_local"])
    assert (local.hour, local.minute) == (6, 30)
    assert local.utcoffset() in (timedelta(hours=-6), timedelta(hours=-5))
    assert datetime.fromisoformat(status["next_fire_at"]) == local

    bad = client.put("/settings", json={"schedule_start": "06:30", "generation_interval": 36})
    assert bad.status_code == 422
    assert client.put("/settings", json={"timezone": "Nowhere/Land"}).status_code == 422
