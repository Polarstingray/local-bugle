"""GenerationRun State pattern: legal and illegal transitions, persistence."""

from __future__ import annotations

import threading

import pytest

from local_bugle.models import (
    PIPELINE_ORDER,
    AbortReason,
    IllegalTransitionError,
    PipelineStage,
    RunStatus,
    TriggerType,
)
from local_bugle.persistence import StateStore
from local_bugle.scheduling import CancelToken, ManagedRun, RunCancelled, state_for
from local_bugle.scheduling.run import ArchivingState, IdleState


@pytest.fixture
def db():
    s = StateStore(":memory:")
    yield s
    s.close()


def test_happy_path_persists_after_every_transition(db):
    run = ManagedRun.create(db)
    assert db.get_run(run.run_id).status is RunStatus.IDLE
    assert db.get_run(run.run_id).trigger_type is TriggerType.SCHEDULED
    for stage in PIPELINE_ORDER:
        run.advance(stage)
        assert run.status is stage.status
        assert db.get_run(run.run_id).status is stage.status
    run.succeed()
    stored = db.get_run(run.run_id)
    assert stored.status is RunStatus.SUCCEEDED
    assert stored.ended_at is not None
    assert run.is_finished


def test_manual_trigger_type(db):
    run = ManagedRun.create(db, TriggerType.MANUAL)
    assert db.get_run(run.run_id).trigger_type is TriggerType.MANUAL


def test_states_are_explicit_objects():
    assert isinstance(state_for(RunStatus.IDLE), IdleState)
    assert isinstance(state_for(RunStatus.ARCHIVING), ArchivingState)
    assert state_for(RunStatus.ARCHIVING).can_succeed
    assert state_for(RunStatus.SUCCEEDED).is_terminal
    assert state_for(RunStatus.COMPOSING).next_stage is PipelineStage.ASSEMBLE


@pytest.mark.parametrize(
    "stage",
    [PipelineStage.DISCOVER, PipelineStage.SCORE, PipelineStage.ARCHIVE],
)
def test_cannot_skip_from_idle(db, stage):
    run = ManagedRun.create(db)
    with pytest.raises(IllegalTransitionError):
        run.advance(stage)
    assert db.get_run(run.run_id).status is RunStatus.IDLE


def test_cannot_repeat_or_go_backwards(db):
    run = ManagedRun.create(db)
    run.advance(PipelineStage.POLL)
    run.advance(PipelineStage.DISCOVER)
    with pytest.raises(IllegalTransitionError):
        run.advance(PipelineStage.DISCOVER)
    with pytest.raises(IllegalTransitionError):
        run.advance(PipelineStage.POLL)
    with pytest.raises(IllegalTransitionError):
        run.advance(PipelineStage.COMPOSE)


def test_succeed_only_from_archiving(db):
    run = ManagedRun.create(db)
    with pytest.raises(IllegalTransitionError):
        run.succeed()
    for stage in PIPELINE_ORDER[:-1]:
        run.advance(stage)
        with pytest.raises(IllegalTransitionError):
            run.succeed()


@pytest.mark.parametrize("stop_after", range(len(PIPELINE_ORDER) + 1))
def test_abort_from_any_non_terminal_state(db, stop_after):
    run = ManagedRun.create(db)
    for stage in PIPELINE_ORDER[:stop_after]:
        run.advance(stage)
    run.abort(AbortReason.TIMEOUT)
    stored = db.get_run(run.run_id)
    assert stored.status is RunStatus.FAILED
    assert stored.abort_reason is AbortReason.TIMEOUT
    assert stored.ended_at is not None


def test_terminal_states_reject_everything(db):
    ok = ManagedRun.create(db)
    for stage in PIPELINE_ORDER:
        ok.advance(stage)
    ok.succeed()
    with pytest.raises(IllegalTransitionError):
        ok.abort(AbortReason.ERROR)
    with pytest.raises(IllegalTransitionError):
        ok.advance(PipelineStage.POLL)
    with pytest.raises(IllegalTransitionError):
        ok.succeed()

    failed = ManagedRun.create(db)
    failed.abort(AbortReason.BUDGET)
    with pytest.raises(IllegalTransitionError):
        failed.abort(AbortReason.ERROR)
    with pytest.raises(IllegalTransitionError):
        failed.succeed()
    # advancing a failed run tells the pipeline to stop, not that it has a bug
    with pytest.raises(RunCancelled):
        failed.advance(PipelineStage.POLL)
    assert db.get_run(failed.run_id).abort_reason is AbortReason.BUDGET


def test_abort_if_active_is_idempotent(db):
    run = ManagedRun.create(db)
    run.advance(PipelineStage.POLL)
    assert run.abort_if_active(AbortReason.TIMEOUT) is True
    assert run.abort_if_active(AbortReason.ERROR) is False
    assert db.get_run(run.run_id).abort_reason is AbortReason.TIMEOUT


def test_abort_if_active_races_have_one_winner(db):
    run = ManagedRun.create(db)
    run.advance(PipelineStage.POLL)
    wins = []
    threads = [
        threading.Thread(target=lambda: wins.append(run.abort_if_active(AbortReason.TIMEOUT)))
        for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wins.count(True) == 1


def test_cancelled_token_blocks_advance(db):
    token = CancelToken()
    run = ManagedRun.create(db)
    run.cancel_check = token.check
    run.advance(PipelineStage.POLL)
    token.cancel(AbortReason.TIMEOUT)
    with pytest.raises(RunCancelled) as exc:
        run.advance(PipelineStage.DISCOVER)
    assert exc.value.reason is AbortReason.TIMEOUT
    assert db.get_run(run.run_id).status is RunStatus.POLLING


def test_unpersisted_run_works_without_store():
    run = ManagedRun.create(None)
    run.advance(PipelineStage.POLL)
    run.abort(AbortReason.ERROR)
    assert run.status is RunStatus.FAILED
    assert "failed" in repr(run)


def test_cancel_token_hooks_and_sleep():
    token = CancelToken()
    calls = []
    token.on_cancel(lambda: calls.append("a"))
    token.sleep(0)  # not cancelled: returns
    assert token.check() is None
    assert token.cancel(AbortReason.TIMEOUT) is True
    assert token.cancel(AbortReason.ERROR) is False
    assert token.reason is AbortReason.TIMEOUT
    token.on_cancel(lambda: calls.append("late"))  # runs immediately
    assert calls == ["a", "late"]
    with pytest.raises(RunCancelled):
        token.sleep(5)
    with pytest.raises(RunCancelled):
        token.raise_if_cancelled()
