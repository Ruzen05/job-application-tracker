"""Integration tests for FastAPI endpoints and Typer CLI commands."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from job_tracker.cli import app as cli_app
from job_tracker.web import create_app

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"


def test_web_api_and_dashboard_flow(tmp_path: Path) -> None:
    db_path = tmp_path / "web_test.db"
    web_app = create_app(db_path=db_path)

    with TestClient(web_app) as client:
        # Health & Dashboard HTML
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok", "database": "ok"}

        home = client.get("/")
        assert home.status_code == 200
        assert "Job Application Tracker" in home.text

        # Create manual application
        create_res = client.post(
            "/api/applications",
            json={
                "company": "OpenAI",
                "role_title": "Systems Engineer",
                "ats_platform": "Ashby",
                "status": "applied",
                "location": "San Francisco",
            },
        )
        assert create_res.status_code == 201
        created = create_res.json()
        app_id = created["id"]
        assert created["company"] == "OpenAI"

        # Upgrade status via PATCH
        patch_res = client.patch(
            f"/api/applications/{app_id}",
            json={"status": "interview", "notes": "Technical screen scheduled"},
        )
        assert patch_res.status_code == 200
        assert patch_res.json()["status"] == "interview"

        # Downgrade blocked without allow_downgrade
        blocked_res = client.patch(
            f"/api/applications/{app_id}",
            json={"status": "applied"},
        )
        assert blocked_res.status_code == 409

        # Events timeline endpoint
        events_res = client.get(f"/api/applications/{app_id}/events")
        assert events_res.status_code == 200
        assert [ev["new_status"] for ev in events_res.json()] == ["applied", "interview"]

        # Ingest raw email via API
        raw_eml = (SAMPLES_DIR / "04_rejection_update.eml").read_text(encoding="utf-8")
        ingest_res = client.post("/api/ingest", json={"raw_email": raw_eml})
        assert ingest_res.status_code == 200
        ingest_json = ingest_res.json()
        assert ingest_json["created"] == 1
        assert ingest_json["items"][0]["company"] == "Datadog"
        assert ingest_json["items"][0]["detected_status"] == "rejected"

        # List & Funnel endpoints
        list_res = client.get("/api/applications", params={"status": "interview"})
        assert list_res.status_code == 200
        assert len(list_res.json()) == 1

        funnel_res = client.get("/api/funnel")
        assert funnel_res.status_code == 200
        funnel = funnel_res.json()
        assert funnel["total"] == 2
        assert funnel["reached_interview"] == 1
        assert funnel["interview_rate"] == 0.5


def test_cli_end_to_end(tmp_path: Path) -> None:
    runner = CliRunner()
    db_path = tmp_path / "cli_test.db"

    ingest_res = runner.invoke(cli_app, ["--db", str(db_path), "ingest", str(SAMPLES_DIR)])
    assert ingest_res.exit_code == 0, ingest_res.stdout
    assert "Stripe" in ingest_res.stdout
    assert "Datadog" in ingest_res.stdout

    add_res = runner.invoke(
        cli_app,
        [
            "--db",
            str(db_path),
            "add",
            "--company",
            "Anthropic",
            "--role",
            "Platform Engineer",
            "--ats",
            "Greenhouse",
            "--status",
            "applied",
        ],
    )
    assert add_res.exit_code == 0, add_res.stdout
    assert "Anthropic" in add_res.stdout

    update_res = runner.invoke(
        cli_app,
        ["--db", str(db_path), "update", "3", "screening", "--notes", "Recruiter call"],
    )
    assert update_res.exit_code == 0, update_res.stdout
    assert "screening" in update_res.stdout

    list_res = runner.invoke(cli_app, ["--db", str(db_path), "list"])
    assert list_res.exit_code == 0, list_res.stdout
    assert "Anthropic" in list_res.stdout

    funnel_res = runner.invoke(cli_app, ["--db", str(db_path), "funnel"])
    assert funnel_res.exit_code == 0, funnel_res.stdout
    assert "Interview Rate" in funnel_res.stdout

    mod_help = subprocess.run(
        [sys.executable, "-m", "job_tracker", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert mod_help.returncode == 0
    assert "ingest" in mod_help.stdout
