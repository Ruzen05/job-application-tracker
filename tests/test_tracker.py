"""Tests for pipeline tracking, deduplication, monotonic stage guard, and funnel math."""

from __future__ import annotations

from pathlib import Path

from job_tracker.db import Database
from job_tracker.models import ApplicationStatus, ATSPlatform, ParsedEmail
from job_tracker.services.email_parser import EmailParser
from job_tracker.services.tracker import JobTrackerService

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"


async def test_ingest_samples_progression_and_deduplication(tmp_path: Path) -> None:
    db_path = tmp_path / "tracker.db"
    async with Database(db_path) as db:
        tracker = JobTrackerService(db, EmailParser())
        first_run = await tracker.ingest_path(SAMPLES_DIR)

        assert first_run.total_messages == 4
        assert first_run.created == 2  # Stripe + Datadog
        assert first_run.updated == 2  # Stripe: applied -> interview -> offer
        assert first_run.deduplicated == 0
        assert first_run.errors == []

        apps = await tracker.list_applications()
        assert len(apps) == 2
        by_company = {app.company: app for app in apps}
        assert by_company["Stripe"].status == ApplicationStatus.OFFER
        assert by_company["Datadog"].status == ApplicationStatus.REJECTED

        stripe_events = await tracker.get_events(by_company["Stripe"].id)
        assert [ev.new_status for ev in stripe_events] == ["applied", "interview", "offer"]

        # Re-ingesting same directory deduplicates every email
        second_run = await tracker.ingest_path(SAMPLES_DIR)
        assert second_run.total_messages == 4
        assert second_run.deduplicated == 4
        assert second_run.created == 0
        assert second_run.updated == 0


async def test_dedup_by_message_id_even_if_hash_differs(tmp_path: Path) -> None:
    db_path = tmp_path / "dedup.db"
    async with Database(db_path) as db:
        tracker = JobTrackerService(db, EmailParser())
        email_a = ParsedEmail(
            email_hash="a" * 64,
            message_id="<shared-id@greenhouse.io>",
            subject="Thank you for applying to Figma",
            company="Figma",
            role_title="Backend Engineer",
            ats_platform=ATSPlatform.GREENHOUSE,
            detected_status=ApplicationStatus.APPLIED,
        )
        email_b = ParsedEmail(
            email_hash="b" * 64,
            message_id="<shared-id@greenhouse.io>",
            subject="Thank you for applying to Figma (forwarded)",
            company="Figma",
            role_title="Backend Engineer",
            ats_platform=ATSPlatform.GREENHOUSE,
            detected_status=ApplicationStatus.APPLIED,
        )
        res1 = await tracker.ingest_parsed_email(email_a)
        res2 = await tracker.ingest_parsed_email(email_b)
        assert res1.action == "created"
        assert res2.action == "deduplicated"
        assert len(await tracker.list_applications()) == 1


async def test_stale_email_downgrade_protection(tmp_path: Path) -> None:
    db_path = tmp_path / "guard.db"
    async with Database(db_path) as db:
        tracker = JobTrackerService(db, EmailParser())

        # Start at interview
        interview_mail = ParsedEmail(
            email_hash="1" * 64,
            message_id="<msg-1@lever.co>",
            subject="Interview Invitation: Platform Engineer at Cloudflare",
            company="Cloudflare",
            role_title="Platform Engineer",
            ats_platform=ATSPlatform.LEVER,
            detected_status=ApplicationStatus.INTERVIEW,
        )
        res1 = await tracker.ingest_parsed_email(interview_mail)
        assert res1.action == "created"
        assert res1.current_status == ApplicationStatus.INTERVIEW

        # Delayed 'applied' confirmation arrives late -> must NOT downgrade
        stale_applied = ParsedEmail(
            email_hash="2" * 64,
            message_id="<msg-2@lever.co>",
            subject="Thank you for applying to Cloudflare",
            company="cloudflare",
            role_title="platform engineer",
            ats_platform=ATSPlatform.LEVER,
            detected_status=ApplicationStatus.APPLIED,
        )
        res2 = await tracker.ingest_parsed_email(stale_applied)
        assert res2.action == "skipped_downgrade"
        assert res2.current_status == ApplicationStatus.INTERVIEW

        # Upgrade to offer succeeds
        offer_mail = ParsedEmail(
            email_hash="3" * 64,
            message_id="<msg-3@lever.co>",
            subject="Offer of Employment: Platform Engineer at Cloudflare",
            company="Cloudflare",
            role_title="Platform Engineer",
            ats_platform=ATSPlatform.LEVER,
            detected_status=ApplicationStatus.OFFER,
        )
        res3 = await tracker.ingest_parsed_email(offer_mail)
        assert res3.action == "updated"
        assert res3.current_status == ApplicationStatus.OFFER

        # Late rejection email must NOT overwrite an offer
        late_rejection = ParsedEmail(
            email_hash="4" * 64,
            message_id="<msg-4@lever.co>",
            subject="Application update",
            company="Cloudflare",
            role_title="Platform Engineer",
            ats_platform=ATSPlatform.LEVER,
            detected_status=ApplicationStatus.REJECTED,
        )
        res4 = await tracker.ingest_parsed_email(late_rejection)
        assert res4.action == "skipped_downgrade"
        app = await tracker.get_application(res1.application_id or 1)
        assert app is not None
        assert app.status == ApplicationStatus.OFFER


async def test_conversion_funnel_math_with_rejected_after_interview(tmp_path: Path) -> None:
    db_path = tmp_path / "funnel.db"
    async with Database(db_path) as db:
        tracker = JobTrackerService(db, EmailParser())

        # App 1: applied -> offer
        await tracker.ingest_parsed_email(
            ParsedEmail(
                email_hash="a1" * 32,
                company="Stripe",
                role_title="Backend",
                detected_status=ApplicationStatus.APPLIED,
            )
        )
        await tracker.ingest_parsed_email(
            ParsedEmail(
                email_hash="a2" * 32,
                company="Stripe",
                role_title="Backend",
                detected_status=ApplicationStatus.OFFER,
            )
        )

        # App 2: applied -> interview -> rejected (still counts as having reached interview!)
        await tracker.ingest_parsed_email(
            ParsedEmail(
                email_hash="b1" * 32,
                company="Datadog",
                role_title="SRE",
                detected_status=ApplicationStatus.APPLIED,
            )
        )
        await tracker.ingest_parsed_email(
            ParsedEmail(
                email_hash="b2" * 32,
                company="Datadog",
                role_title="SRE",
                detected_status=ApplicationStatus.INTERVIEW,
            )
        )
        await tracker.ingest_parsed_email(
            ParsedEmail(
                email_hash="b3" * 32,
                company="Datadog",
                role_title="SRE",
                detected_status=ApplicationStatus.REJECTED,
            )
        )

        # App 3: screening only
        await tracker.ingest_parsed_email(
            ParsedEmail(
                email_hash="c1" * 32,
                company="Vercel",
                role_title="DX",
                detected_status=ApplicationStatus.SCREENING,
            )
        )

        # App 4: applied only
        await tracker.ingest_parsed_email(
            ParsedEmail(
                email_hash="d1" * 32,
                company="Linear",
                role_title="Product",
                detected_status=ApplicationStatus.APPLIED,
            )
        )

        funnel = await tracker.get_funnel_metrics()
        assert funnel.total == 4
        assert funnel.active_count == 2  # Vercel (screening) + Linear (applied)
        assert funnel.reached_screening == 3  # Stripe (offer) + Datadog (interview) + Vercel
        assert funnel.reached_interview == 2  # Stripe (offer) + Datadog (interview->rejected)
        assert funnel.reached_offer == 1  # Stripe
        assert funnel.interview_rate == 0.5
        assert funnel.offer_rate == 0.25
        assert funnel.by_status["offer"] == 1
        assert funnel.by_status["rejected"] == 1
        assert funnel.by_status["screening"] == 1
        assert funnel.by_status["applied"] == 1
