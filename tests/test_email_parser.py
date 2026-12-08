"""Tests for email parsing, ATS detection, .mbox/IMAP, and mocked LLM fallback."""

from __future__ import annotations

import email.message
import json
import mailbox
from pathlib import Path

import httpx
import pytest

from job_tracker.config import Settings
from job_tracker.models import ApplicationStatus, ATSPlatform
from job_tracker.services.email_parser import EmailParser

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"


@pytest.mark.parametrize(
    ("filename", "expected_company", "expected_role", "expected_ats", "expected_status"),
    [
        (
            "01_applied_greenhouse.eml",
            "Stripe",
            "Senior Backend Engineer",
            ATSPlatform.GREENHOUSE,
            ApplicationStatus.APPLIED,
        ),
        (
            "02_interview_invite.eml",
            "Stripe",
            "Senior Backend Engineer",
            ATSPlatform.GREENHOUSE,
            ApplicationStatus.INTERVIEW,
        ),
        (
            "03_offer_letter.eml",
            "Stripe",
            "Senior Backend Engineer",
            ATSPlatform.DIRECT,
            ApplicationStatus.OFFER,
        ),
        (
            "04_rejection_update.eml",
            "Datadog",
            "Staff Platform Engineer",
            ATSPlatform.WORKDAY,
            ApplicationStatus.REJECTED,
        ),
    ],
)
async def test_parse_sample_eml_files(
    filename: str,
    expected_company: str,
    expected_role: str,
    expected_ats: ATSPlatform,
    expected_status: ApplicationStatus,
) -> None:
    parser = EmailParser(Settings(llm_provider="none"))
    results = await parser.parse_file(SAMPLES_DIR / filename)
    assert len(results) == 1
    parsed = results[0]
    assert parsed.company == expected_company
    assert parsed.role_title == expected_role
    assert parsed.ats_platform == expected_ats
    assert parsed.detected_status == expected_status
    assert len(parsed.email_hash) == 64


@pytest.mark.parametrize(
    ("sender", "body", "expected_ats"),
    [
        ("Jobs <no-reply@greenhouse.io>", "View on boards.greenhouse.io", ATSPlatform.GREENHOUSE),
        ("Hiring <no-reply@hire.lever.co>", "https://jobs.lever.co/acme/123", ATSPlatform.LEVER),
        ("Acme <acme@myworkdayjobs.com>", "Workday Candidate Home", ATSPlatform.WORKDAY),
        ("Acme <noreply@ashbyhq.com>", "https://jobs.ashbyhq.com/acme/role", ATSPlatform.ASHBY),
        (
            "LinkedIn <jobs-noreply@linkedin.com>",
            "Your application was sent via LinkedIn",
            ATSPlatform.LINKEDIN,
        ),
        ("Recruiting <talent@acme.io>", "Direct outreach from our team", ATSPlatform.DIRECT),
    ],
)
def test_ats_platform_detection(sender: str, body: str, expected_ats: ATSPlatform) -> None:
    raw = (
        f"From: {sender}\r\n"
        "Subject: Thank you for applying to Acme for Software Engineer\r\n"
        "\r\n"
        f"{body}\r\n"
    ).encode()
    parser = EmailParser(Settings(llm_provider="none"))
    parsed = parser.parse_bytes(raw)
    assert parsed.ats_platform == expected_ats


async def test_parse_mbox_and_html_email(tmp_path: Path) -> None:
    mbox_path = tmp_path / "archive.mbox"
    box = mailbox.mbox(str(mbox_path))
    try:
        msg1 = email.message.EmailMessage()
        msg1["From"] = "Notion Talent <no-reply@ashbyhq.com>"
        msg1["Subject"] = "Phone Screen: Product Engineer at Notion"
        msg1["Message-ID"] = "<notion-screen-1@ashbyhq.com>"
        msg1.set_content(
            "<p>We would love to schedule a <b>recruiter screen</b> for Product Engineer.</p>",
            subtype="html",
        )
        box.add(msg1)

        msg2 = email.message.EmailMessage()
        msg2["From"] = "Vercel Recruiting <no-reply@lever.co>"
        msg2["Subject"] = "Thank you for applying to Vercel for Platform Engineer"
        msg2["Message-ID"] = "<vercel-apply-2@lever.co>"
        msg2.set_content("Thanks for applying to the Platform Engineer position at Vercel.")
        box.add(msg2)
        box.flush()
    finally:
        box.close()

    parser = EmailParser(Settings(llm_provider="none"))
    parsed_list = await parser.parse_file(mbox_path)
    assert len(parsed_list) == 2
    assert parsed_list[0].company == "Notion"
    assert parsed_list[0].ats_platform == ATSPlatform.ASHBY
    assert parsed_list[0].detected_status == ApplicationStatus.SCREENING
    assert parsed_list[1].company == "Vercel"
    assert parsed_list[1].ats_platform == ATSPlatform.LEVER
    assert parsed_list[1].detected_status == ApplicationStatus.APPLIED


async def test_llm_fallback_ollama_with_mock_transport() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/api/chat")
        return httpx.Response(
            200,
            json={
                "message": {
                    "content": json.dumps(
                        {
                            "company": "Anthropic",
                            "role_title": "Research Engineer",
                            "ats_platform": "Ashby",
                            "status": "interview",
                            "location": "San Francisco, CA",
                            "job_url": "https://jobs.ashbyhq.com/anthropic/123",
                        }
                    )
                }
            },
        )

    transport = httpx.MockTransport(handler)
    settings = Settings(llm_provider="ollama", llm_model="llama3.2")
    parser = EmailParser(settings, transport=transport)

    ambiguous_raw = (
        b"From: recruiting@example.com\r\n"
        b"Subject: Following up on our conversation\r\n"
        b"\r\n"
        b"Hi, let us pick a time next week to chat with the engineering panel."
    )
    parsed = await parser.parse_bytes_async(ambiguous_raw)
    assert parsed.used_llm_fallback is True
    assert parsed.company == "Anthropic"
    assert parsed.role_title == "Research Engineer"
    assert parsed.ats_platform == ATSPlatform.ASHBY
    assert parsed.detected_status == ApplicationStatus.INTERVIEW
    assert parsed.location == "San Francisco, CA"


async def test_llm_fallback_gemini_and_error_resilience() -> None:
    def gemini_handler(request: httpx.Request) -> httpx.Response:
        assert "generateContent" in str(request.url)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "company": "Linear",
                                            "role_title": "Founding Infrastructure Engineer",
                                            "ats_platform": "Direct",
                                            "status": "offer",
                                            "location": "Remote",
                                            "job_url": "",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    parser = EmailParser(
        Settings(llm_provider="gemini", llm_model="gemini-2.0-flash", llm_api_key="test-key"),
        transport=httpx.MockTransport(gemini_handler),
    )
    parsed = await parser.parse_bytes_async(b"Quick note\nPlease review the attached details.")
    assert parsed.used_llm_fallback is True
    assert parsed.company == "Linear"
    assert parsed.detected_status == ApplicationStatus.OFFER

    # Verify HTTP failure gracefully returns deterministic baseline
    failing_parser = EmailParser(
        Settings(llm_provider="openai", llm_api_key="bad"),
        transport=httpx.MockTransport(lambda req: httpx.Response(500)),
    )
    fallback_safe = await failing_parser.parse_bytes_async(
        b"Subject: Quick update\nBody without clear entity"
    )
    assert fallback_safe.used_llm_fallback is False
    assert fallback_safe.company == "Unknown Company"


async def test_fetch_imap_with_mocked_client(monkeypatch: pytest.MonkeyPatch) -> None:
    sample_bytes = (SAMPLES_DIR / "01_applied_greenhouse.eml").read_bytes()

    class FakeIMAP:
        def __init__(self, host: str, port: int) -> None:
            self.host = host
            self.port = port

        def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
            return "OK", [b"Logged in"]

        def select(self, folder: str, readonly: bool = True) -> tuple[str, list[bytes]]:
            return "OK", [b"1"]

        def search(self, charset: object, criteria: str) -> tuple[str, list[bytes]]:
            return "OK", [b"1"]

        def fetch(self, msg_id: bytes, spec: str) -> tuple[str, list[tuple[bytes, bytes]]]:
            return "OK", [(b"1 (RFC822)", sample_bytes)]

        def logout(self) -> tuple[str, list[bytes]]:
            return "BYE", []

    monkeypatch.setattr("job_tracker.services.email_parser.imaplib.IMAP4_SSL", FakeIMAP)
    settings = Settings(
        imap_host="imap.example.com",
        imap_port=993,
        imap_user="alex@example.com",
        imap_password="secret",
        llm_provider="none",
    )
    parser = EmailParser(settings)
    results = await parser.fetch_imap(limit=10)
    assert len(results) == 1
    assert results[0].company == "Stripe"
    assert results[0].detected_status == ApplicationStatus.APPLIED
