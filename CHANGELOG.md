# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-08

### Added
- Async SQLite database layer (`aiosqlite`) with WAL mode, foreign keys, `schema_migrations`, serialized write locking, and initial schema (`applications`, `application_events`, `processed_emails`).
- Deterministic ATS email parser supporting `.eml`, `.mbox`, raw text emails, and live IMAP ingestion (`Greenhouse`, `Lever`, `Workday`, `Ashby`, `LinkedIn`, `Direct`), with optional Ollama, OpenAI, and Gemini extraction fallback.
- Pipeline tracker service with SHA-256/`Message-ID` deduplication, case-insensitive `(company, role_title)` matching, monotonic stage progression guard, and conversion funnel metrics.
- Typer + Rich CLI (`ingest`, `fetch-imap`, `list`, `add`, `update`, `funnel`, `serve`) and `python -m job_tracker` entrypoint.
- FastAPI REST API and dark-mode Kanban & Conversion Funnel web dashboard.
- Sample `.eml` dataset (`samples/`) and comprehensive `pytest` test suite.
