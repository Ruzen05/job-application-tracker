"""FastAPI REST API and dark-mode Job Pipeline & Funnel Dashboard."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib import resources
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from job_tracker.config import Settings
from job_tracker.db import Database
from job_tracker.models import (
    Application,
    ApplicationCreate,
    ApplicationEvent,
    ApplicationStatus,
    ApplicationUpdate,
    FunnelMetrics,
    IngestSummary,
)
from job_tracker.services.email_parser import EmailParser
from job_tracker.services.tracker import JobTrackerService


class IngestRequest(BaseModel):
    """Payload for ``POST /api/ingest`` accepting raw email text or a local path."""

    raw_email: str | None = None
    path: str | None = None
    source_name: str = "web_ingest"


def _load_dashboard_html() -> str:
    return resources.files("job_tracker").joinpath("dashboard.html").read_text(encoding="utf-8")


def create_app(db_path: Path | None = None, settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or Settings.from_env(db_path=db_path)

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        db = Database(resolved_settings.db_path)
        await db.connect()
        parser = EmailParser(resolved_settings)
        app_instance.state.settings = resolved_settings
        app_instance.state.db = db
        app_instance.state.tracker = JobTrackerService(db, parser)
        try:
            yield
        finally:
            await db.close()

    api = FastAPI(
        title="Job Application Tracker",
        version="0.1.0",
        description="Async SQLite job application tracker with ATS parsing and funnel analytics.",
        lifespan=lifespan,
    )

    async def _get_tracker(request: Request) -> JobTrackerService:
        tracker: JobTrackerService | None = getattr(request.app.state, "tracker", None)
        if tracker is None:
            db = Database(resolved_settings.db_path)
            await db.connect()
            tracker = JobTrackerService(db, EmailParser(resolved_settings))
            request.app.state.db = db
            request.app.state.tracker = tracker
        return tracker

    @api.get("/", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        return HTMLResponse(content=_load_dashboard_html())

    @api.get("/health")
    async def health(request: Request) -> dict[str, str]:
        await _get_tracker(request)
        db: Database = request.app.state.db
        ok = await db.health_check()
        return {"status": "ok", "database": "ok" if ok else "error"}

    @api.get("/api/applications", response_model=list[Application])
    async def list_applications(
        request: Request,
        status_filter: Annotated[ApplicationStatus | None, Query(alias="status")] = None,
        search: Annotated[str | None, Query()] = None,
    ) -> list[Application]:
        tracker = await _get_tracker(request)
        return await tracker.list_applications(status=status_filter, search=search)

    @api.post(
        "/api/applications",
        response_model=Application,
        status_code=status.HTTP_201_CREATED,
    )
    async def create_application(request: Request, payload: ApplicationCreate) -> Application:
        tracker = await _get_tracker(request)
        return await tracker.create_application(payload)

    @api.patch("/api/applications/{application_id}", response_model=Application)
    async def update_application(
        request: Request,
        application_id: int,
        payload: ApplicationUpdate,
    ) -> Application:
        tracker = await _get_tracker(request)
        try:
            updated = await tracker.update_application(application_id, payload)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Application {application_id} not found",
            )
        return updated

    @api.get("/api/applications/{application_id}/events", response_model=list[ApplicationEvent])
    async def list_application_events(
        request: Request,
        application_id: int,
    ) -> list[ApplicationEvent]:
        tracker = await _get_tracker(request)
        existing = await tracker.get_application(application_id)
        if existing is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Application {application_id} not found",
            )
        return await tracker.get_events(application_id)

    @api.post("/api/ingest", response_model=IngestSummary)
    async def ingest_email(request: Request, payload: IngestRequest) -> IngestSummary:
        tracker = await _get_tracker(request)
        if payload.raw_email:
            return await tracker.ingest_raw_email(
                payload.raw_email,
                source_name=payload.source_name,
            )
        if payload.path:
            target = Path(payload.path)
            if not target.exists():
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Path not found: {target}",
                )
            return await tracker.ingest_path(target)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Provide either 'raw_email' or 'path'.",
        )

    @api.get("/api/funnel", response_model=FunnelMetrics)
    async def get_funnel(request: Request) -> FunnelMetrics:
        tracker = await _get_tracker(request)
        return await tracker.get_funnel_metrics()

    return api


app = create_app()
