# Contributing to Job Application Tracker

Thank you for your interest in contributing!

## Development Setup

1. Ensure [uv](https://docs.astral.sh/uv/) is installed.
2. Clone the repository and sync dependencies:
   ```bash
   uv sync --python 3.12
   ```
3. Copy `.env.example` to `.env` if testing IMAP or LLM fallback locally.

## Code Quality & Testing

Run formatting, linting, and tests before opening a pull request:

```bash
uv run ruff format .
uv run ruff check .
uv run ruff format --check .
uv run pytest -v
```

## Guidelines

- Keep database schema changes additive via numbered SQL files in `src/job_tracker/migrations/`.
- Add unit tests in `tests/` for any new ATS patterns, stage-transition rules, CLI commands, or API endpoints.
- Ensure all async tests run cleanly without real network or IMAP calls (use `httpx.MockTransport` and temp SQLite databases).
