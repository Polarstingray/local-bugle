"""The configuration interface: a small local REST API served by the daemon.

This API is the single configuration surface (design Sec. 4.1.1). It covers
schedule and timeout, retention and archive folder, AI backend and budget,
notifications, interest sources, export destinations, log review, reading the
latest paper, and erasing all data. The OpenAPI UI at ``/docs`` doubles as a
minimal web UI.

Secrets never pass through it. Configuration only holds the *names* of
environment variables (``*_env`` keys). Inline secret keys are rejected by the
source and destination validators and by the ``extra="forbid"`` settings
model. Validation errors are returned without echoing the submitted values.

There is no authentication: v1 has a single user on the local network
(design constraint 1). The API binds to ``127.0.0.1`` by default, and the
container image binds ``0.0.0.0`` so the published port works.

Endpoints::

    GET  /health                      GET  /status
    GET  /settings                    PUT  /settings            (partial deep-merge)
    GET  /interest-sources            POST /interest-sources
    GET|PUT|DELETE /interest-sources/{source_id}
    GET  /export-destinations         POST /export-destinations
    GET|PUT|DELETE /export-destinations/{destination_id}
    GET  /interests                   GET  /runs   GET /runs/{run_id}
    POST /runs                        (manual trigger; 409 if a run is in progress)
    GET  /logs?limit=200              GET  /papers
    GET  /papers/latest?format=pdf|epub
    GET  /papers/{paper_id}?format=pdf|epub
    POST /erase  {"confirm": "ERASE ALL MY DATA"}
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal
from zoneinfo import ZoneInfo

from fastapi import Body, FastAPI, HTTPException, Query, Response, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from local_bugle import __version__
from local_bugle.config import Settings, deep_merge
from local_bugle.export.factory import ExportDestinationConfigError, validate_destination_config
from local_bugle.interests.factory import InterestSourceConfigError, validate_source_config
from local_bugle.models import (
    DestinationType,
    ExportDestinationConfig,
    GenerationRun,
    InterestSourceConfig,
    Paper,
    SourceType,
)

if TYPE_CHECKING:
    from local_bugle.daemon import PaperGeneratorDaemon

__all__ = ["ERASE_CONFIRMATION", "create_app"]

#: Exact phrase the client must send to ``POST /erase``.
ERASE_CONFIRMATION = "ERASE ALL MY DATA"

#: 422 (named UNPROCESSABLE_ENTITY or _CONTENT depending on the Starlette version).
_UNPROCESSABLE = 422

_SECRET_HINTS = ("token", "password", "secret", "api_key", "apikey", "passwd", "key")


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InterestSourceIn(_Body):
    """Request body for creating or replacing an interest source."""

    source_type: SourceType
    config: dict[str, Any] = Field(default_factory=dict)
    retention_days: int = Field(default=30, ge=1)


class ExportDestinationIn(_Body):
    """Request body for creating or replacing an export destination."""

    destination_type: DestinationType
    config: dict[str, Any] = Field(default_factory=dict)
    per_destination_retention_days: int | None = Field(default=None, ge=1)


class EraseRequest(_Body):
    """Request body for ``POST /erase``; ``confirm`` must equal the confirmation phrase."""

    confirm: str = ""


# ---------------------------------------------------------------------------
# Serialisation helpers (never include secrets)
# ---------------------------------------------------------------------------


def _redact(config: dict[str, Any]) -> dict[str, Any]:
    """Mask any value whose key looks like an inline secret (defence in depth)."""
    out: dict[str, Any] = {}
    for key, value in config.items():
        lowered = key.lower()
        if not lowered.endswith("_env") and any(h in lowered for h in _SECRET_HINTS):
            out[key] = "***"
        else:
            out[key] = value
    return out


def _source_out(row: InterestSourceConfig) -> dict[str, Any]:
    return {
        "source_id": row.source_id,
        "source_type": str(row.source_type),
        "config": _redact(dict(row.config)),
        "retention_days": row.retention_days,
    }


def _destination_out(row: ExportDestinationConfig) -> dict[str, Any]:
    return {
        "destination_id": row.destination_id,
        "destination_type": str(row.destination_type),
        "config": _redact(dict(row.config)),
        "per_destination_retention_days": row.per_destination_retention_days,
    }


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _run_out(run: GenerationRun) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "status": run.status.value,
        "trigger_type": run.trigger_type.value,
        "started_at": _iso(run.started_at),
        "ended_at": _iso(run.ended_at),
        "abort_reason": run.abort_reason.value if run.abort_reason else None,
    }


def _paper_out(paper: Paper) -> dict[str, Any]:
    return {
        "paper_id": paper.paper_id,
        "run_id": paper.run_id,
        "generated_at": _iso(paper.generated_at),
        "archived_at": _iso(paper.archived_at),
        "has_epub": bool(paper.epub_path),
        "pdf_url": f"/papers/{paper.paper_id}?format=pdf",
        "epub_url": f"/papers/{paper.paper_id}?format=epub" if paper.epub_path else None,
    }


def _validation_detail(exc: ValidationError) -> list[dict[str, Any]]:
    # include_input=False: never echo submitted values (they could be secrets).
    return [
        {"loc": list(err.get("loc", ())), "msg": err.get("msg", ""), "type": err.get("type")}
        for err in exc.errors(include_url=False, include_input=False, include_context=False)
    ]


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app(daemon: PaperGeneratorDaemon) -> FastAPI:
    """Build the FastAPI app bound to ``daemon`` (its store, settings and logger)."""
    from local_bugle.daemon import DEPLOYMENT_FIELDS

    app = FastAPI(
        title="The Local Bugle",
        version=__version__,
        description="Configuration interface for The Local Bugle daemon.",
    )
    store = daemon.store

    # -- health / status ---------------------------------------------------------

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__}

    @app.get("/status")
    def status_() -> dict[str, Any]:
        current = daemon.current_run
        next_fire = next_fire_local = None
        try:
            when = daemon.scheduler.next_fire_at()
            next_fire = _iso(when)
            settings = daemon.settings
            next_fire_local = when.astimezone(ZoneInfo(settings.timezone)).isoformat()
        except Exception:  # pragma: no cover - defensive
            pass
        last = daemon.last_outcome
        return {
            "run_in_progress": daemon.run_in_progress,
            "current_run": _run_out(current.run) if current is not None else None,
            "scheduler_running": daemon.scheduler.running,
            "next_fire_at": next_fire,
            "next_fire_at_local": next_fire_local,
            "last_outcome": None
            if last is None
            else {
                "run_id": last.run_id,
                "succeeded": last.succeeded,
                "abort_reason": last.abort_reason.value if last.abort_reason else None,
                "message": last.message,
                "partial_failures": last.partial_failures,
                "chapters": last.chapters,
            },
        }

    # -- settings ------------------------------------------------------------------

    @app.get("/settings")
    def get_settings() -> dict[str, Any]:
        data = daemon.settings.model_dump(mode="json")
        data["_read_only"] = sorted(DEPLOYMENT_FIELDS)
        return data

    @app.put("/settings")
    def put_settings(body: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
        body = {k: v for k, v in body.items() if k != "_read_only"}
        current = daemon.settings.model_dump(mode="json")
        changed_deployment = sorted(
            name for name in DEPLOYMENT_FIELDS if name in body and body[name] != current[name]
        )
        if changed_deployment:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=f"deployment settings are read-only via the API: {changed_deployment};"
                " set them in the config file or environment",
            )
        try:
            new = Settings.model_validate(deep_merge(current, body))
        except ValidationError as exc:
            raise HTTPException(_UNPROCESSABLE, detail=_validation_detail(exc)) from None
        data = daemon.update_settings(new).model_dump(mode="json")
        data["_read_only"] = sorted(DEPLOYMENT_FIELDS)
        return data

    # -- interest sources -----------------------------------------------------------

    def _check_source(row: InterestSourceConfig) -> None:
        try:
            validate_source_config(row)
        except InterestSourceConfigError as exc:
            raise HTTPException(_UNPROCESSABLE, detail=str(exc)) from None

    @app.get("/interest-sources")
    def list_sources() -> list[dict[str, Any]]:
        return [_source_out(r) for r in store.list_interest_sources()]

    @app.post("/interest-sources", status_code=status.HTTP_201_CREATED)
    def create_source(body: InterestSourceIn) -> dict[str, Any]:
        row = InterestSourceConfig(body.source_type, body.config, body.retention_days)
        _check_source(row)
        store.save_interest_source(row)
        _log("InterestSourceCreated", f"source={row.source_id} type={row.source_type}")
        return _source_out(row)

    @app.get("/interest-sources/{source_id}")
    def get_source(source_id: str) -> dict[str, Any]:
        row = store.get_interest_source(source_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="unknown interest source")
        return _source_out(row)

    @app.put("/interest-sources/{source_id}")
    def update_source(source_id: str, body: InterestSourceIn) -> dict[str, Any]:
        if store.get_interest_source(source_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="unknown interest source")
        row = InterestSourceConfig(
            body.source_type, body.config, body.retention_days, source_id=source_id
        )
        _check_source(row)
        store.save_interest_source(row)
        _log("InterestSourceUpdated", f"source={source_id}")
        return _source_out(row)

    @app.delete("/interest-sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_source(source_id: str) -> Response:
        if not store.delete_interest_source(source_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="unknown interest source")
        _log("InterestSourceDeleted", f"source={source_id}")
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # -- export destinations -----------------------------------------------------------

    def _check_destination(row: ExportDestinationConfig) -> None:
        try:
            validate_destination_config(row)
        except ExportDestinationConfigError as exc:
            raise HTTPException(_UNPROCESSABLE, detail=str(exc)) from None

    @app.get("/export-destinations")
    def list_destinations() -> list[dict[str, Any]]:
        return [_destination_out(r) for r in store.list_export_destinations()]

    @app.post("/export-destinations", status_code=status.HTTP_201_CREATED)
    def create_destination(body: ExportDestinationIn) -> dict[str, Any]:
        row = ExportDestinationConfig(
            body.destination_type, body.config, body.per_destination_retention_days
        )
        _check_destination(row)
        store.save_export_destination(row)
        _log(
            "ExportDestinationCreated",
            f"destination={row.destination_id} type={row.destination_type}",
        )
        return _destination_out(row)

    @app.get("/export-destinations/{destination_id}")
    def get_destination(destination_id: str) -> dict[str, Any]:
        row = store.get_export_destination(destination_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="unknown export destination")
        return _destination_out(row)

    @app.put("/export-destinations/{destination_id}")
    def update_destination(destination_id: str, body: ExportDestinationIn) -> dict[str, Any]:
        if store.get_export_destination(destination_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="unknown export destination")
        row = ExportDestinationConfig(
            body.destination_type,
            body.config,
            body.per_destination_retention_days,
            destination_id=destination_id,
        )
        _check_destination(row)
        store.save_export_destination(row)
        _log("ExportDestinationUpdated", f"destination={destination_id}")
        return _destination_out(row)

    @app.delete("/export-destinations/{destination_id}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_destination(destination_id: str) -> Response:
        if not store.delete_export_destination(destination_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="unknown export destination")
        _log("ExportDestinationDeleted", f"destination={destination_id}")
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # -- interests / runs / logs ---------------------------------------------------------

    @app.get("/interests")
    def list_interests(
        source_id: str | None = None, include_expired: bool = False
    ) -> list[dict[str, Any]]:
        active_at = None if include_expired else daemon.clock()
        return [
            {
                "interest_id": i.interest_id,
                "source_id": i.source_id,
                "value": i.value,
                "discovered_at": _iso(i.discovered_at),
                "expires_at": _iso(i.expires_at),
            }
            for i in store.list_interests(source_id=source_id, active_at=active_at)
        ]

    @app.get("/runs")
    def list_runs(limit: int = Query(50, ge=1, le=1000)) -> list[dict[str, Any]]:
        return [_run_out(r) for r in store.list_runs(limit=limit)]

    @app.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="unknown run")
        data = _run_out(run)
        articles = store.list_articles(run_id)
        data["articles"] = {
            "total": len(articles),
            "included": sum(1 for a in articles if a.decision and a.decision.value == "included"),
            "skipped": sum(1 for a in articles if a.decision and a.decision.value == "skipped"),
        }
        data["chapters"] = len(store.list_chapters(run_id))
        data["papers"] = [_paper_out(p) for p in store.list_papers() if p.run_id == run_id]
        return data

    @app.post("/runs", status_code=status.HTTP_202_ACCEPTED)
    def trigger_run() -> dict[str, Any]:
        if not daemon.trigger_manual_run():
            raise HTTPException(status.HTTP_409_CONFLICT, detail="a run is already in progress")
        return {"accepted": True, "trigger_type": "manual"}

    @app.get("/logs")
    def logs(limit: int = Query(200, ge=1, le=5000)) -> dict[str, Any]:
        lines = daemon.logger.tail(limit) if daemon.logger is not None else []
        return {"lines": lines}

    # -- papers -------------------------------------------------------------------------

    @app.get("/papers")
    def list_papers(limit: int = Query(50, ge=1, le=1000)) -> list[dict[str, Any]]:
        return [_paper_out(p) for p in store.list_papers(limit=limit)]

    def _serve(paper: Paper | None, fmt: str) -> FileResponse:
        if paper is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="no paper available")
        raw = paper.pdf_path if fmt == "pdf" else paper.epub_path
        if not raw:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"paper has no {fmt} file")
        if paper.is_archived or "#" in raw:
            raise HTTPException(
                status.HTTP_410_GONE,
                detail="paper has been archived; see the configured archive folder",
            )
        path = Path(raw).resolve()
        root = daemon.settings.output_path.resolve()
        # Only ever serve files the daemon itself generated (SRS-BU-UBR-01/02).
        if not path.is_relative_to(root) or not path.is_file():
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="paper file not found")
        media = "application/pdf" if fmt == "pdf" else "application/epub+zip"
        return FileResponse(path, media_type=media, filename=path.name)

    @app.get("/papers/latest")
    def latest_paper(fmt: Literal["pdf", "epub"] = Query("pdf", alias="format")) -> FileResponse:
        papers = store.list_papers(archived=False, limit=1)
        return _serve(papers[0] if papers else None, fmt)

    @app.get("/papers/{paper_id}")
    def get_paper(
        paper_id: str, fmt: Literal["pdf", "epub"] = Query("pdf", alias="format")
    ) -> FileResponse:
        return _serve(store.get_paper(paper_id), fmt)

    # -- erasure ----------------------------------------------------------------------------

    @app.post("/erase")
    def erase(body: EraseRequest) -> dict[str, Any]:
        if body.confirm != ERASE_CONFIRMATION:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=f'confirmation required: send {{"confirm": "{ERASE_CONFIRMATION}"}}',
            )
        from local_bugle.daemon import RunInProgressError
        from local_bugle.privacy import ErasureError

        try:
            report = daemon.erase_all_data()
        except RunInProgressError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from None
        except ErasureError as exc:
            rep = getattr(exc, "report", None)
            detail: dict[str, Any] = {"message": "erasure refused or incomplete"}
            if rep is not None:
                detail["errors"] = len(rep.errors)
                detail["rows_deleted"] = rep.rows_deleted
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, detail=detail) from None
        return {
            "erased": True,
            "rows_deleted": report.rows_deleted,
            "paths_removed": len(report.removed_paths),
        }

    def _log(event_type: str, detail: str) -> None:
        if daemon.logger is not None:
            daemon.logger.log(event_type, detail)

    return app
