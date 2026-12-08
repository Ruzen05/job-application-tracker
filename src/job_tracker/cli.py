"""Typer + Rich CLI for Job Application Tracker."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated

import typer
import uvicorn
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from job_tracker.config import Settings
from job_tracker.db import Database
from job_tracker.models import (
    ApplicationCreate,
    ApplicationStatus,
    ApplicationUpdate,
    ATSPlatform,
    IngestSummary,
)
from job_tracker.services.email_parser import EmailParser
from job_tracker.services.tracker import JobTrackerService
from job_tracker.web import create_app

app = typer.Typer(
    name="job-tracker",
    help="Async SQLite job application tracker with ATS email parsing & funnel dashboard.",
    no_args_is_help=True,
)
console = Console()

STATUS_COLORS: dict[ApplicationStatus, str] = {
    ApplicationStatus.APPLIED: "cyan",
    ApplicationStatus.SCREENING: "yellow",
    ApplicationStatus.INTERVIEW: "magenta",
    ApplicationStatus.OFFER: "green",
    ApplicationStatus.REJECTED: "red",
    ApplicationStatus.WITHDRAWN: "bright_black",
}


def _resolve_settings(db_path: Path | None) -> Settings:
    return Settings.from_env(db_path=db_path)


async def _run_with_tracker(
    settings: Settings,
    fn,
):
    async with Database(settings.db_path) as db:
        tracker = JobTrackerService(db, EmailParser(settings))
        return await fn(tracker)


def _render_ingest_summary(summary: IngestSummary, title: str = "Ingestion Summary") -> None:
    stats = (
        f"[bold]Total:[/bold] {summary.total_messages}  |  "
        f"[green]Created:[/green] {summary.created}  |  "
        f"[blue]Updated:[/blue] {summary.updated}  |  "
        f"[yellow]Deduplicated:[/yellow] {summary.deduplicated}  |  "
        f"[magenta]Skipped (Stale):[/magenta] {summary.skipped_downgrade}"
    )
    console.print(Panel(stats, title=title, border_style="blue"))

    if summary.items:
        table = Table(box=box.ROUNDED, show_header=True, header_style="bold cyan")
        table.add_column("Action", style="bold")
        table.add_column("ID", justify="right")
        table.add_column("Company")
        table.add_column("Role")
        table.add_column("ATS")
        table.add_column("Detected")
        table.add_column("Current")

        for item in summary.items:
            curr = item.current_status.value if item.current_status else "-"
            table.add_row(
                item.action,
                str(item.application_id or "-"),
                item.company,
                item.role_title,
                item.ats_platform,
                item.detected_status.value,
                curr,
            )
        console.print(table)

    for err in summary.errors:
        console.print(f"[red]Error:[/red] {err}")


@app.callback()
def main(
    ctx: typer.Context,
    db: Annotated[
        Path | None,
        typer.Option("--db", help="Path to SQLite database file."),
    ] = None,
) -> None:
    """Configure shared CLI options."""
    ctx.ensure_object(dict)
    ctx.obj["db_path"] = db


@app.command()
def ingest(
    ctx: typer.Context,
    path_or_dir: Annotated[Path, typer.Argument(help="Path to an email file or directory.")],
    db: Annotated[Path | None, typer.Option("--db", help="Override SQLite database path.")] = None,
) -> None:
    """Ingest .eml, .mbox, or raw text files into the tracker."""
    settings = _resolve_settings(db or ctx.obj.get("db_path"))

    async def _run(tracker: JobTrackerService) -> IngestSummary:
        return await tracker.ingest_path(path_or_dir)

    try:
        summary = asyncio.run(_run_with_tracker(settings, _run))
    except FileNotFoundError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    _render_ingest_summary(summary, title=f"Ingested: {path_or_dir}")


@app.command("fetch-imap")
def fetch_imap(
    ctx: typer.Context,
    folder: Annotated[str | None, typer.Option(help="IMAP folder name.")] = None,
    query: Annotated[str, typer.Option(help="IMAP search criteria.")] = "UNSEEN",
    limit: Annotated[int, typer.Option(help="Maximum emails to fetch.")] = 50,
    db: Annotated[Path | None, typer.Option("--db", help="Override SQLite database path.")] = None,
) -> None:
    """Fetch matching emails from an IMAP inbox and ingest them."""
    settings = _resolve_settings(db or ctx.obj.get("db_path"))

    async def _run(tracker: JobTrackerService) -> IngestSummary:
        return await tracker.fetch_imap(folder=folder, search_criteria=query, limit=limit)

    try:
        summary = asyncio.run(_run_with_tracker(settings, _run))
    except Exception as exc:
        console.print(f"[red]IMAP fetch failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    _render_ingest_summary(summary, title="IMAP Ingestion Summary")


@app.command("list")
def list_applications(
    ctx: typer.Context,
    status: Annotated[
        ApplicationStatus | None,
        typer.Option("--status", help="Filter by status."),
    ] = None,
    search: Annotated[
        str | None,
        typer.Option("--search", help="Filter by company, role, ATS, or notes."),
    ] = None,
    db: Annotated[Path | None, typer.Option("--db", help="Override SQLite database path.")] = None,
) -> None:
    """List tracked job applications."""
    settings = _resolve_settings(db or ctx.obj.get("db_path"))

    async def _run(tracker: JobTrackerService):
        return await tracker.list_applications(status=status, search=search)

    apps = asyncio.run(_run_with_tracker(settings, _run))
    table = Table(title=f"Job Applications ({len(apps)})", box=box.ROUNDED)
    table.add_column("ID", justify="right", style="bold")
    table.add_column("Company", style="bold white")
    table.add_column("Role")
    table.add_column("ATS")
    table.add_column("Status")
    table.add_column("Updated")

    for item in apps:
        color = STATUS_COLORS.get(item.status, "white")
        table.add_row(
            str(item.id),
            item.company,
            item.role_title,
            item.ats_platform,
            f"[{color}]{item.status.value}[/{color}]",
            item.updated_at[:19].replace("T", " "),
        )
    console.print(table)


@app.command()
def add(
    ctx: typer.Context,
    company: Annotated[str, typer.Option("--company", prompt=True, help="Company name.")],
    role: Annotated[str, typer.Option("--role", prompt=True, help="Role title.")],
    status: Annotated[
        ApplicationStatus,
        typer.Option("--status", help="Initial application status."),
    ] = ApplicationStatus.APPLIED,
    ats: Annotated[
        ATSPlatform,
        typer.Option("--ats", help="ATS platform."),
    ] = ATSPlatform.DIRECT,
    location: Annotated[str, typer.Option("--location", help="Job location.")] = "",
    url: Annotated[str, typer.Option("--url", help="Job posting URL.")] = "",
    notes: Annotated[str, typer.Option("--notes", help="Optional notes.")] = "",
    db: Annotated[Path | None, typer.Option("--db", help="Override SQLite database path.")] = None,
) -> None:
    """Manually add a job application."""
    settings = _resolve_settings(db or ctx.obj.get("db_path"))
    payload = ApplicationCreate(
        company=company,
        role_title=role,
        status=status,
        ats_platform=ats,
        location=location,
        job_url=url,
        notes=notes,
    )

    async def _run(tracker: JobTrackerService):
        return await tracker.create_application(payload)

    created = asyncio.run(_run_with_tracker(settings, _run))
    console.print(
        f"[green]Added #{created.id}:[/green] {created.company} — "
        f"{created.role_title} ({created.status.value})"
    )


@app.command()
def update(
    ctx: typer.Context,
    application_id: Annotated[int, typer.Argument(help="Application ID.")],
    status: Annotated[ApplicationStatus, typer.Argument(help="New application status.")],
    notes: Annotated[str | None, typer.Option("--notes", help="Updated notes.")] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Allow downgrade or transition out of terminal stages."),
    ] = False,
    db: Annotated[Path | None, typer.Option("--db", help="Override SQLite database path.")] = None,
) -> None:
    """Update the status of an existing job application."""
    settings = _resolve_settings(db or ctx.obj.get("db_path"))
    payload = ApplicationUpdate(status=status, notes=notes, allow_downgrade=force)

    async def _run(tracker: JobTrackerService):
        return await tracker.update_application(application_id, payload)

    try:
        updated = asyncio.run(_run_with_tracker(settings, _run))
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc

    if updated is None:
        console.print(f"[red]Application #{application_id} not found.[/red]")
        raise typer.Exit(code=1)

    console.print(
        f"[green]Updated #{updated.id}:[/green] {updated.company} — "
        f"{updated.role_title} -> [bold]{updated.status.value}[/bold]"
    )


@app.command()
def funnel(
    ctx: typer.Context,
    db: Annotated[Path | None, typer.Option("--db", help="Override SQLite database path.")] = None,
) -> None:
    """Display pipeline conversion funnel metrics."""
    settings = _resolve_settings(db or ctx.obj.get("db_path"))

    async def _run(tracker: JobTrackerService):
        return await tracker.get_funnel_metrics()

    metrics = asyncio.run(_run_with_tracker(settings, _run))
    table = Table(title="Conversion Funnel", box=box.ROUNDED)
    table.add_column("Stage", style="bold")
    table.add_column("Count", justify="right")

    table.add_row("Total Applications", str(metrics.total))
    table.add_row("Active Pipeline", str(metrics.active_count))
    table.add_row("Reached Screening+", str(metrics.reached_screening))
    table.add_row("Reached Interview+", str(metrics.reached_interview))
    table.add_row("Reached Offer", str(metrics.reached_offer))
    table.add_row("Rejected", str(metrics.by_status.get("rejected", 0)))
    table.add_row("Withdrawn", str(metrics.by_status.get("withdrawn", 0)))
    table.add_row("Interview Rate", f"{metrics.interview_rate * 100:.1f}%")
    table.add_row("Offer Rate", f"{metrics.offer_rate * 100:.1f}%")
    console.print(table)


@app.command()
def serve(
    ctx: typer.Context,
    host: Annotated[str | None, typer.Option("--host", help="Bind host.")] = None,
    port: Annotated[int | None, typer.Option("--port", help="Bind port.")] = None,
    reload: Annotated[bool, typer.Option("--reload", help="Enable auto-reload.")] = False,
    db: Annotated[Path | None, typer.Option("--db", help="Override SQLite database path.")] = None,
) -> None:
    """Start the FastAPI web dashboard server."""
    settings = _resolve_settings(db or ctx.obj.get("db_path"))
    bind_host = host or settings.web_host
    bind_port = port or settings.web_port
    if reload:
        uvicorn.run("job_tracker.web:app", host=bind_host, port=bind_port, reload=True)
    else:
        uvicorn.run(create_app(settings=settings), host=bind_host, port=bind_port)
