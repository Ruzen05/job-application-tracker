"""Async SQLite database layer with WAL mode, migrations, and serialized writes."""

from __future__ import annotations

import asyncio
from importlib import resources
from pathlib import Path

import aiosqlite

from job_tracker.models import (
    Application,
    ApplicationEvent,
    ApplicationStatus,
    utc_now_iso,
)


def _row_to_application(row: aiosqlite.Row) -> Application:
    return Application(
        id=int(row["id"]),
        company=str(row["company"]),
        role_title=str(row["role_title"]),
        ats_platform=str(row["ats_platform"]),
        status=ApplicationStatus(str(row["status"])),
        location=str(row["location"]),
        job_url=str(row["job_url"]),
        applied_at=str(row["applied_at"]),
        updated_at=str(row["updated_at"]),
        notes=str(row["notes"]),
    )


def _row_to_event(row: aiosqlite.Row) -> ApplicationEvent:
    return ApplicationEvent(
        id=int(row["id"]),
        application_id=int(row["application_id"]),
        old_status=str(row["old_status"]) if row["old_status"] is not None else None,
        new_status=str(row["new_status"]),
        source=str(row["source"]),
        summary=str(row["summary"]),
        occurred_at=str(row["occurred_at"]),
    )


class Database:
    """Async SQLite repository with WAL mode, foreign keys, and serialized write lock."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path) if str(db_path) != ":memory:" else Path(":memory:")
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    async def connect(self) -> None:
        """Open the SQLite connection, apply pragmas, and run pending migrations."""
        if self._conn is not None:
            return
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._conn.commit()
        await self.run_migrations()

    async def close(self) -> None:
        """Close the SQLite connection."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def __aenter__(self) -> Database:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.close()

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected. Call connect() first.")
        return self._conn

    async def run_migrations(self) -> None:
        """Apply SQL migration scripts recorded in ``schema_migrations``."""
        conn = self._require_conn()
        async with self._write_lock:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL
                );
                """
            )
            await conn.commit()

            cursor = await conn.execute("SELECT version FROM schema_migrations;")
            applied = {str(row["version"]) for row in await cursor.fetchall()}

            migrations_pkg = resources.files("job_tracker").joinpath("migrations")
            sql_files = sorted(
                (item for item in migrations_pkg.iterdir() if item.name.endswith(".sql")),
                key=lambda item: item.name,
            )

            for sql_file in sql_files:
                version = sql_file.name
                if version in applied:
                    continue
                sql_script = sql_file.read_text(encoding="utf-8")
                # executescript commits any pending transaction; run statements sequentially
                # inside a single explicit transaction.
                statements = [stmt.strip() for stmt in sql_script.split(";") if stmt.strip()]
                await conn.execute("BEGIN;")
                try:
                    for stmt in statements:
                        await conn.execute(stmt)
                    await conn.execute(
                        "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?);",
                        (version, utc_now_iso()),
                    )
                    await conn.commit()
                except Exception:
                    await conn.rollback()
                    raise

    async def health_check(self) -> bool:
        """Verify database connectivity."""
        conn = self._require_conn()
        cursor = await conn.execute("SELECT 1;")
        row = await cursor.fetchone()
        return row is not None

    async def create_application(
        self,
        *,
        company: str,
        role_title: str,
        ats_platform: str,
        status: ApplicationStatus,
        location: str = "",
        job_url: str = "",
        applied_at: str | None = None,
        notes: str = "",
        event_source: str = "manual",
        event_summary: str = "",
    ) -> Application:
        """Insert a new application and its initial audit event."""
        conn = self._require_conn()
        now = utc_now_iso()
        applied_ts = applied_at or now

        async with self._write_lock:
            await conn.execute("BEGIN;")
            try:
                cursor = await conn.execute(
                    """
                    INSERT INTO applications (
                        company, role_title, ats_platform, status,
                        location, job_url, applied_at, updated_at, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        company.strip(),
                        role_title.strip(),
                        ats_platform.strip() or "Direct",
                        status.value,
                        location.strip(),
                        job_url.strip(),
                        applied_ts,
                        now,
                        notes.strip(),
                    ),
                )
                app_id = int(cursor.lastrowid)
                await conn.execute(
                    """
                    INSERT INTO application_events (
                        application_id, old_status, new_status, source, summary, occurred_at
                    ) VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (
                        app_id,
                        None,
                        status.value,
                        event_source,
                        event_summary or f"Created at stage '{status.value}'",
                        now,
                    ),
                )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

        created = await self.get_application(app_id)
        assert created is not None
        return created

    async def get_application(self, application_id: int) -> Application | None:
        """Fetch an application by primary key."""
        conn = self._require_conn()
        cursor = await conn.execute(
            "SELECT * FROM applications WHERE id = ?;",
            (application_id,),
        )
        row = await cursor.fetchone()
        return _row_to_application(row) if row is not None else None

    async def find_application_by_company_role(
        self,
        company: str,
        role_title: str,
    ) -> Application | None:
        """Case-insensitive lookup by normalized ``(company, role_title)``."""
        conn = self._require_conn()
        norm_company = " ".join(company.strip().lower().split())
        norm_role = " ".join(role_title.strip().lower().split())

        cursor = await conn.execute(
            """
            SELECT * FROM applications
            WHERE LOWER(TRIM(company)) = ? AND LOWER(TRIM(role_title)) = ?
            ORDER BY updated_at DESC, id DESC
            LIMIT 1;
            """,
            (norm_company, norm_role),
        )
        row = await cursor.fetchone()
        if row is not None:
            return _row_to_application(row)

        # Fallback: match when one role string is a clean substring or placeholder was used
        cursor = await conn.execute(
            "SELECT * FROM applications WHERE LOWER(TRIM(company)) = ? ORDER BY updated_at DESC;",
            (norm_company,),
        )
        rows = await cursor.fetchall()
        for candidate in rows:
            cand_role = " ".join(str(candidate["role_title"]).strip().lower().split())
            if cand_role == norm_role or (
                norm_role == "unspecified role" or cand_role == "unspecified role"
            ):
                return _row_to_application(candidate)
        return None

    async def list_applications(
        self,
        *,
        status: ApplicationStatus | None = None,
        search: str | None = None,
    ) -> list[Application]:
        """List applications filtered optionally by status and substring search."""
        conn = self._require_conn()
        clauses: list[str] = []
        params: list[str] = []

        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        if search and search.strip():
            pattern = f"%{search.strip().lower()}%"
            clauses.append(
                "(LOWER(company) LIKE ? OR LOWER(role_title) LIKE ? "
                "OR LOWER(ats_platform) LIKE ? OR LOWER(notes) LIKE ?)"
            )
            params.extend([pattern, pattern, pattern, pattern])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cursor = await conn.execute(
            f"SELECT * FROM applications {where_sql} ORDER BY updated_at DESC, id DESC;",
            tuple(params),
        )
        rows = await cursor.fetchall()
        return [_row_to_application(row) for row in rows]

    async def update_application(
        self,
        application_id: int,
        *,
        company: str | None = None,
        role_title: str | None = None,
        ats_platform: str | None = None,
        status: ApplicationStatus | None = None,
        location: str | None = None,
        job_url: str | None = None,
        notes: str | None = None,
        event_source: str = "manual",
        event_summary: str = "",
    ) -> Application | None:
        """Update fields on an application and append an event if status changed."""
        existing = await self.get_application(application_id)
        if existing is None:
            return None

        conn = self._require_conn()
        now = utc_now_iso()
        new_company = company.strip() if company is not None else existing.company
        new_role = role_title.strip() if role_title is not None else existing.role_title
        new_ats = ats_platform.strip() if ats_platform is not None else existing.ats_platform
        new_status = status if status is not None else existing.status
        new_location = location.strip() if location is not None else existing.location
        new_url = job_url.strip() if job_url is not None else existing.job_url
        new_notes = notes.strip() if notes is not None else existing.notes

        async with self._write_lock:
            await conn.execute("BEGIN;")
            try:
                await conn.execute(
                    """
                    UPDATE applications
                    SET company = ?, role_title = ?, ats_platform = ?, status = ?,
                        location = ?, job_url = ?, updated_at = ?, notes = ?
                    WHERE id = ?;
                    """,
                    (
                        new_company,
                        new_role,
                        new_ats,
                        new_status.value,
                        new_location,
                        new_url,
                        now,
                        new_notes,
                        application_id,
                    ),
                )
                if new_status != existing.status or event_summary:
                    await conn.execute(
                        """
                        INSERT INTO application_events (
                            application_id, old_status, new_status, source, summary, occurred_at
                        ) VALUES (?, ?, ?, ?, ?, ?);
                        """,
                        (
                            application_id,
                            existing.status.value,
                            new_status.value,
                            event_source,
                            event_summary
                            or (
                                f"Status updated from '{existing.status.value}' "
                                f"to '{new_status.value}'"
                            ),
                            now,
                        ),
                    )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

        return await self.get_application(application_id)

    async def record_event(
        self,
        *,
        application_id: int,
        old_status: str | None,
        new_status: str,
        source: str,
        summary: str,
    ) -> ApplicationEvent:
        """Append an event entry to ``application_events``."""
        conn = self._require_conn()
        now = utc_now_iso()
        async with self._write_lock:
            cursor = await conn.execute(
                """
                INSERT INTO application_events (
                    application_id, old_status, new_status, source, summary, occurred_at
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                (application_id, old_status, new_status, source, summary, now),
            )
            await conn.commit()
            event_id = int(cursor.lastrowid)

        cursor = await conn.execute("SELECT * FROM application_events WHERE id = ?;", (event_id,))
        row = await cursor.fetchone()
        assert row is not None
        return _row_to_event(row)

    async def list_events(self, application_id: int | None = None) -> list[ApplicationEvent]:
        """List audit events for a specific application or all applications."""
        conn = self._require_conn()
        if application_id is not None:
            cursor = await conn.execute(
                "SELECT * FROM application_events WHERE application_id = ? ORDER BY id ASC;",
                (application_id,),
            )
        else:
            cursor = await conn.execute("SELECT * FROM application_events ORDER BY id ASC;")
        rows = await cursor.fetchall()
        return [_row_to_event(row) for row in rows]

    async def is_email_processed(self, email_hash: str, message_id: str = "") -> bool:
        """Return True if an email with matching SHA-256 hash or Message-ID was processed."""
        conn = self._require_conn()
        if message_id.strip():
            cursor = await conn.execute(
                """
                SELECT 1 FROM processed_emails
                WHERE email_hash = ? OR (message_id != '' AND message_id = ?)
                LIMIT 1;
                """,
                (email_hash, message_id.strip()),
            )
        else:
            cursor = await conn.execute(
                "SELECT 1 FROM processed_emails WHERE email_hash = ? LIMIT 1;",
                (email_hash,),
            )
        return (await cursor.fetchone()) is not None

    async def record_processed_email(
        self,
        *,
        email_hash: str,
        message_id: str,
        subject: str,
        detected_status: ApplicationStatus,
    ) -> None:
        """Persist processed email fingerprint for future deduplication."""
        conn = self._require_conn()
        async with self._write_lock:
            await conn.execute(
                """
                INSERT OR IGNORE INTO processed_emails (
                    email_hash, message_id, subject, detected_status, processed_at
                ) VALUES (?, ?, ?, ?, ?);
                """,
                (
                    email_hash,
                    message_id.strip(),
                    subject.strip(),
                    detected_status.value,
                    utc_now_iso(),
                ),
            )
            await conn.commit()

    async def get_status_counts(self) -> dict[str, int]:
        """Return count of applications grouped by current status."""
        conn = self._require_conn()
        counts = {status.value: 0 for status in ApplicationStatus}
        cursor = await conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM applications GROUP BY status;"
        )
        for row in await cursor.fetchall():
            counts[str(row["status"])] = int(row["cnt"])
        return counts

    async def get_stage_reach_counts(self) -> dict[str, int]:
        """Return counts of applications that ever reached screening, interview, or offer."""
        conn = self._require_conn()
        cursor = await conn.execute(
            """
            SELECT a.id, a.status, GROUP_CONCAT(e.new_status, ',') AS event_statuses
            FROM applications a
            LEFT JOIN application_events e ON e.application_id = a.id
            GROUP BY a.id;
            """
        )
        reached = {"screening": 0, "interview": 0, "offer": 0}
        for row in await cursor.fetchall():
            statuses = {str(row["status"])}
            if row["event_statuses"]:
                statuses.update(str(row["event_statuses"]).split(","))
            if statuses & {"screening", "interview", "offer"}:
                reached["screening"] += 1
            if statuses & {"interview", "offer"}:
                reached["interview"] += 1
            if "offer" in statuses:
                reached["offer"] += 1
        return reached
