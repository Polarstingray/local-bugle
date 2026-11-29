from datetime import UTC, datetime, timedelta

import pytest

from local_bugle.models import (
    PIPELINE_ORDER,
    AbortReason,
    Article,
    ArticleCandidate,
    Chapter,
    ExportAttempted,
    ExportExhausted,
    GenerationRun,
    IllegalTransitionError,
    Interest,
    InterestsDropped,
    LLMResponse,
    Paper,
    PipelineStage,
    RunFailed,
    RunStatus,
    RunSucceeded,
    StageAdvanced,
    ensure_utc,
    new_id,
)

NOW = datetime(2026, 11, 28, 6, 0, tzinfo=UTC)


def test_interest_expiry():
    i = Interest(source_id="s", value="Dune", expires_at=NOW)
    assert i.is_expired(NOW)
    assert i.is_expired(NOW + timedelta(seconds=1))
    assert not i.is_expired(NOW - timedelta(seconds=1))
    assert not Interest(source_id="s", value="x").is_expired(NOW)


def test_interest_expiry_naive_now_is_treated_as_utc():
    i = Interest(source_id="s", value="x", expires_at=NOW)
    assert i.is_expired(datetime(2026, 11, 28, 7, 0))


def test_ids_are_unique_and_defaults_utc():
    assert new_id() != new_id()
    assert Interest(source_id="s", value="x").discovered_at.tzinfo is not None
    assert ensure_utc(datetime(2026, 1, 1)).tzinfo is UTC


def test_article_candidate_alias_and_chapter_for_article():
    assert ArticleCandidate is Article
    a = Article(url="https://ex.com/a", title="T", source_name="Ex")
    ch = Chapter.for_article(a, "summary", "excerpt", 0)
    assert ch.article_id == a.article_id
    assert ch.article is a
    assert ch.attribution == "Ex — https://ex.com/a"


def test_llm_response_total_tokens():
    assert LLMResponse(text="x", input_tokens=10, output_tokens=5).total_tokens == 15


def test_paper_is_archived():
    p = Paper(run_id="r", pdf_path="a.pdf")
    assert not p.is_archived
    p.archived_at = NOW
    assert p.is_archived


def test_stage_status_mapping_and_order():
    assert PIPELINE_ORDER[0] is PipelineStage.POLL
    assert PIPELINE_ORDER[-1] is PipelineStage.ARCHIVE
    assert PipelineStage.SCORE.status is RunStatus.SCORING
    assert RunStatus.FAILED.is_terminal and not RunStatus.POLLING.is_terminal


def test_abort_reason_timed_out_alias():
    assert AbortReason.TIMED_OUT is AbortReason.TIMEOUT
    assert AbortReason("timeout") is AbortReason.TIMEOUT


def test_run_happy_path():
    run = GenerationRun()
    assert run.status is RunStatus.IDLE and run.current_stage is None
    for stage in PIPELINE_ORDER:
        run.advance(stage)
        assert run.status is stage.status
        assert run.current_stage is stage
    run.succeed(NOW)
    assert run.status is RunStatus.SUCCEEDED
    assert run.ended_at == NOW
    assert run.is_finished


def test_run_illegal_transitions():
    run = GenerationRun()
    with pytest.raises(IllegalTransitionError):
        run.advance(PipelineStage.DISCOVER)  # skipping POLL
    with pytest.raises(IllegalTransitionError):
        run.succeed()
    run.advance(PipelineStage.POLL)
    with pytest.raises(IllegalTransitionError):
        run.advance(PipelineStage.POLL)  # repeating
    run.abort(AbortReason.TIMEOUT, NOW)
    assert run.status is RunStatus.FAILED
    assert run.abort_reason is AbortReason.TIMEOUT
    assert run.ended_at == NOW
    with pytest.raises(IllegalTransitionError):
        run.abort(AbortReason.ERROR)
    with pytest.raises(IllegalTransitionError):
        run.advance(PipelineStage.DISCOVER)


def test_events_type_and_detail():
    i = Interest(source_id="s", value="Dune")
    assert StageAdvanced(run_id="r", stage=PipelineStage.POLL).detail() == "stage=poll"
    dropped = InterestsDropped(run_id="r", interests=[i])
    assert dropped.event_type == "InterestsDropped"
    assert "count=1" in dropped.detail() and "'Dune'" in dropped.detail()
    att = ExportAttempted(paper_id="p", destination_id="d", attempt_number=2, success=False)
    assert att.detail() == "destination=d attempt=2 outcome=failure"
    ex = ExportExhausted(paper_id="p", destination_id="d", attempts=3, message="smtp timeout")
    assert ex.detail() == "destination=d attempts=3 message='smtp timeout'"
    ok = RunSucceeded(run_id="r", partial_failures=["email"])
    assert ok.detail() == "partial_failures=[email]"
    fail = RunFailed(run_id="r", reason=AbortReason.BUDGET)
    assert fail.event_type == "RunFailed" and fail.detail() == "reason=budget"
    assert fail.occurred_at.tzinfo is not None
