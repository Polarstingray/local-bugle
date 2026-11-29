"""Domain model for The Local Bugle.

Plain dataclasses and enums shared by every subsystem. Nothing in this module
performs I/O; persistence lives in :mod:`local_bugle.persistence` and event
delivery in :mod:`local_bugle.observability`.

All datetimes are timezone-aware UTC. Use :func:`utcnow` rather than
``datetime.now()`` and :func:`ensure_utc` at system boundaries.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

# ---------------------------------------------------------------------------
# Time / id helpers
# ---------------------------------------------------------------------------


def utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(UTC)


def ensure_utc(value: datetime) -> datetime:
    """Return ``value`` as an aware UTC datetime (naive values are assumed UTC)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def new_id() -> str:
    """Return a new random identifier (hex UUID4)."""
    return uuid.uuid4().hex


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class SourceType(StrEnum):
    """The four v1 interest-source kinds (Req. §8)."""

    PLEX = "plex"
    KAVITA = "kavita"
    RSS = "rss"
    FILE = "file"


class DestinationType(StrEnum):
    """The three v1 export-destination kinds (Req. §10)."""

    KAVITA = "kavita"
    CALIBRE = "calibre"
    EMAIL = "email"


class ArticleDecision(StrEnum):
    """Outcome of relevance scoring for one article.

    ``SKIPPED`` marks articles never judged because the AI budget ceiling was
    reached (Scenario 3); they are not composed into chapters.
    """

    INCLUDED = "included"
    EXCLUDED = "excluded"
    SKIPPED = "skipped"


class ExportAttemptStatus(StrEnum):
    """Result of one delivery attempt (``export_attempts.status``)."""

    SUCCESS = "success"
    FAILURE = "failure"


class TriggerType(StrEnum):
    """What started a run: the scheduler, or ``POST /runs`` (manual)."""

    SCHEDULED = "scheduled"
    MANUAL = "manual"


class RunStatus(StrEnum):
    """Lifecycle states of a :class:`GenerationRun` (State pattern, Fig. run-state)."""

    IDLE = "idle"
    POLLING = "polling"
    DISCOVERING = "discovering"
    SCORING = "scoring"
    COMPOSING = "composing"
    ASSEMBLING = "assembling"
    EXPORTING = "exporting"
    ARCHIVING = "archiving"
    SUCCEEDED = "succeeded"
    FAILED = "failed"

    @property
    def is_terminal(self) -> bool:
        return self in (RunStatus.SUCCEEDED, RunStatus.FAILED)


class PipelineStage(StrEnum):
    """The fixed, ordered stages of a generation run (Template Method)."""

    POLL = "poll"
    DISCOVER = "discover"
    SCORE = "score"
    COMPOSE = "compose"
    ASSEMBLE = "assemble"
    EXPORT = "export"
    ARCHIVE = "archive"

    @property
    def status(self) -> RunStatus:
        """The in-progress :class:`RunStatus` that corresponds to this stage."""
        return _STAGE_STATUS[self]


#: Stages in pipeline order.
PIPELINE_ORDER: tuple[PipelineStage, ...] = tuple(PipelineStage)

_STAGE_STATUS: dict[PipelineStage, RunStatus] = {
    PipelineStage.POLL: RunStatus.POLLING,
    PipelineStage.DISCOVER: RunStatus.DISCOVERING,
    PipelineStage.SCORE: RunStatus.SCORING,
    PipelineStage.COMPOSE: RunStatus.COMPOSING,
    PipelineStage.ASSEMBLE: RunStatus.ASSEMBLING,
    PipelineStage.EXPORT: RunStatus.EXPORTING,
    PipelineStage.ARCHIVE: RunStatus.ARCHIVING,
}


class AbortReason(StrEnum):
    """Why a run ended in ``FAILED``.

    ``TIMED_OUT`` is an alias of ``TIMEOUT`` (the design calls a timed-out run
    "TIMED_OUT"; the stored value is ``"timeout"``).
    """

    TIMEOUT = "timeout"
    TIMED_OUT = "timeout"  # alias, same member as TIMEOUT
    BUDGET = "budget"
    ALL_DESTINATIONS_EXHAUSTED = "all_destinations_exhausted"
    CRASH_RECOVERY = "crash_recovery"
    ERROR = "error"


# ---------------------------------------------------------------------------
# Configuration records (rows of interest_sources / export_destinations)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class InterestSourceConfig:
    """One configured interest-source instance.

    ``config`` holds source-specific, non-secret settings (feed URLs, file
    path, server URL, ``*_env`` names of secret environment variables).
    """

    source_type: SourceType
    config: dict[str, Any] = field(default_factory=dict)
    retention_days: int = 30
    source_id: str = field(default_factory=new_id)


@dataclass(slots=True)
class ExportDestinationConfig:
    """One configured export-destination instance.

    ``per_destination_retention_days`` is ``None`` when the destination is not
    pruned (e.g. email, SRS-BU-12).
    """

    destination_type: DestinationType
    config: dict[str, Any] = field(default_factory=dict)
    per_destination_retention_days: int | None = None
    destination_id: str = field(default_factory=new_id)


# ---------------------------------------------------------------------------
# Pipeline data
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Interest:
    """A topic signal from a configured source (or typed by the user)."""

    source_id: str
    value: str
    discovered_at: datetime = field(default_factory=utcnow)
    expires_at: datetime | None = None
    interest_id: str = field(default_factory=new_id)

    def is_expired(self, now: datetime | None = None) -> bool:
        """True once ``expires_at`` has been reached; never true if it is ``None``."""
        if self.expires_at is None:
            return False
        now = ensure_utc(now) if now is not None else utcnow()
        return ensure_utc(self.expires_at) <= now


@dataclass(slots=True)
class Article:
    """A discovered article candidate and, after scoring, its relevance verdict."""

    url: str
    title: str
    snippet: str = ""
    content: str = ""
    interest_id: str | None = None
    source_name: str = ""
    published_at: datetime | None = None
    relevance_score: float | None = None
    decision: ArticleDecision | None = None
    article_id: str = field(default_factory=new_id)


#: What a SearchProvider returns: an unscored Article.
ArticleCandidate = Article


@dataclass(slots=True)
class Chapter:
    """One section of a paper: an AI summary plus a short attributed excerpt."""

    article_id: str
    summary_text: str
    excerpt_text: str
    order_index: int
    attribution: str = ""
    article: Article | None = None
    chapter_id: str = field(default_factory=new_id)

    @classmethod
    def for_article(
        cls,
        article: Article,
        summary_text: str,
        excerpt_text: str,
        order_index: int,
        attribution: str | None = None,
    ) -> Chapter:
        """Build a chapter referencing ``article`` (default attribution: source + URL)."""
        if attribution is None:
            source = article.source_name or article.title
            attribution = f"{source} — {article.url}" if source else article.url
        return cls(
            article_id=article.article_id,
            summary_text=summary_text,
            excerpt_text=excerpt_text,
            order_index=order_index,
            attribution=attribution,
            article=article,
        )


@dataclass(slots=True)
class Paper:
    """One assembled publication (PDF + EPUB) for a run."""

    run_id: str
    pdf_path: str
    epub_path: str | None = None
    generated_at: datetime = field(default_factory=utcnow)
    archived_at: datetime | None = None
    paper_id: str = field(default_factory=new_id)

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None


@dataclass(slots=True)
class DeliveryResult:
    """Outcome of delivering one paper to one destination (after retries)."""

    destination_id: str
    success: bool
    attempts: int = 1
    detail: str = ""
    destination_type: DestinationType | None = None


@dataclass(slots=True)
class LLMResponse:
    """Result of one ``LLMBackend.complete`` call, including its cost."""

    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(slots=True)
class CostEntry:
    """One append-only row of the AI cost ledger."""

    tokens: int
    cost_usd: float
    run_id: str | None = None
    recorded_at: datetime = field(default_factory=utcnow)
    entry_id: int | None = None


@dataclass(slots=True)
class ExportAttempt:
    """One delivery attempt row (``export_attempts`` table)."""

    paper_id: str
    destination_id: str | None
    attempt_number: int
    status: ExportAttemptStatus
    attempted_at: datetime = field(default_factory=utcnow)
    detail: str = ""
    attempt_id: int | None = None


@dataclass(slots=True)
class RunNotice:
    """A user-facing notification (success with paper link, or exhausted failure)."""

    title: str
    message: str
    success: bool
    run_id: str | None = None
    link: str | None = None
    tags: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# GenerationRun (State pattern)
# ---------------------------------------------------------------------------


class IllegalTransitionError(ValueError):
    """Raised when a GenerationRun is asked to make a transition its state forbids."""


@dataclass(slots=True)
class GenerationRun:
    """One pipeline execution and its lifecycle state.

    Legal transitions: IDLE -> POLLING -> DISCOVERING -> SCORING -> COMPOSING ->
    ASSEMBLING -> EXPORTING -> ARCHIVING -> SUCCEEDED, strictly one stage at a
    time; any non-terminal state -> FAILED via :meth:`abort`. Anything else
    raises :class:`IllegalTransitionError`.
    """

    run_id: str = field(default_factory=new_id)
    status: RunStatus = RunStatus.IDLE
    started_at: datetime = field(default_factory=utcnow)
    ended_at: datetime | None = None
    trigger_type: TriggerType = TriggerType.SCHEDULED
    abort_reason: AbortReason | None = None

    @property
    def current_stage(self) -> PipelineStage | None:
        for stage, status in _STAGE_STATUS.items():
            if status is self.status:
                return stage
        return None

    @property
    def is_finished(self) -> bool:
        return self.status.is_terminal

    def advance(self, stage: PipelineStage) -> None:
        """Move into ``stage``'s in-progress state; must be the next stage in order."""
        if self.status.is_terminal:
            raise IllegalTransitionError(f"run {self.run_id} already {self.status.value}")
        current = self.current_stage
        expected = PIPELINE_ORDER[0] if current is None else _next_stage(current)
        if stage is not expected:
            raise IllegalTransitionError(
                f"cannot advance from {self.status.value} to {stage.value}"
                f" (expected {expected.value if expected else 'succeed()'})"
            )
        self.status = stage.status

    def succeed(self, now: datetime | None = None) -> None:
        """Finish the run successfully; only legal from the final (archive) stage."""
        if self.status is not PIPELINE_ORDER[-1].status:
            raise IllegalTransitionError(f"cannot succeed from {self.status.value}")
        self.status = RunStatus.SUCCEEDED
        self.ended_at = ensure_utc(now) if now is not None else utcnow()

    def abort(self, reason: AbortReason, now: datetime | None = None) -> None:
        """Fail the run with ``reason`` (timeout, budget, exhausted exports, ...)."""
        if self.status.is_terminal:
            raise IllegalTransitionError(f"run {self.run_id} already {self.status.value}")
        self.status = RunStatus.FAILED
        self.abort_reason = reason
        self.ended_at = ensure_utc(now) if now is not None else utcnow()


def _next_stage(stage: PipelineStage) -> PipelineStage | None:
    idx = PIPELINE_ORDER.index(stage)
    return PIPELINE_ORDER[idx + 1] if idx + 1 < len(PIPELINE_ORDER) else None


# ---------------------------------------------------------------------------
# Events (published on the EventBus; consumed by Logger / NotificationService)
# ---------------------------------------------------------------------------


@dataclass(kw_only=True, slots=True)
class Event:
    """Base class for every event published on the EventBus."""

    run_id: str | None = None
    occurred_at: datetime = field(default_factory=utcnow)

    @property
    def event_type(self) -> str:
        """The event's type name (its class name), e.g. ``"RunFailed"``."""
        return type(self).__name__

    def detail(self) -> str:
        """Short human-readable description used by the Logger."""
        return ""


@dataclass(kw_only=True, slots=True)
class RunStarted(Event):
    """A run was created and is about to enter its first stage."""

    trigger_type: TriggerType = TriggerType.SCHEDULED

    def detail(self) -> str:
        return f"trigger={self.trigger_type.value}"


@dataclass(kw_only=True, slots=True)
class StageAdvanced(Event):
    """The run entered ``stage`` (its new state is already persisted)."""

    stage: PipelineStage

    def detail(self) -> str:
        return f"stage={self.stage.value}"


@dataclass(kw_only=True, slots=True)
class InterestsDropped(Event):
    """Interests removed on expiry (SRS-BU-EVT-03)."""

    interests: list[Interest] = field(default_factory=list)

    def detail(self) -> str:
        values = ", ".join(repr(i.value) for i in self.interests)
        return f"count={len(self.interests)} interests=[{values}]"


@dataclass(kw_only=True, slots=True)
class ExportAttempted(Event):
    """One delivery attempt to one destination finished (success or failure)."""

    paper_id: str
    destination_id: str
    attempt_number: int
    success: bool
    message: str = ""

    def detail(self) -> str:
        outcome = "success" if self.success else "failure"
        text = f"destination={self.destination_id} attempt={self.attempt_number} outcome={outcome}"
        return f"{text} message={self.message!r}" if self.message else text


@dataclass(kw_only=True, slots=True)
class ExportExhausted(Event):
    """A destination failed every retry and is skipped for the rest of the run."""

    paper_id: str
    destination_id: str
    attempts: int
    message: str = ""

    def detail(self) -> str:
        text = f"destination={self.destination_id} attempts={self.attempts}"
        return f"{text} message={self.message!r}" if self.message else text


@dataclass(kw_only=True, slots=True)
class RunSucceeded(Event):
    """The run finished; ``partial_failures`` lists destinations that were exhausted."""

    paper: Paper | None = None
    paper_link: str | None = None
    partial_failures: list[str] = field(default_factory=list)

    def detail(self) -> str:
        parts = []
        if self.paper is not None:
            parts.append(f"paper={self.paper.paper_id}")
        if self.partial_failures:
            parts.append(f"partial_failures=[{', '.join(self.partial_failures)}]")
        return " ".join(parts)


@dataclass(kw_only=True, slots=True)
class RunFailed(Event):
    """The run ended in ``FAILED`` for ``reason`` (timeout, error, crash recovery, ...)."""

    reason: AbortReason
    message: str = ""

    def detail(self) -> str:
        text = f"reason={self.reason.value}"
        return f"{text} message={self.message!r}" if self.message else text
