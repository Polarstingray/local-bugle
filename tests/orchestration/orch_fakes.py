"""Fakes for the orchestration tests: every strategy is in-process, no network."""

from __future__ import annotations

import threading
from datetime import timedelta
from pathlib import Path

import pytest

from local_bugle.config import Settings
from local_bugle.discovery.budget import BudgetExhausted
from local_bugle.discovery.discoverer import DiscoveryCancelled
from local_bugle.export import ExportManager
from local_bugle.export.base import ExportDestination
from local_bugle.interests import InterestSource, InterestStore
from local_bugle.models import (
    Article,
    ArticleDecision,
    Chapter,
    DeliveryResult,
    DestinationType,
    ExportDestinationConfig,
    Interest,
    InterestSourceConfig,
    Paper,
    SourceType,
    utcnow,
)
from local_bugle.observability import EventBus
from local_bugle.persistence import StateStore
from local_bugle.pipeline import PipelineComponents


class RecordingObserver:
    def __init__(self) -> None:
        self.events = []

    def on_event(self, event) -> None:
        self.events.append(event)

    def types(self) -> list[str]:
        return [e.event_type for e in self.events]

    def of(self, name: str) -> list:
        return [e for e in self.events if e.event_type == name]


class ListSource(InterestSource):
    def __init__(self, source_id: str, values: list[str], retention_days: int = 30) -> None:
        super().__init__(source_id, retention_days=retention_days)
        self.values = values

    def fetch(self) -> list[Interest]:
        return self._make_interests(self.values, utcnow())


class FakeDiscoverer:
    """Two articles per interest; optionally hangs until cancel() (Scenario 4)."""

    def __init__(self, *, hang: bool = False, cooperative: bool = True) -> None:
        self.hang = hang
        self.cooperative = cooperative
        self.cancelled = threading.Event()
        self.release = threading.Event()  # lets a non-cooperative hang finish
        self.calls = 0
        self.resets = 0

    def reset(self) -> None:
        self.resets += 1
        self.cancelled.clear()

    def cancel(self) -> None:
        self.cancelled.set()

    def discover(self, interest: Interest) -> list[Article]:
        self.calls += 1
        if self.hang:
            if self.cooperative:
                self.cancelled.wait(10)
                raise DiscoveryCancelled("cancelled")
            self.release.wait(10)
        slug = interest.value.lower().replace(" ", "-")
        return [
            Article(
                url=f"https://news.example/{slug}/{n}",
                title=f"{interest.value} story {n}",
                snippet=f"About {interest.value}",
                interest_id=interest.interest_id,
                source_name="news.example",
            )
            for n in range(2)
        ]


class FakeRelevance:
    """Includes the first article of each interest, excludes the rest."""

    def __init__(self) -> None:
        self.calls = 0

    def score_all(self, interest, articles):
        self.calls += 1
        for i, article in enumerate(articles):
            article.relevance_score = 0.9 if i == 0 else 0.1
            article.decision = ArticleDecision.INCLUDED if i == 0 else ArticleDecision.EXCLUDED
        return list(articles)


class FakeBudget:
    def __init__(self) -> None:
        self.exhausted = False


class FakeComposer:
    def __init__(self, *, budget_after: int | None = None, fail_titles=()) -> None:
        self.budget_after = budget_after
        self.fail_titles = set(fail_titles)
        self.composed: list[str] = []

    def compose(self, article: Article, order_index: int = 0) -> Chapter:
        if self.budget_after is not None and len(self.composed) >= self.budget_after:
            raise BudgetExhausted("per-run ceiling")
        if article.title in self.fail_titles:
            raise RuntimeError("no text")
        self.composed.append(article.title)
        return Chapter.for_article(article, f"Summary of {article.title}", "Excerpt.", order_index)


class FakeAssembler:
    def __init__(self, output_dir: Path) -> None:
        self.output_dir = Path(output_dir)
        self.calls: list[int] = []

    def assemble(self, chapters, run_id, output_dir=None, *, generated_at=None, issue_number=None):
        chapters = list(chapters)
        self.calls.append(len(chapters))
        self.output_dir.mkdir(parents=True, exist_ok=True)
        pdf = self.output_dir / f"local-bugle-{run_id[:12]}.pdf"
        epub = self.output_dir / f"local-bugle-{run_id[:12]}.epub"
        pdf.write_bytes(b"%PDF-1.4 fake " + str(len(chapters)).encode())
        epub.write_bytes(b"PK fake epub")
        return Paper(run_id=run_id, pdf_path=str(pdf), epub_path=str(epub),
                     generated_at=generated_at or utcnow())  # fmt: skip


class FakeDestination(ExportDestination):
    destination_type = DestinationType.EMAIL

    def __init__(self, destination_id: str, *, fail: bool = False, retention_days=None) -> None:
        super().__init__(destination_id, retention_days=retention_days)
        self.fail = fail
        self.delivered: list[str] = []
        self.pruned = 0

    def deliver(self, paper: Paper) -> DeliveryResult:
        if self.fail:
            return DeliveryResult(self.destination_id, success=False, detail="refused")
        self.delivered.append(paper.paper_id)
        return DeliveryResult(self.destination_id, success=True)

    def prune(self, older_than) -> int:
        self.pruned += 1
        return 0


class SpyRetention:
    def __init__(self) -> None:
        self.calls = 0

    def archive_expired(self, now=None):
        self.calls += 1
        return None


class SpyPruner:
    def __init__(self) -> None:
        self.calls = 0

    def prune_all(self, destinations, now=None):
        self.calls += 1
        return {d.destination_id: 0 for d in destinations}


class FakeFactory:
    """ComponentFactory building fakes against a real StateStore + EventBus."""

    def __init__(self, store: StateStore, bus: EventBus, output_dir: Path, **opts) -> None:
        self.store = store
        self.bus = bus
        self.output_dir = output_dir
        self.discoverer = opts.pop("discoverer", None) or FakeDiscoverer()
        self.composer = opts.pop("composer", None) or FakeComposer()
        self.destinations = opts.pop("destinations", None)
        if self.destinations is None:
            self.destinations = [FakeDestination("kavita"), FakeDestination("email")]
        for dest in self.destinations:
            if store.get_export_destination(dest.destination_id) is None:
                store.save_export_destination(
                    ExportDestinationConfig(
                        DestinationType.EMAIL, {}, destination_id=dest.destination_id
                    )
                )
        self.raise_on_build = opts.pop("raise_on_build", None)
        self.retention = SpyRetention()
        self.pruner = SpyPruner()
        self.assembler = FakeAssembler(output_dir)
        self.export_calls = 0
        self.built = 0
        assert not opts, opts

    def __call__(self, settings: Settings, run_id: str, token) -> PipelineComponents:
        self.built += 1
        if self.raise_on_build is not None:
            raise self.raise_on_build
        factory = self

        class CountingExportManager(ExportManager):
            def deliver_all(self, paper):
                factory.export_calls += 1
                return super().deliver_all(paper)

        return PipelineComponents(
            interest_store=InterestStore(self.store, [ListSource("src", ["Chess", "Rust lang"])]),
            discoverer=self.discoverer,
            relevance=FakeRelevance(),
            composer=self.composer,
            assembler=self.assembler,
            export_manager=CountingExportManager(
                self.destinations, self.store, self.bus, sleep=token.sleep, backoff_seconds=0
            ),
            paper_retention=self.retention,
            destination_retention=self.pruner,
            destinations=self.destinations,
            budget=FakeBudget(),
        )


def register_source(store: StateStore, source_id: str = "src") -> None:
    store.save_interest_source(
        InterestSourceConfig(SourceType.FILE, {"path": "/dev/null"}, 30, source_id=source_id)
    )


@pytest.fixture
def store():
    s = StateStore(":memory:")
    register_source(s)
    yield s
    s.close()


@pytest.fixture
def bus():
    return EventBus()


@pytest.fixture
def recorder(bus):
    rec = RecordingObserver()
    bus.subscribe(rec)
    return rec


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path / "data")


def seconds(value: float) -> timedelta:
    return timedelta(seconds=value)
