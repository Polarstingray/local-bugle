"""End-to-end Dynamic Model scenarios 1-5 (design §Dynamic Model) and privacy NFRs.

Every test drives the *real* wiring: ``build_daemon`` -> ``PaperGeneratorDaemon``
-> ``DefaultComponentFactory`` -> ``GenerationPipeline`` with the real
``StaticFileSource``, ``SearxngProvider``/``ArticleDiscoverer``,
``RelevanceEngine``, ``ChapterComposer``, ``PaperAssembler`` (reportlab PDF +
EPUB), ``ExportManager`` with ``KavitaExport`` and ``EmailExport``,
``PaperRetentionManager``, ``NotificationService`` (ntfy), ``Logger`` and a
SQLite ``StateStore`` file in ``tmp_path``.

Only the outside world is faked:

* HTTP (SearXNG, article pages, the Anthropic API, Kavita, ntfy) via ``respx``;
* SMTP via a fake ``smtplib.SMTP`` class.
"""

from __future__ import annotations

import getpass
import json
import os
import smtplib
import socket
import sys
import sysconfig
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from local_bugle.api.app import ERASE_CONFIRMATION, create_app
from local_bugle.config import (
    BudgetSettings,
    LLMSettings,
    NtfySettings,
    SearchSettings,
    Settings,
)
from local_bugle.daemon import PaperGeneratorDaemon, build_daemon
from local_bugle.models import (
    AbortReason,
    ArticleDecision,
    DestinationType,
    ExportAttemptStatus,
    ExportDestinationConfig,
    InterestSourceConfig,
    RunStatus,
    SourceType,
)

# ---------------------------------------------------------------------------
# Fake outside world
# ---------------------------------------------------------------------------

SEARX = "http://searxng.test"
NEWS_HOST = "news.test"
KAVITA = "http://kavita.test"
NTFY = "https://ntfy.test"
NTFY_TOPIC = "bugle-topic"
LLM_KEY = "sk-test-llm-SECRET-4242"
KAVITA_KEY = "kavita-SECRET-9898"
ENV = {"TEST_LLM_KEY": LLM_KEY, "TEST_KAVITA_KEY": KAVITA_KEY}
TOPICS = ["Chess", "Rust programming"]
ARTICLE_BODY = (
    "The final round lasted six hours and ended in a surprise. "
    "Analysts called it one of the most remarkable games of the decade. "
    "Organisers confirmed a rematch will be held next spring."
)
SUMMARY = "A concise and neutral summary of the story. It covers only the key facts."
ALL_TABLES = (
    "settings",
    "interest_sources",
    "interests",
    "export_destinations",
    "generation_runs",
    "articles",
    "chapters",
    "papers",
    "export_attempts",
    "cost_ledger",
)


class FakeSMTP:
    """Stands in for ``smtplib.SMTP``; per-test state lives on the subclass."""

    fail: bool = False
    connects: list[tuple[str, int]]
    sent: list

    def __init__(self, host: str, port: int, timeout: float | None = None) -> None:
        type(self).connects.append((host, port))
        if type(self).fail:
            raise TimeoutError("timed out connecting to SMTP server")

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def ehlo(self) -> None:  # pragma: no cover - security "none" skips it
        pass

    def starttls(self, **kwargs) -> None:  # pragma: no cover
        pass

    def login(self, user: str, password: str) -> None:  # pragma: no cover
        pass

    def send_message(self, msg, from_addr=None, to_addrs=None) -> dict:
        type(self).sent.append(msg)
        return {}


class Recorder:
    def __init__(self) -> None:
        self.events: list = []
        self.hooks: list[Callable] = []

    def on_event(self, event) -> None:
        self.events.append(event)
        for hook in self.hooks:
            hook(event)

    def of(self, name: str) -> list:
        return [e for e in self.events if e.event_type == name]


class World:
    """One installation: config, fake services and a real daemon."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.data_dir = tmp_path / "data"
        self.topics_file = tmp_path / "host" / "topics.txt"
        self.topics_file.parent.mkdir(parents=True)
        self.topics_file.write_text("# my interests\n" + "\n".join(TOPICS) + "\n")
        self.kavita_library = tmp_path / "kavita-library"
        self.kavita_library.mkdir()

        self.smtp = type("SMTP", (FakeSMTP,), {"connects": [], "sent": [], "fail": False})
        monkeypatch.setattr(smtplib, "SMTP", self.smtp)

        self.llm_requests: list[tuple[dict, dict]] = []
        self.search_queries: list[str] = []
        self.search_hang: threading.Event | None = None
        self.router = respx.mock(assert_all_called=False)
        r = self.router
        self.search_route = r.route(method="GET", host="searxng.test", path="/search").mock(
            side_effect=self._search
        )
        self.article_route = r.route(method="GET", host=NEWS_HOST).mock(side_effect=self._article)
        self.llm_route = r.post("https://api.anthropic.com/v1/messages").mock(side_effect=self._llm)
        self.kavita_auth = r.post(f"{KAVITA}/api/Plugin/authenticate").mock(
            return_value=httpx.Response(200, json={"token": "jwt-token"})
        )
        self.kavita_scan = r.post(f"{KAVITA}/api/Library/scan").mock(
            return_value=httpx.Response(200)
        )
        self.ntfy_route = r.post(f"{NTFY}/{NTFY_TOPIC}").mock(
            return_value=httpx.Response(200, json={"id": "x"})
        )
        self.daemon: PaperGeneratorDaemon | None = None
        self.recorder = Recorder()

    # -- fake HTTP handlers ------------------------------------------------------

    def _search(self, request: httpx.Request) -> httpx.Response:
        q = request.url.params["q"]
        self.search_queries.append(q)
        if self.search_hang is not None:
            self.search_hang.wait(3.0)  # a slow / hanging search backend (Scenario 4)
        slug = q.lower().replace(" ", "-")
        results = [
            {
                "url": f"https://{NEWS_HOST}/{slug}/final",
                "title": f"{q} championship final ends in dramatic upset",
                "content": f"Fans of {q} watched a championship final full of surprises.",
            },
            {
                "url": f"https://{NEWS_HOST}/{slug}/tournament",
                "title": f"{q} community announces spring tournament",
                "content": f"The {q} community will meet for a spring tournament.",
            },
            {
                "url": f"https://{NEWS_HOST}/{slug}/bakery",
                "title": "Bakery wins pastry award",
                "content": "Croissants and baguettes impressed the judges.",
            },
        ]
        return httpx.Response(200, json={"results": results})

    def _article(self, request: httpx.Request) -> httpx.Response:
        html = (
            "<html><head><title>x</title></head><body><nav>Menu</nav>"
            f"<article><p>{ARTICLE_BODY}</p></article></body></html>"
        )
        return httpx.Response(200, headers={"content-type": "text/html"}, text=html)

    def _llm(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.llm_requests.append((dict(request.headers), body))
        prompt = body["messages"][0]["content"]
        text = "92" if prompt.startswith("Rate how relevant") else SUMMARY
        # 1 input token at $1,000,000/Mtok => exactly $1.00 per call (see settings).
        usage = {"input_tokens": 1, "output_tokens": 0}
        return httpx.Response(
            200, json={"content": [{"type": "text", "text": text}], "usage": usage}
        )

    @property
    def prompts(self) -> list[str]:
        return [body["messages"][0]["content"] for _, body in self.llm_requests]

    # -- installation ------------------------------------------------------------

    def settings(self, **overrides) -> Settings:
        base = {
            "data_dir": self.data_dir,
            "generation_interval": 24.0,
            "generation_timeout_minutes": 5.0,
            "llm": LLMSettings(
                api_key_env="TEST_LLM_KEY", input_cost_per_mtok=1_000_000, output_cost_per_mtok=0
            ),
            "search": SearchSettings(base_url=SEARX, max_results=5),
            "ntfy": NtfySettings(
                enabled=True,
                server_url=NTFY,
                topic=NTFY_TOPIC,
                paper_base_url="http://bugle.test/papers",
            ),
        }
        base.update(overrides)
        return Settings(**base)

    def build(self, *, start: bool = True, **overrides) -> PaperGeneratorDaemon:
        daemon = build_daemon(self.settings(**overrides), environ=ENV)
        daemon.component_factory.export_backoff_seconds = 0  # no real waiting between retries
        daemon.monitor_poll_seconds = 0.02
        daemon.timeout_grace_seconds = 0.3
        daemon.bus.subscribe(self.recorder)
        store = daemon.store
        store.save_interest_source(
            InterestSourceConfig(
                SourceType.FILE, {"path": str(self.topics_file)}, 30, source_id="topics"
            )
        )
        store.save_export_destination(
            ExportDestinationConfig(
                DestinationType.KAVITA,
                {
                    "base_url": KAVITA,
                    "api_key_env": "TEST_KAVITA_KEY",
                    "library_id": 3,
                    "library_path": str(self.kavita_library),
                    "formats": ["pdf", "epub"],
                },
                destination_id="kavita",
            )
        )
        store.save_export_destination(
            ExportDestinationConfig(
                DestinationType.EMAIL,
                {
                    "smtp_host": "smtp.test",
                    "smtp_port": 2525,
                    "security": "none",
                    "from_addr": "bugle@example.test",
                    "to_addrs": ["reader@example.test"],
                    "attach_epub": True,
                },
                destination_id="email",
            )
        )
        self.daemon = daemon
        if start:
            daemon.start(serve_api=False)
        else:
            daemon.load_settings()
        return daemon

    def close(self) -> None:
        if self.daemon is not None:
            self.daemon.close()


@pytest.fixture
def world(tmp_path, monkeypatch) -> Iterator[World]:
    w = World(tmp_path, monkeypatch)
    with w.router:
        try:
            yield w
        finally:
            w.close()


def _files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.rglob("*") if p.is_file()) if directory.exists() else []


def _log_lines(daemon: PaperGeneratorDaemon) -> list[str]:
    assert daemon.logger is not None
    return daemon.logger.tail(500)


def _ntfy_calls(world: World) -> list[httpx.Request]:
    return [call.request for call in world.ntfy_route.calls]


# ---------------------------------------------------------------------------
# Scenario 1: normal scheduled generation run
# ---------------------------------------------------------------------------


def test_scenario1_scheduled_run_happy_path(world):
    done = threading.Event()

    def stop_after_first_run(event) -> None:
        if event.event_type in ("RunSucceeded", "RunFailed"):
            world.daemon.scheduler.stop(timeout=0)  # one fire only
            done.set()

    world.recorder.hooks.append(stop_after_first_run)
    # ~0.7 s interval: the real GenerationScheduler thread fires the run.
    daemon = world.build(generation_interval=0.0002)
    assert done.wait(30), "the scheduler never completed a run"
    deadline = time.monotonic() + 10
    while daemon.run_in_progress and time.monotonic() < deadline:
        time.sleep(0.02)

    runs = daemon.store.list_runs()
    assert len(runs) == 1
    run = runs[0]
    assert run.trigger_type.value == "scheduled"
    assert run.status is RunStatus.SUCCEEDED and run.abort_reason is None

    # stages walked in the fixed order
    stages = [e.stage.value for e in world.recorder.of("StageAdvanced")]
    assert stages == ["poll", "discover", "score", "compose", "assemble", "export", "archive"]

    # PDF + EPUB produced in output_dir
    papers = daemon.store.list_papers()
    assert len(papers) == 1
    paper = papers[0]
    pdf, epub = Path(paper.pdf_path), Path(paper.epub_path)
    assert pdf.parent == daemon.settings.output_path and epub.parent == pdf.parent
    assert pdf.read_bytes().startswith(b"%PDF")
    assert epub.read_bytes().startswith(b"PK")

    # discovery -> scoring -> composition: 2 on-topic articles per interest, 4 chapters
    articles = daemon.store.list_articles(run.run_id)
    decisions = sorted(a.decision.value for a in articles)
    assert decisions == ["excluded"] * 2 + ["included"] * 4
    assert len(daemon.store.list_chapters(run.run_id)) == 4
    assert sorted(world.search_queries) == sorted(TOPICS)

    # every relevant table has rows
    for table in ALL_TABLES:
        assert daemon.store.count_rows(table) >= 1, table
    assert daemon.store.sum_cost(run_id=run.run_id) == pytest.approx(8.0)  # 4 score + 4 compose

    # delivered to both destinations on the first attempt
    attempts = daemon.store.list_export_attempts(paper.paper_id)
    assert {(a.destination_id, a.attempt_number, a.status) for a in attempts} == {
        ("kavita", 1, ExportAttemptStatus.SUCCESS),
        ("email", 1, ExportAttemptStatus.SUCCESS),
    }
    series = world.kavita_library / "The Local Bugle"
    assert sorted(p.name for p in series.iterdir()) == sorted([pdf.name, epub.name])
    assert world.kavita_scan.called
    (msg,) = world.smtp.sent
    assert msg["To"] == "reader@example.test"
    assert {part.get_filename() for part in msg.iter_attachments()} == {pdf.name, epub.name}

    # RunSucceeded published, logged and notified (with a paper link)
    (succeeded,) = world.recorder.of("RunSucceeded")
    assert succeeded.partial_failures == [] and succeeded.paper.paper_id == paper.paper_id
    assert any(f"run={run.run_id} event=RunSucceeded" in line for line in _log_lines(daemon))
    (note,) = _ntfy_calls(world)
    assert note.headers["Title"] == "The Local Bugle: new edition"
    assert note.headers["Click"] == f"http://bugle.test/papers/{paper.paper_id}"


# ---------------------------------------------------------------------------
# Scenario 2: export destination failure and retry exhaustion
# ---------------------------------------------------------------------------


def test_scenario2_email_exhausted_kavita_succeeds(world):
    world.smtp.fail = True  # SMTP timeout on every attempt
    daemon = world.build()

    outcome = daemon.on_schedule_fire()

    assert outcome is not None and outcome.succeeded
    assert outcome.partial_failures == ["email"]
    run = daemon.store.get_run(outcome.run_id)
    assert run.status is RunStatus.SUCCEEDED

    attempts = daemon.store.list_export_attempts(outcome.paper.paper_id)
    email = sorted(
        (a for a in attempts if a.destination_id == "email"), key=lambda a: a.attempt_number
    )
    assert [a.attempt_number for a in email] == [1, 2, 3]
    assert all(a.status is ExportAttemptStatus.FAILURE for a in email)
    assert "TimeoutError" in email[-1].detail
    kavita = [a for a in attempts if a.destination_id == "kavita"]
    assert [(a.attempt_number, a.status) for a in kavita] == [(1, ExportAttemptStatus.SUCCESS)]
    assert len(world.smtp.connects) == 3 and world.smtp.sent == []
    assert len(_files(world.kavita_library)) == 2

    (exhausted,) = world.recorder.of("ExportExhausted")
    assert exhausted.destination_id == "email" and exhausted.attempts == 3
    (succeeded,) = world.recorder.of("RunSucceeded")
    assert succeeded.partial_failures == ["email"]
    lines = _log_lines(daemon)
    assert any("event=ExportExhausted" in line and "email" in line for line in lines)
    assert any("event=RunSucceeded" in line for line in lines)
    (note,) = _ntfy_calls(world)
    assert "Delivery failed for: email" in note.content.decode()


# ---------------------------------------------------------------------------
# Scenario 3: AI budget ceiling reached mid-run
# ---------------------------------------------------------------------------


def test_scenario3_budget_hit_mid_scoring_skips_rest_and_succeeds(world):
    # $1 per LLM call; ceiling $2.50 => calls 1-3 run, the 4th check hits the ceiling.
    daemon = world.build(budget=BudgetSettings(per_run_usd=2.5))

    outcome = daemon.on_schedule_fire()

    assert outcome is not None and outcome.succeeded
    run = daemon.store.get_run(outcome.run_id)
    assert run.status is RunStatus.SUCCEEDED
    # no LLM call after the ceiling: 3 relevance judgments, nothing else
    assert world.llm_route.call_count == 3
    assert all(p.startswith("Rate how relevant") for p in world.prompts)
    assert daemon.store.sum_cost(run_id=run.run_id) == pytest.approx(3.0)

    articles = daemon.store.list_articles(run.run_id)
    skipped = [a for a in articles if a.decision is ArticleDecision.SKIPPED]
    assert skipped, "remaining articles must be marked SKIPPED"
    assert not any(a.decision is ArticleDecision.INCLUDED for a in articles)
    # the paper is shorter (here: the 'no stories' issue) but still produced + delivered
    assert outcome.chapters == 0 < 4
    assert Path(outcome.paper.pdf_path).is_file()
    assert {a.destination_id for a in daemon.store.list_export_attempts()} == {"kavita", "email"}
    assert any("budget" in e.message for e in world.recorder.of("StageNote"))
    assert world.recorder.of("RunSucceeded") and not world.recorder.of("RunFailed")


def test_scenario3_budget_hit_mid_composition_gives_shorter_paper(world):
    # 4 relevance calls ($4) + 2 summaries ($6); the third summary hits the $5.50 ceiling.
    daemon = world.build(budget=BudgetSettings(per_run_usd=5.5))

    outcome = daemon.on_schedule_fire()

    assert outcome is not None and outcome.succeeded
    assert outcome.chapters == 2  # baseline run produces 4
    assert world.llm_route.call_count == 6
    articles = daemon.store.list_articles(outcome.run_id)
    assert sum(a.decision is ArticleDecision.SKIPPED for a in articles) == 2
    assert len(daemon.store.list_chapters(outcome.run_id)) == 2
    assert daemon.store.get_run(outcome.run_id).status is RunStatus.SUCCEEDED


# ---------------------------------------------------------------------------
# Scenario 4: generation timeout abort
# ---------------------------------------------------------------------------


def test_scenario4_timeout_abort_no_export_no_archival(world):
    world.search_hang = threading.Event()
    # 0.24 s timeout; paper_retention_days=0 would archive everything if ARCHIVE ran.
    daemon = world.build(generation_timeout_minutes=0.004, paper_retention_days=0)

    started = time.monotonic()
    outcome = daemon.on_schedule_fire()
    world.search_hang.set()

    assert time.monotonic() - started < 10
    assert outcome is not None and not outcome.succeeded
    assert outcome.abort_reason is AbortReason.TIMEOUT
    run = daemon.store.get_run(outcome.run_id)
    assert run.status is RunStatus.FAILED and run.abort_reason is AbortReason.TIMEOUT
    stages = [e.stage.value for e in world.recorder.of("StageAdvanced")]
    assert stages == ["poll", "discover"]  # aborted while discovery hung

    # no export, no archival, no paper
    assert daemon.store.list_papers() == []
    assert daemon.store.count_rows("export_attempts") == 0
    assert _files(daemon.settings.output_path) == []
    assert _files(daemon.settings.archive_path) == []
    assert _files(world.kavita_library) == []
    assert world.smtp.connects == [] and not world.kavita_auth.called
    assert world.llm_route.call_count == 0

    (failed,) = world.recorder.of("RunFailed")
    assert failed.reason is AbortReason.TIMEOUT
    assert not world.recorder.of("RunSucceeded")
    assert any("event=RunFailed reason=timeout" in line for line in _log_lines(daemon))
    (note,) = _ntfy_calls(world)
    assert note.headers["Title"] == "The Local Bugle: generation failed"
    assert note.headers["Priority"] == "high"
    assert "timeout" in note.content.decode()

    # the next fire starts a fresh run (no resume)
    world.search_hang = None
    daemon.update_settings(daemon.settings.model_copy(update={"generation_timeout_minutes": 5}))
    second = daemon.on_schedule_fire()
    assert second is not None and second.succeeded and second.run_id != outcome.run_id


# ---------------------------------------------------------------------------
# Scenario 5: user-initiated data erasure (via the configuration API)
# ---------------------------------------------------------------------------


def test_scenario5_erase_all_via_api(world):
    daemon = world.build(paper_retention_days=0)
    client = TestClient(create_app(daemon))

    # run 1 archives its own paper (retention 0); run 2 keeps its files in output_dir
    assert daemon.on_schedule_fire().succeeded
    resp = client.put("/settings", json={"paper_retention_days": 30})
    assert resp.status_code == 200, resp.text
    assert daemon.on_schedule_fire().succeeded

    output, archive = daemon.settings.output_path, daemon.settings.archive_path
    assert _files(output) and _files(archive)
    assert all(daemon.store.count_rows(t) > 0 for t in ALL_TABLES)
    db_path = daemon.settings.database_path
    topics_before = world.topics_file.read_text()

    # the wrong confirmation phrase is refused and erases nothing
    assert client.post("/erase", json={"confirm": "yes"}).status_code == 400
    assert daemon.store.count_rows("papers") == 2

    resp = client.post("/erase", json={"confirm": ERASE_CONFIRMATION})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["erased"] is True and body["rows_deleted"]["papers"] == 2

    for table in ALL_TABLES:
        assert daemon.store.count_rows(table) == 0, table
    assert _files(output) == [] and _files(archive) == []
    assert output.is_dir() and archive.is_dir()  # directories kept, empty
    # nothing outside the configured paths was touched
    assert db_path.is_file()
    assert world.topics_file.read_text() == topics_before
    assert len(_files(world.kavita_library)) == 4  # destination copies are not ours to erase
    assert any("event=DataErased" in line for line in _log_lines(daemon))
    assert client.get("/runs").json() == []


# ---------------------------------------------------------------------------
# Privacy NFRs
# ---------------------------------------------------------------------------


def _forbidden_in_prompts(world: World, daemon: PaperGeneratorDaemon, run_id: str) -> list[str]:
    items = [
        run_id,
        socket.gethostname(),
        os.getcwd(),
        str(world.tmp_path),
        str(world.topics_file),
        str(daemon.settings.database_path),
        "local_bugle.db",
        LLM_KEY,
        KAVITA_KEY,
        NTFY_TOPIC,
        "searxng",
        NEWS_HOST,
        "kavita",
        "reader@example.test",
        "http://",
        "https://",
    ]
    try:
        user = getpass.getuser()
        if len(user) > 3:
            items.append(user)
    except Exception:  # pragma: no cover
        pass
    return [i for i in items if i]


def test_privacy_llm_prompts_contain_only_interest_and_article_content(world):
    daemon = world.build()
    outcome = daemon.on_schedule_fire()
    assert outcome is not None and outcome.succeeded
    assert world.llm_route.call_count == 8

    forbidden = _forbidden_in_prompts(world, daemon, outcome.run_id)
    titles = {a.title for a in daemon.store.list_articles(outcome.run_id)}
    for headers, body in world.llm_requests:
        # the request carries a single user message: no system prompt, no metadata
        assert set(body) == {"model", "max_tokens", "messages"}
        assert [m["role"] for m in body["messages"]] == ["user"]
        prompt = body["messages"][0]["content"]
        leaked = [item for item in forbidden if item.lower() in prompt.lower()]
        assert not leaked, f"prompt leaks {leaked}: {prompt!r}"
        # ... and it is about one of the configured interests / discovered articles
        assert any(t in prompt for t in TOPICS)
        assert any(t in prompt for t in titles)
        assert headers["x-api-key"] == LLM_KEY  # the key is only a header, never content
    summaries = [p for p in world.prompts if not p.startswith("Rate how relevant")]
    assert summaries and all(ARTICLE_BODY.split(".")[0] in p for p in summaries)
    # search queries are just the interest text
    assert sorted(world.search_queries) == sorted(TOPICS)


class _OpenAudit:
    """Records every file the process opens while active (``sys.addaudithook``)."""

    active: _OpenAudit | None = None
    installed = False

    def __init__(self) -> None:
        self.opened: list[tuple[str, bool]] = []
        self.thread_ids: set[int] = set()

    @classmethod
    def install(cls) -> None:
        if cls.installed:
            return

        def hook(event: str, args: tuple) -> None:
            audit = cls.active
            if audit is None or event != "open":
                return
            path, mode, flags = args
            if not isinstance(path, (str, bytes, os.PathLike)):
                return  # an fd
            path = os.fsdecode(path)
            writing = False
            if isinstance(mode, str):
                writing = any(c in mode for c in "wax+")
            elif isinstance(flags, int):
                writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
            audit.opened.append((path, writing))

        sys.addaudithook(hook)
        cls.installed = True

    def __enter__(self) -> _OpenAudit:
        self.install()
        type(self).active = self
        return self

    def __exit__(self, *exc: object) -> None:
        type(self).active = None


def _within(path: str, roots: list[Path]) -> bool:
    p = Path(os.path.abspath(path))
    return any(p == r or r in p.parents for r in roots)


def test_privacy_no_component_touches_files_outside_configured_paths(world, tmp_path):
    # Decoy host data next to the configured paths: nothing may open it.
    decoy_dir = tmp_path / "host"
    decoy = decoy_dir / "private-notes.txt"
    decoy.write_text("my bank PIN is 1234")
    (tmp_path / "secrets.env").write_text("SECRET=1")

    daemon = world.build(paper_retention_days=0)  # exercise ARCHIVE too
    with _OpenAudit() as audit:
        outcome = daemon.on_schedule_fire()
    assert outcome is not None and outcome.succeeded
    assert _files(daemon.settings.archive_path)

    settings = daemon.settings
    configured = [
        Path(os.path.abspath(p))
        for p in (
            settings.data_dir,
            settings.output_path,
            settings.archive_path,
            settings.log_path,
            settings.database_path.parent,
            world.topics_file,  # the static file interest source
            world.kavita_library,  # the Kavita export library_path
        )
    ]
    # The interpreter, stdlib and installed libraries (fonts, CA bundles, ...).
    lib_dirs = {sysconfig.get_path(name) for name in ("stdlib", "platstdlib", "purelib", "platlib")}
    runtime = [
        Path(os.path.abspath(p))
        for p in {*lib_dirs, *sys.path}
        if p and Path(p).is_dir() and Path(os.path.abspath(p)) != Path(os.getcwd())
    ]
    import local_bugle

    runtime.append(Path(local_bugle.__file__).parent)

    opened = [(p, w) for p, w in audit.opened if not p.startswith(("/dev/", "/proc/"))]
    assert opened, "the audit hook recorded nothing"
    outside = [p for p, _ in opened if not _within(p, configured + runtime)]
    assert outside == [], f"files opened outside the configured paths: {outside}"
    # nothing at all was written outside the configured paths
    written_outside = [p for p, w in opened if w and not _within(p, configured)]
    assert written_outside == [], written_outside
    # tmp_path-level host data was never opened: only the one configured topics file
    host_opened = {p for p, _ in opened if _within(p, [decoy_dir])}
    assert host_opened == {str(world.topics_file)}
    assert str(tmp_path / "secrets.env") not in {p for p, _ in opened}


def test_privacy_pdf_rendering_ignores_reportlab_files_in_home(tmp_path):
    """reportlab would read and *execute* ~/.reportlab_mods and ~/.reportlab_settings."""
    import subprocess

    home = tmp_path / "home"
    home.mkdir()
    marker = tmp_path / "executed"
    for name in (".reportlab_mods", ".reportlab_settings"):
        (home / name).write_text(f"open({str(marker)!r}, 'a').write({name!r})\n")
    out = tmp_path / "out"
    code = (
        "from local_bugle.assembly import PaperAssembler; "
        f"p = PaperAssembler(output_dir={str(out)!r}).assemble([], 'run1'); "
        "print(p.pdf_path)"
    )
    env = {**os.environ, "HOME": str(home)}
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert Path(result.stdout.strip()).is_file()
    assert not marker.exists(), marker.read_text()
