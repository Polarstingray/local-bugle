"""GenerationPipeline: the fixed shape of one generation run (Template Method).

:meth:`GenerationPipeline.execute` walks the stages in a fixed order:
poll -> discover -> score -> compose -> assemble -> export -> archive. Only the
strategy objects in :class:`PipelineComponents` vary from run to run. For
every stage the pipeline

1. checks the run's :class:`~local_bugle.scheduling.CancelToken`,
2. ``advance``-s the :class:`~local_bugle.scheduling.ManagedRun`, which
   persists the new status,
3. publishes ``StageAdvanced``,
4. runs the stage hook (``_poll`` ... ``_archive``; subclasses may override
   them) and persists that stage's output (articles, chapters, paper).

Outcomes, in the order the design describes them:

* **Budget ceiling** (Scenario 3): the remaining articles are marked
  ``SKIPPED`` and the run carries on to assembly with what it has. It is never
  a failure.
* **Timeout** (Scenario 4): the monitor cancels the token. The pipeline sees it
  between stages, inside the per-interest and per-article loops, or during
  export back-off, and the run is aborted with ``TIMEOUT``. Nothing is exported
  or archived after that, and ``RunFailed`` is published.
* **Every export destination exhausted** (Fig. run-state): the run is aborted
  with ``ALL_DESTINATIONS_EXHAUSTED`` and ``RunFailed`` is published. If only
  some destinations failed, the run still succeeds and
  ``RunSucceeded.partial_failures`` lists the failed destination ids
  (Scenario 2).
* **Zero chapters**: *documented choice*. The run still assembles a short
  "no stories" issue (the assembler prints a "No stories" note) and delivers
  it, and the run **succeeds**. A ``StageNote`` explains why the issue is
  empty. Reasoning: Scenario 3 says a tighter budget must "shorten the paper,
  not break the run", and an empty issue is the limit of that. It also tells
  the reader that the daemon is alive and the schedule ran, rather than paging
  them with a failure for a quiet news day or an unconfigured source.
* **Anything unexpected** escaping a stage aborts the run with ``ERROR``.

Non-fatal problems (an interest source that could not be polled, an archive
or prune failure, articles that could not be composed) are published as
:class:`StageNote` events. The ``Logger`` records them and notifications ignore
them, so observability is still driven only by events.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from local_bugle.discovery.budget import BudgetExhausted
from local_bugle.discovery.discoverer import DiscoveryCancelled
from local_bugle.models import (
    PIPELINE_ORDER,
    AbortReason,
    Article,
    ArticleDecision,
    Chapter,
    Event,
    Interest,
    InterestsDropped,
    Paper,
    PipelineStage,
    RunFailed,
    RunSucceeded,
    StageAdvanced,
    utcnow,
)
from local_bugle.observability import EventBus
from local_bugle.persistence import StateStore
from local_bugle.scheduling.run import ManagedRun, RunCancelled
from local_bugle.scheduling.scheduler import CancelToken

__all__ = [
    "GenerationPipeline",
    "PipelineComponents",
    "RunContext",
    "RunOutcome",
    "StageNote",
]

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Events / results
# ---------------------------------------------------------------------------


@dataclass(kw_only=True, slots=True)
class StageNote(Event):
    """A non-fatal observation about a stage, for the log (not a notification)."""

    stage: PipelineStage
    message: str

    def detail(self) -> str:
        return f"stage={self.stage.value} message={self.message!r}"


@dataclass(slots=True)
class RunOutcome:
    """What :meth:`GenerationPipeline.execute` returns."""

    run_id: str
    succeeded: bool
    paper: Paper | None = None
    partial_failures: list[str] = field(default_factory=list)
    abort_reason: AbortReason | None = None
    message: str = ""
    chapters: int = 0


# ---------------------------------------------------------------------------
# Components (the strategies plugged into each stage)
# ---------------------------------------------------------------------------


class _Closable(Protocol):
    def close(self) -> None: ...


@dataclass
class PipelineComponents:
    """Per-run collaborators, built fresh from the current settings for every run.

    The types are deliberately duck-typed so tests can use simple fakes. The
    real objects are ``InterestStore``, ``ArticleDiscoverer``, ``RelevanceEngine``,
    ``ChapterComposer``, ``PaperAssembler``, ``ExportManager``,
    ``PaperRetentionManager`` and ``PerDestinationRetentionManager``.
    """

    interest_store: Any
    discoverer: Any
    relevance: Any
    composer: Any
    assembler: Any
    export_manager: Any
    paper_retention: Any | None = None
    destination_retention: Any | None = None
    #: The destinations ``export_manager`` delivers to (also pruned in ARCHIVE).
    destinations: Sequence[Any] = ()
    budget: Any | None = None
    #: Rows that could not be built (``"source:<id>"`` / ``"destination:<id>"`` -> error).
    build_errors: dict[str, str] = field(default_factory=dict)
    #: Called once the run ends (close HTTP clients etc.).
    closers: list[Callable[[], Any]] = field(default_factory=list)

    def close(self) -> None:
        for closer in self.closers:
            try:
                closer()
            except Exception:  # pragma: no cover - defensive
                log.exception("closing a pipeline component failed")


@dataclass
class RunContext:
    """Mutable state handed from stage to stage within one run."""

    run: ManagedRun
    components: PipelineComponents
    token: CancelToken
    interests: list[Interest] = field(default_factory=list)
    candidates: dict[str, list[Article]] = field(default_factory=dict)
    included: list[Article] = field(default_factory=list)
    chapters: list[Chapter] = field(default_factory=list)
    paper: Paper | None = None
    partial_failures: list[str] = field(default_factory=list)

    @property
    def run_id(self) -> str:
        return self.run.run_id

    @property
    def all_articles(self) -> list[Article]:
        return [a for articles in self.candidates.values() for a in articles]


class _Abort(Exception):
    """Internal: stop the run with ``reason`` (handled in ``execute``)."""

    def __init__(self, reason: AbortReason, message: str = "") -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------


class GenerationPipeline:
    """Template Method over the seven fixed stages."""

    def __init__(
        self,
        store: StateStore,
        bus: EventBus,
        *,
        clock: Callable[[], datetime] = utcnow,
        paper_link: Callable[[Paper], str | None] | None = None,
    ) -> None:
        self.store = store
        self.bus = bus
        self.clock = clock
        self.paper_link = paper_link
        self._hooks: dict[PipelineStage, Callable[[RunContext], None]] = {
            PipelineStage.POLL: self._poll,
            PipelineStage.DISCOVER: self._discover,
            PipelineStage.SCORE: self._score,
            PipelineStage.COMPOSE: self._compose,
            PipelineStage.ASSEMBLE: self._assemble,
            PipelineStage.EXPORT: self._export,
            PipelineStage.ARCHIVE: self._archive,
        }

    # -- template method ---------------------------------------------------------

    def execute(
        self, run: ManagedRun, components: PipelineComponents, token: CancelToken
    ) -> RunOutcome:
        """Run every stage in order and finish the run as SUCCEEDED or FAILED."""
        if run.cancel_check is None:
            run.cancel_check = token.check
        ctx = RunContext(run=run, components=components, token=token)
        discoverer = components.discoverer
        if hasattr(discoverer, "reset"):
            discoverer.reset()
        if hasattr(discoverer, "cancel"):
            token.on_cancel(discoverer.cancel)
        for key, error in components.build_errors.items():
            self._note(ctx, PipelineStage.POLL, f"{key} not configured correctly: {error}")
        try:
            for stage in PIPELINE_ORDER:
                token.raise_if_cancelled()
                run.advance(stage)
                self.bus.publish(StageAdvanced(run_id=run.run_id, stage=stage))
                self._hooks[stage](ctx)
            token.raise_if_cancelled()
            run.succeed()
        except (RunCancelled, DiscoveryCancelled) as exc:
            reason = token.reason or getattr(exc, "reason", None) or AbortReason.TIMEOUT
            return self._failed(ctx, reason, _cancel_message(run, reason))
        except _Abort as exc:
            return self._failed(ctx, exc.reason, exc.message)
        except Exception as exc:
            log.exception("run %s failed unexpectedly", run.run_id)
            return self._failed(ctx, AbortReason.ERROR, f"{type(exc).__name__}: {exc}"[:300])
        finally:
            components.close()

        link = self.paper_link(ctx.paper) if self.paper_link and ctx.paper else None
        self.bus.publish(
            RunSucceeded(
                run_id=run.run_id,
                paper=ctx.paper,
                paper_link=link,
                partial_failures=list(ctx.partial_failures),
            )
        )
        return RunOutcome(
            run_id=run.run_id,
            succeeded=True,
            paper=ctx.paper,
            partial_failures=list(ctx.partial_failures),
            chapters=len(ctx.chapters),
        )

    def fail(self, run: ManagedRun, reason: AbortReason, message: str = "") -> bool:
        """Abort ``run`` (if still active) and publish ``RunFailed``. Idempotent.

        Shared by the pipeline thread and the timeout monitor's forced abort, so
        exactly one ``RunFailed`` is published per run.
        """
        if not run.abort_if_active(reason):
            return False
        self.bus.publish(RunFailed(run_id=run.run_id, reason=reason, message=message))
        return True

    def _failed(self, ctx: RunContext, reason: AbortReason, message: str) -> RunOutcome:
        self.fail(ctx.run, reason, message)
        return RunOutcome(
            run_id=ctx.run_id,
            succeeded=False,
            paper=ctx.paper,
            partial_failures=list(ctx.partial_failures),
            abort_reason=ctx.run.run.abort_reason or reason,
            message=message,
            chapters=len(ctx.chapters),
        )

    # -- stage hooks ---------------------------------------------------------------

    def _poll(self, ctx: RunContext) -> None:
        store = ctx.components.interest_store
        result = store.poll_all()
        for source_id, error in getattr(result, "failures", {}).items():
            self._note(ctx, PipelineStage.POLL, f"interest source {source_id} failed: {error}")
        dropped = store.expire_stale()
        if dropped:
            self.bus.publish(InterestsDropped(run_id=ctx.run_id, interests=list(dropped)))
        ctx.interests = list(store.active_interests())
        if not ctx.interests:
            self._note(ctx, PipelineStage.POLL, "no active interests")

    def _discover(self, ctx: RunContext) -> None:
        discoverer = ctx.components.discoverer
        for interest in ctx.interests:
            ctx.token.raise_if_cancelled()
            ctx.candidates[interest.interest_id] = list(discoverer.discover(interest))
        ctx.token.raise_if_cancelled()
        self.store.save_articles(ctx.run_id, ctx.all_articles)

    def _score(self, ctx: RunContext) -> None:
        engine = ctx.components.relevance
        by_id = {i.interest_id: i for i in ctx.interests}
        for interest_id, articles in ctx.candidates.items():
            ctx.token.raise_if_cancelled()
            if not articles:
                continue
            try:
                engine.score_all(by_id[interest_id], articles)
            except BudgetExhausted:
                _mark_unscored(articles, ArticleDecision.SKIPPED)
            except (RunCancelled, DiscoveryCancelled):
                raise
            except Exception as exc:
                log.exception("scoring failed for interest %s", interest_id)
                _mark_unscored(articles, ArticleDecision.EXCLUDED)
                self._note(ctx, PipelineStage.SCORE, f"scoring failed for one interest: {exc}")
        self.store.save_articles(ctx.run_id, ctx.all_articles)
        ctx.included = [a for a in ctx.all_articles if a.decision is ArticleDecision.INCLUDED]
        if _budget_exhausted(ctx.components.budget):
            self._note(ctx, PipelineStage.SCORE, "AI budget ceiling reached; articles skipped")

    def _compose(self, ctx: RunContext) -> None:
        composer = ctx.components.composer
        failed = 0
        for position, article in enumerate(ctx.included):
            ctx.token.raise_if_cancelled()
            try:
                chapter = composer.compose(article, order_index=len(ctx.chapters))
            except BudgetExhausted:
                skipped = ctx.included[position:]
                for a in skipped:
                    a.decision = ArticleDecision.SKIPPED
                self.store.save_articles(ctx.run_id, skipped)
                self._note(
                    ctx,
                    PipelineStage.COMPOSE,
                    f"AI budget ceiling reached; {len(skipped)} article(s) skipped",
                )
                break
            except (RunCancelled, DiscoveryCancelled):
                raise
            except Exception as exc:  # ComposeError or an unexpected per-article failure
                failed += 1
                log.info("could not compose article %s: %s", article.article_id, exc)
                continue
            ctx.chapters.append(chapter)
        if failed:
            self._note(ctx, PipelineStage.COMPOSE, f"{failed} article(s) could not be composed")
        self.store.save_chapters(ctx.run_id, ctx.chapters)

    def _assemble(self, ctx: RunContext) -> None:
        if not ctx.chapters:
            self._note(
                ctx,
                PipelineStage.ASSEMBLE,
                "no chapters this run; assembling a short 'no stories' issue",
            )
        issue_number = len(self.store.list_papers()) + 1
        paper = ctx.components.assembler.assemble(
            ctx.chapters, ctx.run_id, generated_at=self.clock(), issue_number=issue_number
        )
        self.store.save_paper(paper)
        ctx.paper = paper

    def _export(self, ctx: RunContext) -> None:
        assert ctx.paper is not None
        # Destinations that could not be built (e.g. a missing secret env var) are
        # skipped; report them as failed deliveries rather than as "none configured".
        prefix = "export destination "
        skipped = [
            key[len(prefix) :] for key in ctx.components.build_errors if key.startswith(prefix)
        ]
        if skipped:
            self._note(
                ctx,
                PipelineStage.EXPORT,
                f"{len(skipped)} export destination(s) skipped because of configuration"
                f" errors (see the poll-stage notes): {', '.join(skipped)}",
            )
            ctx.partial_failures.extend(skipped)
        elif not ctx.components.destinations:
            self._note(ctx, PipelineStage.EXPORT, "no export destinations configured")
        report = ctx.components.export_manager.deliver_all(ctx.paper)
        ctx.token.raise_if_cancelled()
        if report.all_exhausted:
            raise _Abort(
                AbortReason.ALL_DESTINATIONS_EXHAUSTED,
                "every export destination failed: " + ", ".join(report.failed_destinations),
            )
        ctx.partial_failures.extend(report.failed_destinations)

    def _archive(self, ctx: RunContext) -> None:
        retention = ctx.components.paper_retention
        if retention is not None:
            try:
                result = retention.archive_expired(self.clock())
            except Exception as exc:
                log.exception("archiving expired papers failed")
                self._note(ctx, PipelineStage.ARCHIVE, f"archiving failed: {exc}")
            else:
                if result is not None:
                    self._note(
                        ctx,
                        PipelineStage.ARCHIVE,
                        f"archived {len(result.paper_ids)} paper(s)"
                        f" into {result.archive_path.name}",
                    )
        pruner = ctx.components.destination_retention
        if pruner is not None and ctx.components.destinations:
            outcome = pruner.prune_all(ctx.components.destinations, self.clock())
            for destination_id, removed in outcome.items():
                if removed is None:
                    self._note(ctx, PipelineStage.ARCHIVE, f"pruning {destination_id} failed")
                elif removed:
                    message = f"pruned {removed} issue(s) from {destination_id}"
                    self._note(ctx, PipelineStage.ARCHIVE, message)

    # -- helpers ---------------------------------------------------------------------

    def _note(self, ctx: RunContext, stage: PipelineStage, message: str) -> None:
        self.bus.publish(StageNote(run_id=ctx.run_id, stage=stage, message=message))


def _mark_unscored(articles: Iterable[Article], decision: ArticleDecision) -> None:
    for article in articles:
        if article.decision is None:
            article.decision = decision


def _budget_exhausted(budget: Any) -> bool:
    return bool(budget is not None and getattr(budget, "exhausted", False))


def _cancel_message(run: ManagedRun, reason: AbortReason) -> str:
    if reason is AbortReason.TIMEOUT:
        stage = run.run.current_stage
        where = f" during {stage.value}" if stage is not None else ""
        return f"generation timeout exceeded{where}; run aborted (no export, no archival)"
    return f"run cancelled ({reason.value})"
