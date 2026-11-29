"""GenerationPipeline with fake strategies: Scenarios 1-3 and the edge outcomes."""

from __future__ import annotations

from datetime import timedelta

from orch_fakes import FakeComposer, FakeDestination, FakeFactory

from local_bugle.models import (
    PIPELINE_ORDER,
    AbortReason,
    ArticleDecision,
    Interest,
    RunStatus,
    utcnow,
)
from local_bugle.pipeline import GenerationPipeline
from local_bugle.scheduling import CancelToken, ManagedRun


def _run(store, bus, settings, factory):
    pipeline = GenerationPipeline(store, bus)
    token = CancelToken()
    run = ManagedRun.create(store)
    components = factory(settings, run.run_id, token)
    return run, pipeline.execute(run, components, token)


def test_scenario1_happy_path(store, bus, recorder, settings, tmp_path):
    factory = FakeFactory(store, bus, tmp_path / "papers")
    run, outcome = _run(store, bus, settings, factory)

    assert outcome.succeeded and outcome.partial_failures == []
    stored = store.get_run(run.run_id)
    assert stored.status is RunStatus.SUCCEEDED and stored.ended_at is not None

    stages = [e.stage for e in recorder.of("StageAdvanced")]
    assert stages == list(PIPELINE_ORDER)
    assert recorder.types()[-1] == "RunSucceeded"
    assert recorder.of("RunSucceeded")[0].paper.paper_id == outcome.paper.paper_id
    assert not recorder.of("RunFailed")

    # every stage's output was persisted
    articles = store.list_articles(run.run_id)
    assert len(articles) == 4
    assert sum(a.decision is ArticleDecision.INCLUDED for a in articles) == 2
    chapters = store.list_chapters(run.run_id)
    assert [c.order_index for c in chapters] == [0, 1]
    assert store.get_paper(outcome.paper.paper_id) is not None
    assert all(d.delivered == [outcome.paper.paper_id] for d in factory.destinations)
    attempts = store.list_export_attempts(outcome.paper.paper_id)
    assert len(attempts) == 2
    assert factory.retention.calls == 1 and factory.pruner.calls == 1
    assert factory.discoverer.resets == 1


def test_poll_publishes_dropped_interests(store, bus, recorder, settings, tmp_path):
    past = utcnow() - timedelta(days=40)
    store.upsert_interests(
        [Interest("src", "Old topic", discovered_at=past, expires_at=past + timedelta(days=30))]
    )
    _run(store, bus, settings, FakeFactory(store, bus, tmp_path / "papers"))
    dropped = recorder.of("InterestsDropped")
    assert len(dropped) == 1
    assert [i.value for i in dropped[0].interests] == ["Old topic"]


def test_scenario2_partial_destination_failure_still_succeeds(
    store, bus, recorder, settings, tmp_path
):
    dests = [FakeDestination("email", fail=True), FakeDestination("kavita")]
    factory = FakeFactory(store, bus, tmp_path / "papers", destinations=dests)
    run, outcome = _run(store, bus, settings, factory)
    assert outcome.succeeded
    assert outcome.partial_failures == ["email"]
    assert recorder.of("RunSucceeded")[0].partial_failures == ["email"]
    assert len(recorder.of("ExportExhausted")) == 1
    assert store.get_run(run.run_id).status is RunStatus.SUCCEEDED


def test_all_destinations_exhausted_fails_run_without_archival(
    store, bus, recorder, settings, tmp_path
):
    dests = [FakeDestination("email", fail=True), FakeDestination("kavita", fail=True)]
    factory = FakeFactory(store, bus, tmp_path / "papers", destinations=dests)
    run, outcome = _run(store, bus, settings, factory)
    assert not outcome.succeeded
    assert outcome.abort_reason is AbortReason.ALL_DESTINATIONS_EXHAUSTED
    stored = store.get_run(run.run_id)
    assert stored.status is RunStatus.FAILED
    assert stored.abort_reason is AbortReason.ALL_DESTINATIONS_EXHAUSTED
    failed = recorder.of("RunFailed")
    assert len(failed) == 1 and failed[0].reason is AbortReason.ALL_DESTINATIONS_EXHAUSTED
    assert factory.retention.calls == 0 and factory.pruner.calls == 0
    assert not recorder.of("RunSucceeded")


def test_scenario3_budget_hit_skips_remaining_and_continues(
    store, bus, recorder, settings, tmp_path
):
    factory = FakeFactory(store, bus, tmp_path / "papers", composer=FakeComposer(budget_after=1))
    run, outcome = _run(store, bus, settings, factory)
    assert outcome.succeeded
    assert outcome.chapters == 1
    assert factory.assembler.calls == [1]
    decisions = [a.decision for a in store.list_articles(run.run_id)]
    assert decisions.count(ArticleDecision.SKIPPED) == 1
    notes = [e.message for e in recorder.of("StageNote")]
    assert any("budget" in n for n in notes)


def test_zero_chapters_still_assembles_no_stories_issue(store, bus, recorder, settings, tmp_path):
    composer = FakeComposer(fail_titles={"Chess story 0", "Rust lang story 0"})
    factory = FakeFactory(store, bus, tmp_path / "papers", composer=composer)
    run, outcome = _run(store, bus, settings, factory)
    assert outcome.succeeded and outcome.chapters == 0
    assert factory.assembler.calls == [0]
    assert outcome.paper is not None
    notes = " | ".join(e.message for e in recorder.of("StageNote"))
    assert "no chapters" in notes and "could not be composed" in notes


def test_no_destinations_succeeds_and_notes_it(store, bus, recorder, settings, tmp_path):
    factory = FakeFactory(store, bus, tmp_path / "papers", destinations=[])
    _, outcome = _run(store, bus, settings, factory)
    assert outcome.succeeded
    assert any("no export destinations" in e.message for e in recorder.of("StageNote"))


def test_misconfigured_destination_is_reported_not_silent(store, bus, recorder, settings, tmp_path):
    factory = FakeFactory(store, bus, tmp_path / "papers", destinations=[])
    pipeline = GenerationPipeline(store, bus)
    token = CancelToken()
    run = ManagedRun.create(store)
    components = factory(settings, run.run_id, token)
    components.build_errors = {
        "export destination d1": "email secret environment variable 'SMTP_PASSWORD' is not set"
    }
    outcome = pipeline.execute(run, components, token)

    assert outcome.succeeded and outcome.partial_failures == ["d1"]
    notes = [e.message for e in recorder.of("StageNote")]
    assert not any("no export destinations configured" in n for n in notes)
    assert any("1 export destination(s) skipped" in n and "d1" in n for n in notes)


def test_unexpected_stage_error_fails_with_error(store, bus, recorder, settings, tmp_path):
    factory = FakeFactory(store, bus, tmp_path / "papers")

    def boom(*a, **k):
        raise ValueError("layout exploded")

    factory.assembler.assemble = boom
    run, outcome = _run(store, bus, settings, factory)
    assert not outcome.succeeded and outcome.abort_reason is AbortReason.ERROR
    assert "layout exploded" in recorder.of("RunFailed")[0].message
    assert store.get_run(run.run_id).status is RunStatus.FAILED
    assert factory.export_calls == 0


def test_cancel_before_start_aborts_with_timeout(store, bus, recorder, settings, tmp_path):
    factory = FakeFactory(store, bus, tmp_path / "papers")
    pipeline = GenerationPipeline(store, bus)
    token = CancelToken()
    run = ManagedRun.create(store)
    components = factory(settings, run.run_id, token)
    token.cancel(AbortReason.TIMEOUT)
    outcome = pipeline.execute(run, components, token)
    assert outcome.abort_reason is AbortReason.TIMEOUT
    assert store.get_run(run.run_id).status is RunStatus.FAILED
    assert not recorder.of("StageAdvanced")
    assert len(recorder.of("RunFailed")) == 1


def test_non_fatal_stage_problems_become_notes(store, bus, recorder, settings, tmp_path):
    from types import SimpleNamespace

    from orch_fakes import FakeRelevance

    factory = FakeFactory(store, bus, tmp_path / "papers")

    class BrokenRetention:
        def archive_expired(self, now=None):
            raise OSError("disk full")

    class FailingPruner:
        def prune_all(self, destinations, now=None):
            return {"kavita": None, "email": 3}

    class FlakyRelevance(FakeRelevance):
        def score_all(self, interest, articles):
            if interest.value == "Chess":
                raise RuntimeError("embedder crashed")
            return super().score_all(interest, articles)

    pipeline = GenerationPipeline(store, bus)
    token = CancelToken()
    run = ManagedRun.create(store)
    components = factory(settings, run.run_id, token)
    components.paper_retention = BrokenRetention()
    components.destination_retention = FailingPruner()
    components.relevance = FlakyRelevance()
    components.build_errors = {"interest source bad": "missing env var PLEX_TOKEN"}
    components.budget = SimpleNamespace(exhausted=True)
    outcome = pipeline.execute(run, components, token)

    assert outcome.succeeded and outcome.chapters == 1
    notes = " | ".join(e.message for e in recorder.of("StageNote"))
    for fragment in (
        "archiving failed: disk full",
        "pruning kavita failed",
        "pruned 3 issue(s) from email",
        "scoring failed for one interest",
        "interest source bad not configured correctly",
        "AI budget ceiling reached",
    ):
        assert fragment in notes
    chess = [a for a in store.list_articles(run.run_id) if a.title.startswith("Chess")]
    assert all(a.decision is ArticleDecision.EXCLUDED for a in chess)


def test_archive_result_and_paper_link(store, bus, recorder, settings, tmp_path):
    from pathlib import Path
    from types import SimpleNamespace

    factory = FakeFactory(store, bus, tmp_path / "papers")

    class Retention:
        def archive_expired(self, now=None):
            return SimpleNamespace(paper_ids=["a", "b"], archive_path=Path("/x/arch.tar.gz"))

    pipeline = GenerationPipeline(
        store, bus, paper_link=lambda p: f"http://bugle/papers/{p.paper_id}"
    )
    token = CancelToken()
    run = ManagedRun.create(store)
    components = factory(settings, run.run_id, token)
    components.paper_retention = Retention()
    outcome = pipeline.execute(run, components, token)
    assert any(
        "archived 2 paper(s) into arch.tar.gz" in e.message for e in recorder.of("StageNote")
    )
    assert recorder.of("RunSucceeded")[0].paper_link.endswith(outcome.paper.paper_id)


def test_timeout_during_export_backoff_stops_without_archival(
    store, bus, recorder, settings, tmp_path
):
    import threading
    import time

    from local_bugle.export import ExportManager

    dests = [FakeDestination("email", fail=True)]
    factory = FakeFactory(store, bus, tmp_path / "papers", destinations=dests)
    pipeline = GenerationPipeline(store, bus)
    token = CancelToken()
    run = ManagedRun.create(store)
    components = factory(settings, run.run_id, token)
    components.export_manager = ExportManager(
        dests, store, bus, backoff_seconds=30, sleep=token.sleep
    )
    threading.Timer(0.1, token.cancel).start()
    started = time.monotonic()
    outcome = pipeline.execute(run, components, token)
    assert time.monotonic() - started < 5
    assert outcome.abort_reason is AbortReason.TIMEOUT
    assert "during export" in recorder.of("RunFailed")[0].message
    assert factory.retention.calls == 0
    assert store.get_run(run.run_id).status is RunStatus.FAILED
