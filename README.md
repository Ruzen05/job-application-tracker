# Job Application Tracker

[![CI](https://img.shields.io/badge/CI-GitHub%20Actions-2088FF?logo=github-actions&logoColor=white)](.github/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](src/job_tracker/web.py)
[![Ruff](https://img.shields.io/badge/code%20style-ruff-D7FF64?logo=ruff&logoColor=black)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

An async SQLite-backed job application pipeline tracker with deterministic ATS email parsing, live IMAP ingestion, monotonic stage-progression guards, a Rich/Typer CLI, and a dark-mode FastAPI Kanban & Conversion Funnel dashboard.

---

## Architecture

```mermaid
flowchart LR
    A["Email Sources<br/>(.eml / .mbox / .txt / Live IMAP)"] --> B["ATS Email Parser<br/>(Deterministic Rules + Optional LLM Fallback)"]
    B --> C["SHA-256 & Message-ID<br/>Deduplication"]
    C --> D["Monotonic Stage Guard<br/>(applied → screening → interview → offer | rejected)"]
    D --> E[("Async SQLite (WAL)<br/>applications · events · processed_emails")]
    E --> F["Typer + Rich CLI"]
    E --> G["FastAPI REST API &<br/>Dark-Mode Kanban & Funnel UI"]
```

## Key Features

- **Async SQLite Storage (`aiosqlite`)**: WAL mode, `foreign_keys=ON`, `schema_migrations` tracking, serialized async write lock, and full audit history in `application_events`.
- **ATS & Email Classification**: Parses `.eml`, `.mbox`, raw text emails, and live IMAP mailboxes (`asyncio.to_thread` over `imaplib`). Detects `Greenhouse`, `Lever`, `Workday`, `Ashby`, `LinkedIn`, and `Direct` emails and classifies `applied`, `screening`, `interview`, `offer`, and `rejected`.
- **Optional LLM Fallback**: Supports `Ollama`, `OpenAI`, or `Gemini` via `httpx` when deterministic extraction has low confidence or missing fields.
- **Monotonic Stage Guard**: Automatically upgrades `applied -> screening -> interview -> offer` (and allows `rejected` from any pre-offer stage) while preventing stale confirmation emails from downgrading `interview`, `offer`, or `rejected` statuses.
- **CLI & Web Dashboard**: Manage applications from the terminal with `job-tracker` (or `python -m job_tracker`) or explore the dark-mode Kanban board and conversion funnel at `http://127.0.0.1:8000`.

---

## Quickstart & Sample Walkthrough

Install dependencies with [uv](https://docs.astral.sh/uv/):

```bash
uv sync --python 3.12
```

Ingest the 4 realistic sample `.eml` files in `samples/` and inspect your funnel:

```bash
# 1. Ingest all sample emails (Stripe: applied -> interview -> offer; Datadog: rejected)
uv run job-tracker ingest samples/

# 2. View tracked applications
uv run job-tracker list

# 3. View conversion funnel metrics
uv run job-tracker funnel

# 4. Launch the dark-mode FastAPI Kanban & Funnel Dashboard
uv run job-tracker serve
```

Then open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser.

---

## CLI Reference

You can invoke the CLI via `uv run job-tracker` or `uv run python -m job_tracker`:

| Command | Description | Example |
| --- | --- | --- |
| `ingest <path_or_dir>` | Parse and ingest `.eml`, `.mbox`, or `.txt` files | `uv run job-tracker ingest samples/` |
| `fetch-imap` | Fetch matching emails from an IMAP inbox | `uv run job-tracker fetch-imap --folder INBOX --query UNSEEN --limit 25` |
| `list` | List applications (`--status`, `--search` filters) | `uv run job-tracker list --status interview` |
| `add` | Manually add an application | `uv run job-tracker add --company Anthropic --role "Systems Engineer" --ats Greenhouse` |
| `update <id> <status>` | Update status (`--force` allows downgrades) | `uv run job-tracker update 1 interview --notes "Tech screen passed"` |
| `funnel` | Display conversion funnel counts & rates | `uv run job-tracker funnel` |
| `serve` | Start the FastAPI web dashboard | `uv run job-tracker serve --host 127.0.0.1 --port 8000` |

Pass `--db path/to/tracker.db` or set `JOB_TRACKER_DB_PATH` to target a custom SQLite database.

---

## Web UI & REST API

| Endpoint | Method | Description |
| --- | --- | --- |
| `/` | `GET` | Dark-mode Kanban Pipeline & Conversion Funnel Dashboard |
| `/api/applications` | `GET` | List applications (supports `?status=` and `?search=`) |
| `/api/applications` | `POST` | Create a new job application |
| `/api/applications/{id}` | `PATCH` | Update application fields or stage |
| `/api/applications/{id}/events` | `GET` | Retrieve stage-transition audit trail for an application |
| `/api/ingest` | `POST` | Parse & ingest `{"raw_email": "..."}` or `{"path": "..."}` |
| `/api/funnel` | `GET` | Return funnel counts, `interview_rate`, and `offer_rate` |
| `/health` | `GET` | Health and SQLite connectivity check |

---

## Configuration

Copy `.env.example` to `.env` to configure IMAP and optional LLM extraction fallback:

```env
JOB_TRACKER_DB_PATH=data/job_tracker.db
JOB_TRACKER_IMAP_HOST=imap.gmail.com
JOB_TRACKER_IMAP_PORT=993
JOB_TRACKER_IMAP_USER=you@example.com
JOB_TRACKER_IMAP_PASSWORD=your-app-password
JOB_TRACKER_LLM_PROVIDER=none   # none | ollama | openai | gemini
JOB_TRACKER_LLM_MODEL=llama3.2
```

---

## Docker

Build and run the dashboard container:

```bash
docker build -t job-application-tracker .
docker run -p 8000:8000 -v "$(pwd)/data:/data" job-application-tracker
```

---

## Development & CI

```bash
uv run ruff format .
uv run ruff check .
uv run ruff format --check .
uv run pytest -v
```

GitHub Actions (`.github/workflows/ci.yml`) validates Ruff linting, formatting, and the full `pytest` suite across Python `3.11` and `3.12`.

---

## License

MIT License © 2026 [Ruzen05](LICENSE)
