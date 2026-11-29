from datetime import UTC, datetime, timedelta

import pytest

from local_bugle.config import Settings
from local_bugle.discovery.budget import AIBudgetTracker, BudgetExhausted
from local_bugle.models import CostEntry, GenerationRun

NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)


def clock():
    return NOW


def test_record_usage_appends_to_ledger(store, run):
    t = AIBudgetTracker(store, run_id=run.run_id, clock=clock)
    t.record_usage(120, 0.002)
    t.record_usage(-5, -1)  # clamped, never negative rows
    entries = store.list_cost_entries(run.run_id)
    assert [(e.tokens, e.cost_usd) for e in entries] == [(120, 0.002), (0, 0.0)]
    assert entries[0].recorded_at == NOW
    assert t.spent == pytest.approx(0.002)
    assert t.tokens_used == 120


def test_no_ceilings_never_exhausts(store, run):
    t = AIBudgetTracker(store, run_id=run.run_id)
    t.record_usage(10**6, 1000.0)
    assert t.check_ceiling() is False
    t.ensure_available()


def test_per_run_ceiling_and_latch(store, run):
    t = AIBudgetTracker(store, run_id=run.run_id, per_run_usd=0.05, clock=clock)
    t.record_usage(100, 0.03)
    assert t.check_ceiling() is False
    t.record_usage(100, 0.02)
    assert t.check_ceiling() is True
    assert "per-run" in t.exhausted_reason
    with pytest.raises(BudgetExhausted) as exc:
        t.ensure_available()
    assert exc.value.reason == t.exhausted_reason
    # Latched for the rest of the run even if the ceiling is raised.
    t.per_run_usd = 100
    assert t.check_ceiling() is True and t.exhausted


def test_per_run_seeds_from_ledger_and_ignores_other_runs(store, run):
    other = GenerationRun()
    store.create_run(other)
    store.append_cost_entry(CostEntry(tokens=1, cost_usd=5.0, run_id=other.run_id))
    store.append_cost_entry(CostEntry(tokens=1, cost_usd=0.04, run_id=run.run_id))
    t = AIBudgetTracker(store, run_id=run.run_id, per_run_usd=0.05)
    assert t.spent == pytest.approx(0.04)
    assert t.check_ceiling() is False
    t.record_usage(1, 0.01)
    assert t.check_ceiling() is True


def test_per_period_ceiling_counts_all_runs_in_window(store, run):
    old = GenerationRun()
    store.create_run(old)
    # Outside the 30-day window: ignored.
    store.append_cost_entry(
        CostEntry(tokens=1, cost_usd=50.0, run_id=old.run_id, recorded_at=NOW - timedelta(days=31))
    )
    # Inside the window from an earlier run: counted.
    store.append_cost_entry(
        CostEntry(tokens=1, cost_usd=0.9, run_id=old.run_id, recorded_at=NOW - timedelta(days=2))
    )
    t = AIBudgetTracker(store, run_id=run.run_id, per_period_usd=1.0, period_days=30, clock=clock)
    assert t.period_start() == NOW - timedelta(days=30)
    assert t.period_spent() == pytest.approx(0.9)
    assert t.check_ceiling() is False
    t.record_usage(10, 0.1)
    assert t.check_ceiling() is True
    assert "30-day" in t.exhausted_reason


def test_either_ceiling_triggers(store, run):
    t = AIBudgetTracker(store, run_id=run.run_id, per_run_usd=10, per_period_usd=0.01, clock=clock)
    t.record_usage(1, 0.01)
    assert t.check_ceiling() is True


def test_zero_ceiling_exhausted_immediately(store):
    assert AIBudgetTracker(store, per_run_usd=0).check_ceiling() is True


def test_from_settings(store, run):
    s = Settings(budget={"per_run_usd": 0.5, "per_period_usd": 5, "period_days": 7})
    t = AIBudgetTracker.from_settings(store, s, run_id=run.run_id)
    assert (t.per_run_usd, t.per_period_usd, t.period_days) == (0.5, 5, 7)
    t2 = AIBudgetTracker.from_settings(store, s.budget)
    assert t2.run_id is None


@pytest.mark.parametrize(
    "kwargs", [{"per_run_usd": -1}, {"per_period_usd": -1}, {"period_days": 0}]
)
def test_validation(store, kwargs):
    with pytest.raises(ValueError):
        AIBudgetTracker(store, **kwargs)
