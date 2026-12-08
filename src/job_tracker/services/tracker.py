"""Core pipeline tracking service: deduplication, stage guards, and funnel analytics."""

from __future__ import annotations

from pathlib import Path

from job_tracker.db import Database
from job_tracker.models import (
    Application,
    ApplicationCreate,
    ApplicationEvent,
    ApplicationStatus,
    ApplicationUpdate,
    ATSPlatform,
    FunnelMetrics,
    IngestItemResult,
    IngestSummary,
    ParsedEmail,
    can_transition,
)
from job_tracker.services.email_parser import EmailParser

SUPPORTED_EXTENSIONS = {".eml", ".mbox", ".txt"}


class JobTrackerService:
    """Orchestrates email ingestion, stage transitions, CRUD, and funnel calculations."""

    def __init__(self, db: Database, parser: EmailParser | None = None) -> None:
        self.db = db
        self.parser = parser or EmailParser()

    async def ingest_path(self, path: Path) -> IngestSummary:
        """Ingest a single email file or recursively ingest all supported files in a directory."""
        if not path.exists():
            raise FileNotFoundError(f"Path does not exist: {path}")

        files = (
            [path]
            if path.is_file()
            else sorted(
                p
                for p in path.rglob("*")
                if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS
            )
        )

        summary = IngestSummary()
        for file_path in files:
            try:
                parsed_items = await self.parser.parse_file(file_path)
            except Exception as exc:
                summary.errors.append(f"{file_path.name}: {exc}")
                continue

            for parsed in parsed_items:
                result = await self.ingest_parsed_email(parsed, source=f"file:{file_path.name}")
                self._tally_result(summary, result)
        return summary

    async def ingest_raw_email(
        self,
        raw_content: str | bytes,
        *,
        source_name: str = "api_ingest",
    ) -> IngestSummary:
        """Parse and ingest raw RFC-822 or plain-text email content."""
        raw_bytes = raw_content.encode("utf-8") if isinstance(raw_content, str) else raw_content
        parsed = await self.parser.parse_bytes_async(raw_bytes, source_name=source_name)
        result = await self.ingest_parsed_email(parsed, source=source_name)
        summary = IngestSummary()
        self._tally_result(summary, result)
        return summary

    async def fetch_imap(
        self,
        *,
        folder: str | None = None,
        search_criteria: str = "UNSEEN",
        limit: int = 50,
    ) -> IngestSummary:
        """Fetch messages via IMAP and ingest them through the tracker pipeline."""
        parsed_items = await self.parser.fetch_imap(
            folder=folder,
            search_criteria=search_criteria,
            limit=limit,
        )
        summary = IngestSummary()
        for parsed in parsed_items:
            result = await self.ingest_parsed_email(parsed, source="imap")
            self._tally_result(summary, result)
        return summary

    async def ingest_parsed_email(
        self,
        parsed: ParsedEmail,
        *,
        source: str = "email",
    ) -> IngestItemResult:
        """Apply deduplication, matching, and monotonic stage guards for one parsed email."""
        if await self.db.is_email_processed(parsed.email_hash, parsed.message_id):
            return IngestItemResult(
                email_hash=parsed.email_hash,
                message_id=parsed.message_id,
                subject=parsed.subject,
                company=parsed.company,
                role_title=parsed.role_title,
                ats_platform=parsed.ats_platform.value,
                detected_status=parsed.detected_status,
                action="deduplicated",
                used_llm_fallback=parsed.used_llm_fallback,
            )

        existing = await self.db.find_application_by_company_role(
            parsed.company,
            parsed.role_title,
        )

        if existing is None:
            created = await self.db.create_application(
                company=parsed.company,
                role_title=parsed.role_title,
                ats_platform=parsed.ats_platform.value,
                status=parsed.detected_status,
                location=parsed.location,
                job_url=parsed.job_url,
                event_source=source,
                event_summary=parsed.subject or parsed.summary,
            )
            await self.db.record_processed_email(
                email_hash=parsed.email_hash,
                message_id=parsed.message_id,
                subject=parsed.subject,
                detected_status=parsed.detected_status,
            )
            return IngestItemResult(
                email_hash=parsed.email_hash,
                message_id=parsed.message_id,
                subject=parsed.subject,
                application_id=created.id,
                company=created.company,
                role_title=created.role_title,
                ats_platform=created.ats_platform,
                detected_status=parsed.detected_status,
                action="created",
                previous_status=None,
                current_status=created.status,
                used_llm_fallback=parsed.used_llm_fallback,
            )

        # Existing application found: enforce monotonic stage progression
        prev_status = existing.status
        target_status = parsed.detected_status
        role_override = (
            parsed.role_title
            if existing.role_title == "Unspecified Role" and parsed.role_title != "Unspecified Role"
            else None
        )
        ats_override = (
            parsed.ats_platform.value
            if existing.ats_platform == ATSPlatform.DIRECT.value
            and parsed.ats_platform != ATSPlatform.DIRECT
            else None
        )
        location_override = parsed.location if not existing.location and parsed.location else None
        url_override = parsed.job_url if not existing.job_url and parsed.job_url else None

        if can_transition(prev_status, target_status):
            updated = await self.db.update_application(
                existing.id,
                role_title=role_override,
                ats_platform=ats_override,
                status=target_status,
                location=location_override,
                job_url=url_override,
                event_source=source,
                event_summary=parsed.subject or parsed.summary,
            )
            await self.db.record_processed_email(
                email_hash=parsed.email_hash,
                message_id=parsed.message_id,
                subject=parsed.subject,
                detected_status=target_status,
            )
            assert updated is not None
            return IngestItemResult(
                email_hash=parsed.email_hash,
                message_id=parsed.message_id,
                subject=parsed.subject,
                application_id=updated.id,
                company=updated.company,
                role_title=updated.role_title,
                ats_platform=updated.ats_platform,
                detected_status=target_status,
                action="updated",
                previous_status=prev_status,
                current_status=updated.status,
                used_llm_fallback=parsed.used_llm_fallback,
            )

        # Stale or same-stage email: preserve current status, enrich missing metadata if any
        if any([role_override, ats_override, location_override, url_override]):
            await self.db.update_application(
                existing.id,
                role_title=role_override,
                ats_platform=ats_override,
                location=location_override,
                job_url=url_override,
                event_source=source,
                event_summary="",
            )

        await self.db.record_event(
            application_id=existing.id,
            old_status=prev_status.value,
            new_status=prev_status.value,
            source=source,
            summary=(
                f"Ignored stale/non-advancing '{target_status.value}' email: "
                f"{parsed.subject or parsed.summary}"
            ),
        )
        await self.db.record_processed_email(
            email_hash=parsed.email_hash,
            message_id=parsed.message_id,
            subject=parsed.subject,
            detected_status=target_status,
        )
        return IngestItemResult(
            email_hash=parsed.email_hash,
            message_id=parsed.message_id,
            subject=parsed.subject,
            application_id=existing.id,
            company=existing.company,
            role_title=existing.role_title,
            ats_platform=existing.ats_platform,
            detected_status=target_status,
            action="skipped_downgrade",
            previous_status=prev_status,
            current_status=prev_status,
            used_llm_fallback=parsed.used_llm_fallback,
        )

    @staticmethod
    def _tally_result(summary: IngestSummary, item: IngestItemResult) -> None:
        summary.total_messages += 1
        summary.items.append(item)
        if item.action == "created":
            summary.created += 1
        elif item.action == "updated":
            summary.updated += 1
        elif item.action == "deduplicated":
            summary.deduplicated += 1
        elif item.action == "skipped_downgrade":
            summary.skipped_downgrade += 1

    async def create_application(self, payload: ApplicationCreate) -> Application:
        """Create an application from user/API input."""
        return await self.db.create_application(
            company=payload.company,
            role_title=payload.role_title,
            ats_platform=payload.ats_platform.value,
            status=payload.status,
            location=payload.location,
            job_url=payload.job_url,
            applied_at=payload.applied_at,
            notes=payload.notes,
            event_source="manual",
            event_summary=f"Application added at '{payload.status.value}'",
        )

    async def update_application(
        self,
        application_id: int,
        payload: ApplicationUpdate,
    ) -> Application | None:
        """Update an application, enforcing stage guard unless ``allow_downgrade=True``."""
        existing = await self.db.get_application(application_id)
        if existing is None:
            return None

        if (
            payload.status is not None
            and payload.status != existing.status
            and not can_transition(
                existing.status,
                payload.status,
                allow_downgrade=payload.allow_downgrade,
            )
        ):
            raise ValueError(
                f"Cannot transition from '{existing.status.value}' to "
                f"'{payload.status.value}' without allow_downgrade=True."
            )

        return await self.db.update_application(
            application_id,
            company=payload.company,
            role_title=payload.role_title,
            ats_platform=payload.ats_platform.value if payload.ats_platform else None,
            status=payload.status,
            location=payload.location,
            job_url=payload.job_url,
            notes=payload.notes,
            event_source="manual",
        )

    async def list_applications(
        self,
        *,
        status: ApplicationStatus | None = None,
        search: str | None = None,
    ) -> list[Application]:
        """List applications with optional filtering."""
        return await self.db.list_applications(status=status, search=search)

    async def get_application(self, application_id: int) -> Application | None:
        """Fetch a single application."""
        return await self.db.get_application(application_id)

    async def get_events(self, application_id: int) -> list[ApplicationEvent]:
        """Fetch audit timeline events for an application."""
        return await self.db.list_events(application_id)

    async def get_funnel_metrics(self) -> FunnelMetrics:
        """Compute conversion funnel counts and interview/offer conversion rates."""
        by_status = await self.db.get_status_counts()
        reached = await self.db.get_stage_reach_counts()
        total = sum(by_status.values())
        active_count = (
            by_status[ApplicationStatus.APPLIED.value]
            + by_status[ApplicationStatus.SCREENING.value]
            + by_status[ApplicationStatus.INTERVIEW.value]
        )
        interview_rate = round(reached["interview"] / total, 4) if total else 0.0
        offer_rate = round(reached["offer"] / total, 4) if total else 0.0

        return FunnelMetrics(
            total=total,
            active_count=active_count,
            by_status=by_status,
            reached_screening=reached["screening"],
            reached_interview=reached["interview"],
            reached_offer=reached["offer"],
            interview_rate=interview_rate,
            offer_rate=offer_rate,
        )
