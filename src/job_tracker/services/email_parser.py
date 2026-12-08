"""Email parser supporting .eml, .mbox, raw text, live IMAP, ATS detection, and LLM fallback."""

from __future__ import annotations

import asyncio
import contextlib
import email
import email.policy
import hashlib
import html
import imaplib
import json
import mailbox
import re
from email.message import EmailMessage, Message
from email.utils import parseaddr
from pathlib import Path
from typing import Any

import httpx

from job_tracker.config import Settings
from job_tracker.models import ApplicationStatus, ATSPlatform, ParsedEmail

GENERIC_SENDER_DOMAINS = {
    "greenhouse.io",
    "greenhouse-mail.io",
    "lever.co",
    "myworkdayjobs.com",
    "myworkday.com",
    "workday.com",
    "ashbyhq.com",
    "linkedin.com",
    "gmail.com",
    "yahoo.com",
    "outlook.com",
    "hotmail.com",
    "icloud.com",
    "noreply.com",
}

REJECTION_PHRASES = (
    "unfortunately",
    "not moving forward",
    "not be moving forward",
    "will not be proceeding",
    "decided to move forward with other candidates",
    "moving forward with other applicants",
    "not selected",
    "no longer under consideration",
    "regret to inform",
    "unable to offer",
    "position has been filled",
    "application was unsuccessful",
    "not a match at this time",
)

OFFER_PHRASES = (
    "pleased to offer",
    "delighted to offer",
    "extend an offer",
    "offer of employment",
    "formal offer",
    "official offer",
    "offer letter",
    "job offer",
    "compensation package",
    "welcome to the team",
)

INTERVIEW_PHRASES = (
    "interview invitation",
    "invite you to interview",
    "invitation to interview",
    "schedule an interview",
    "schedule your interview",
    "technical interview",
    "onsite interview",
    "virtual onsite",
    "panel interview",
    "hiring manager interview",
    "final round",
    "interview with",
    "book your interview",
    "next stage: interview",
)

SCREENING_PHRASES = (
    "phone screen",
    "recruiter screen",
    "initial screen",
    "introductory call",
    "intro call",
    "chat with our recruiter",
    "online assessment",
    "coding assessment",
    "coding challenge",
    "take-home assignment",
    "hackerrank",
    "codesignal",
    "codility",
)

APPLIED_PHRASES = (
    "thank you for applying",
    "thanks for applying",
    "received your application",
    "application received",
    "application confirmation",
    "application submitted",
    "we have received your resume",
    "your application to",
    "your application for",
)

URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)
STRIP_ROLE_SUFFIX_RE = re.compile(r"\s+(?:position|role|opening)$", re.IGNORECASE)
SENDER_NOISE_RE = re.compile(
    r"\b(?:recruiting|talent|careers|hiring|hr|team|jobs|notifications|no-?reply)\b",
    re.IGNORECASE,
)


def _strip_html(raw_html: str) -> str:
    cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.S | re.I)
    cleaned = re.sub(r"<br\s*/?>", "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"</p>|</div>|</li>", "\n", cleaned, flags=re.I)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    return re.sub(r"[ \t]+", " ", cleaned).strip()


def _extract_body(msg: Message) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            disposition = (part.get("Content-Disposition") or "").lower()
            if "attachment" in disposition:
                continue
            ctype = part.get_content_type()
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                plain_parts.append(text)
            elif ctype == "text/html":
                html_parts.append(_strip_html(text))
    else:
        payload = msg.get_payload(decode=True)
        if isinstance(payload, bytes):
            charset = msg.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
        else:
            text = str(msg.get_payload() or "")
        if msg.get_content_type() == "text/html":
            html_parts.append(_strip_html(text))
        else:
            plain_parts.append(text)

    body = "\n".join(plain_parts).strip()
    if not body and html_parts:
        body = "\n".join(html_parts).strip()
    return body


def _clean_entity(value: str) -> str:
    cleaned = re.sub(r"\s+", " ", value).strip(" \t\r\n-:\u2013\u2014|\"'.,!()[]")
    return cleaned


def _clean_role(value: str) -> str:
    cleaned = _clean_entity(value)
    cleaned = STRIP_ROLE_SUFFIX_RE.sub("", cleaned).strip()
    return cleaned


def _extract_json_object(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*|\s*```$", "", stripped, flags=re.S).strip()
    try:
        parsed = json.loads(stripped)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", stripped, flags=re.S)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None


class EmailParser:
    """Deterministic + optional LLM-assisted email parser for job applications."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or Settings.from_env()
        self._transport = transport
        self._http_client = http_client

    @staticmethod
    def compute_hash(raw_bytes: bytes) -> str:
        """Return SHA-256 hex digest of normalized email content."""
        normalized = raw_bytes.replace(b"\r\n", b"\n").strip()
        return hashlib.sha256(normalized).hexdigest()

    @staticmethod
    def detect_ats(headers_text: str, body: str) -> ATSPlatform:
        """Detect the ATS platform from headers, sender domains, and URLs."""
        haystack = f"{headers_text}\n{body}".lower()
        if (
            "greenhouse.io" in haystack
            or "greenhouse-mail.io" in haystack
            or "greenhouse" in haystack
        ):
            return ATSPlatform.GREENHOUSE
        if "lever.co" in haystack or "hire.lever" in haystack:
            return ATSPlatform.LEVER
        if "myworkdayjobs.com" in haystack or "myworkday.com" in haystack or "workday" in haystack:
            return ATSPlatform.WORKDAY
        if "ashbyhq.com" in haystack or "ashby" in haystack:
            return ATSPlatform.ASHBY
        if "linkedin.com" in haystack or "jobs-noreply@linkedin" in haystack:
            return ATSPlatform.LINKEDIN
        return ATSPlatform.DIRECT

    @staticmethod
    def classify_status(subject: str, body: str) -> tuple[ApplicationStatus, float]:
        """Classify application lifecycle stage with confidence score."""
        text = f"{subject}\n{body}".lower()

        if any(phrase in text for phrase in REJECTION_PHRASES):
            return ApplicationStatus.REJECTED, 0.95
        if any(phrase in text for phrase in OFFER_PHRASES):
            return ApplicationStatus.OFFER, 0.95
        if any(phrase in text for phrase in INTERVIEW_PHRASES):
            return ApplicationStatus.INTERVIEW, 0.9
        if any(phrase in text for phrase in SCREENING_PHRASES):
            return ApplicationStatus.SCREENING, 0.88
        if any(phrase in text for phrase in APPLIED_PHRASES):
            return ApplicationStatus.APPLIED, 0.9
        if "offer" in subject.lower():
            return ApplicationStatus.OFFER, 0.8
        if "interview" in subject.lower():
            return ApplicationStatus.INTERVIEW, 0.8
        if "screen" in subject.lower() or "assessment" in subject.lower():
            return ApplicationStatus.SCREENING, 0.78
        return ApplicationStatus.APPLIED, 0.5

    @staticmethod
    def extract_company_and_role(
        subject: str,
        body: str,
        sender: str,
    ) -> tuple[str, str, float]:
        """Extract ``(company, role_title, confidence)`` using deterministic patterns."""
        company = ""
        role = ""

        # Explicit labeled lines in body
        comp_label = re.search(r"(?im)^company\s*:\s*(.+)$", body)
        if comp_label:
            company = _clean_entity(comp_label.group(1))
        role_label = re.search(r"(?im)^(?:role|position|job\s*title)\s*:\s*(.+)$", body)
        if role_label:
            role = _clean_role(role_label.group(1))

        # Subject patterns
        subject_patterns = [
            re.compile(
                r"(?:Offer(?:\s+of\s+Employment)?|Employment\s+Offer)\s*[:\-\u2013]\s*"
                r"(?P<role>.+?)\s+(?:at|@|-|\u2013)\s+(?P<company>.+)$",
                re.I,
            ),
            re.compile(
                r"(?:Interview\s+Invitation|Invitation\s+to\s+Interview|"
                r"Phone\s+Screen|Recruiter\s+Screen|Technical\s+Interview|"
                r"Application\s+Update|Update\s+on\s+your\s+application)\s*[:\-\u2013]\s*"
                r"(?P<role>.+?)\s+(?:at|@|-|\u2013)\s+(?P<company>.+)$",
                re.I,
            ),
            re.compile(
                r"(?:Thank\s+you|Thanks)\s+for\s+applying\s+to\s+(?P<company>.+?)"
                r"(?:\s+(?:for|-|\u2013)\s+(?:the\s+)?(?P<role>.+?))?[!.]*$",
                re.I,
            ),
            re.compile(
                r"(?:Your\s+)?application\s+(?:to|with)\s+(?P<company>.+?)\s+"
                r"for\s+(?:the\s+)?(?P<role>.+?)[!.]*$",
                re.I,
            ),
            re.compile(
                r"(?:Your\s+)?application\s+for\s+(?:the\s+)?(?P<role>.+?)\s+"
                r"(?:at|with)\s+(?P<company>.+?)[!.]*$",
                re.I,
            ),
            re.compile(
                r"(?P<role>.+?)\s+(?:at|@)\s+(?P<company>[A-Z][A-Za-z0-9&.,' ]+)$",
            ),
        ]

        for pattern in subject_patterns:
            match = pattern.search(subject.strip())
            if not match:
                continue
            groups = match.groupdict()
            if not company and groups.get("company"):
                company = _clean_entity(groups["company"])
            if not role and groups.get("role"):
                role = _clean_role(groups["role"])
            if company and role:
                break

        # Body patterns when either field is still missing
        if not role:
            body_role_patterns = [
                re.compile(
                    r"(?:application|applying|interview(?:ing)?|consider(?:ed|ing)\s+you|"
                    r"offer(?:ed)?|role|position)\s+(?:for|as)\s+(?:the\s+)?"
                    r"(?P<role>[A-Za-z0-9/+&.,()' -]{3,75}?)\s+"
                    r"(?:position|role|opportunity|at|with)\b",
                    re.I,
                ),
                re.compile(
                    r"(?:extend\s+an\s+offer\s+for\s+(?:the\s+)?|"
                    r"role\s+of\s+)(?P<role>[A-Za-z0-9/+&.,()' -]{3,75}?)"
                    r"(?:\s+at\s+|\s+with\s+|[.,!\n])",
                    re.I,
                ),
            ]
            for pattern in body_role_patterns:
                match = pattern.search(body)
                if match:
                    candidate = _clean_role(match.group("role"))
                    if candidate and len(candidate) >= 3:
                        role = candidate
                        break

        if not company:
            body_company = re.search(
                r"(?:team\s+at|join|applying\s+to|opportunity\s+at|interest\s+in)\s+"
                r"(?P<company>[A-Z][A-Za-z0-9&.' -]{1,45})(?:[.,!\n]|$)",
                body,
            )
            if body_company:
                company = _clean_entity(body_company.group("company"))

        # Sender fallback for company
        if not company and sender:
            display_name, addr = parseaddr(sender)
            if display_name:
                cleaned_name = SENDER_NOISE_RE.sub("", display_name)
                cleaned_name = _clean_entity(cleaned_name)
                if cleaned_name and cleaned_name.lower() not in {"greenhouse", "lever", "workday"}:
                    company = cleaned_name
            if not company and "@" in addr:
                domain = addr.split("@", 1)[1].lower()
                if domain not in GENERIC_SENDER_DOMAINS:
                    root = domain.split(".")[0]
                    if root and root not in {"mail", "email", "jobs", "careers", "recruiting"}:
                        company = root.replace("-", " ").title()

        conf = 0.9
        if not company:
            company = "Unknown Company"
            conf -= 0.35
        if not role:
            role = "Unspecified Role"
            conf -= 0.3
        return company, role, max(0.1, round(conf, 2))

    @staticmethod
    def extract_location_and_url(body: str) -> tuple[str, str]:
        """Extract job location and primary job URL if present in the message body."""
        location = ""
        loc_match = re.search(r"(?im)^location\s*:\s*(.+)$", body)
        if loc_match:
            location = _clean_entity(loc_match.group(1))

        job_url = ""
        urls = URL_RE.findall(body)
        for url in urls:
            lowered = url.lower()
            if any(
                kw in lowered
                for kw in ("job", "career", "greenhouse", "lever", "workday", "ashby", "linkedin")
            ):
                job_url = url.rstrip(".,;)")
                break
        if not job_url and urls:
            job_url = urls[0].rstrip(".,;)")
        return location, job_url

    def parse_bytes(self, raw_bytes: bytes, *, source_name: str = "email") -> ParsedEmail:
        """Synchronously parse RFC-822 bytes or plain text email into ``ParsedEmail``."""
        email_hash = self.compute_hash(raw_bytes)
        text_preview = raw_bytes.decode("utf-8", errors="replace")

        if re.search(r"(?im)^(?:from|subject|date|message-id)\s*:", text_preview[:1500]):
            msg: EmailMessage = email.parser.BytesParser(policy=email.policy.default).parsebytes(
                raw_bytes
            )
            subject = str(msg.get("Subject", "") or "").strip()
            sender = str(msg.get("From", "") or "").strip()
            message_id = str(msg.get("Message-ID", "") or "").strip()
            received_at = str(msg.get("Date", "") or "").strip()
            headers_text = "\n".join(f"{k}: {v}" for k, v in msg.items())
            body = _extract_body(msg)
        else:
            lines = [line.strip() for line in text_preview.splitlines()]
            subject = lines[0] if lines else source_name
            body = "\n".join(lines[1:]).strip()
            sender = ""
            message_id = ""
            received_at = ""
            headers_text = ""

        ats = self.detect_ats(headers_text + "\n" + sender, body)
        status, status_conf = self.classify_status(subject, body)
        company, role_title, entity_conf = self.extract_company_and_role(subject, body, sender)
        location, job_url = self.extract_location_and_url(body)
        confidence = round(min(status_conf, entity_conf), 2)

        return ParsedEmail(
            email_hash=email_hash,
            message_id=message_id,
            subject=subject or source_name,
            sender=sender,
            received_at=received_at,
            company=company,
            role_title=role_title,
            ats_platform=ats,
            detected_status=status,
            location=location,
            job_url=job_url,
            confidence=confidence,
            used_llm_fallback=False,
            summary=subject or f"Parsed from {source_name}",
        )

    async def parse_bytes_async(
        self,
        raw_bytes: bytes,
        *,
        source_name: str = "email",
        force_llm: bool = False,
    ) -> ParsedEmail:
        """Parse email bytes and run optional LLM fallback when extraction is uncertain."""
        parsed = self.parse_bytes(raw_bytes, source_name=source_name)
        needs_llm = (
            force_llm
            or parsed.company == "Unknown Company"
            or parsed.role_title == "Unspecified Role"
            or parsed.confidence < 0.75
        )
        if needs_llm and self.settings.llm_provider != "none":
            body_preview = raw_bytes.decode("utf-8", errors="replace")[:3500]
            enriched = await self._run_llm_fallback(parsed, body_preview)
            if enriched is not None:
                return enriched
        return parsed

    async def parse_file(self, path: Path) -> list[ParsedEmail]:
        """Parse a ``.eml``, ``.mbox``, or raw text file into one or more ``ParsedEmail`` items."""
        suffix = path.suffix.lower()
        if suffix == ".mbox":
            mbox = mailbox.mbox(str(path))
            try:
                results: list[ParsedEmail] = []
                for idx, msg in enumerate(mbox):
                    raw = msg.as_bytes()
                    results.append(
                        await self.parse_bytes_async(raw, source_name=f"{path.name}#{idx}")
                    )
                return results
            finally:
                mbox.close()

        raw_bytes = path.read_bytes()
        return [await self.parse_bytes_async(raw_bytes, source_name=path.name)]

    async def fetch_imap(
        self,
        *,
        folder: str | None = None,
        search_criteria: str = "UNSEEN",
        limit: int = 50,
    ) -> list[ParsedEmail]:
        """Fetch matching messages from an IMAP server via ``asyncio.to_thread``."""
        if (
            not self.settings.imap_host
            or not self.settings.imap_user
            or not self.settings.imap_password
        ):
            raise ValueError(
                "IMAP configuration incomplete. Set JOB_TRACKER_IMAP_HOST, "
                "JOB_TRACKER_IMAP_USER, and JOB_TRACKER_IMAP_PASSWORD."
            )

        target_folder = folder or self.settings.imap_folder or "INBOX"

        def _fetch_sync() -> list[bytes]:
            client: imaplib.IMAP4
            if self.settings.imap_use_ssl:
                client = imaplib.IMAP4_SSL(self.settings.imap_host, self.settings.imap_port)
            else:
                client = imaplib.IMAP4(self.settings.imap_host, self.settings.imap_port)

            raw_messages: list[bytes] = []
            try:
                client.login(self.settings.imap_user, self.settings.imap_password)
                status, _ = client.select(target_folder, readonly=True)
                if status != "OK":
                    raise RuntimeError(f"Unable to select IMAP folder: {target_folder}")
                status, data = client.search(None, search_criteria)
                if status != "OK" or not data or not data[0]:
                    return []
                msg_ids = data[0].split()
                if limit > 0:
                    msg_ids = msg_ids[-limit:]
                for msg_id in msg_ids:
                    f_status, msg_data = client.fetch(msg_id, "(RFC822)")
                    if f_status != "OK" or not msg_data:
                        continue
                    for part in msg_data:
                        if (
                            isinstance(part, tuple)
                            and len(part) >= 2
                            and isinstance(part[1], bytes)
                        ):
                            raw_messages.append(part[1])
            finally:
                with contextlib.suppress(Exception):
                    client.logout()
            return raw_messages

        messages = await asyncio.to_thread(_fetch_sync)
        parsed: list[ParsedEmail] = []
        for idx, raw in enumerate(messages):
            parsed.append(await self.parse_bytes_async(raw, source_name=f"imap#{idx}"))
        return parsed

    async def _run_llm_fallback(self, parsed: ParsedEmail, raw_text: str) -> ParsedEmail | None:
        """Query Ollama, OpenAI, or Gemini to extract structured job application fields."""
        provider = self.settings.llm_provider.lower()
        prompt = (
            "Extract job application details from the email below and return ONLY valid JSON "
            "with keys: company, role_title, ats_platform (Greenhouse|Lever|Workday|Ashby|"
            "LinkedIn|Direct), status (applied|screening|interview|offer|rejected), "
            "location, job_url.\n\n"
            f"Subject: {parsed.subject}\nFrom: {parsed.sender}\nBody:\n{raw_text}"
        )

        payload_data: dict[str, Any] | None = None
        client = self._http_client
        owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(
                transport=self._transport,
                timeout=self.settings.llm_timeout,
            )

        try:
            if provider == "ollama":
                base = (self.settings.llm_base_url or "http://localhost:11434").rstrip("/")
                resp = await client.post(
                    f"{base}/api/chat",
                    json={
                        "model": self.settings.llm_model or "llama3.2",
                        "messages": [{"role": "user", "content": prompt}],
                        "stream": False,
                        "format": "json",
                    },
                )
                resp.raise_for_status()
                content = resp.json().get("message", {}).get("content", "")
                payload_data = _extract_json_object(content)

            elif provider == "openai":
                base = (self.settings.llm_base_url or "https://api.openai.com/v1").rstrip("/")
                headers = {"Authorization": f"Bearer {self.settings.llm_api_key}"}
                resp = await client.post(
                    f"{base}/chat/completions",
                    headers=headers,
                    json={
                        "model": self.settings.llm_model or "gpt-4o-mini",
                        "messages": [{"role": "user", "content": prompt}],
                        "response_format": {"type": "json_object"},
                    },
                )
                resp.raise_for_status()
                choices = resp.json().get("choices", [])
                content = choices[0]["message"]["content"] if choices else ""
                payload_data = _extract_json_object(content)

            elif provider == "gemini":
                base = (
                    self.settings.llm_base_url or "https://generativelanguage.googleapis.com/v1beta"
                ).rstrip("/")
                model = self.settings.llm_model or "gemini-2.0-flash"
                resp = await client.post(
                    f"{base}/models/{model}:generateContent",
                    params={"key": self.settings.llm_api_key},
                    json={"contents": [{"parts": [{"text": prompt}]}]},
                )
                resp.raise_for_status()
                candidates = resp.json().get("candidates", [])
                parts = candidates[0]["content"]["parts"] if candidates else []
                content = parts[0]["text"] if parts else ""
                payload_data = _extract_json_object(content)
        except Exception:
            return None
        finally:
            if owns_client:
                await client.aclose()

        if not payload_data:
            return None

        company = _clean_entity(str(payload_data.get("company") or "")) or parsed.company
        role = _clean_role(str(payload_data.get("role_title") or "")) or parsed.role_title
        raw_status = str(payload_data.get("status") or "").strip().lower()
        raw_ats = str(payload_data.get("ats_platform") or "").strip()

        status = parsed.detected_status
        if raw_status in {s.value for s in ApplicationStatus if s != ApplicationStatus.WITHDRAWN}:
            status = ApplicationStatus(raw_status)

        ats = parsed.ats_platform
        for candidate_ats in ATSPlatform:
            if candidate_ats.value.lower() == raw_ats.lower():
                ats = candidate_ats
                break

        location = _clean_entity(str(payload_data.get("location") or "")) or parsed.location
        job_url = str(payload_data.get("job_url") or "").strip() or parsed.job_url

        return parsed.model_copy(
            update={
                "company": company,
                "role_title": role,
                "detected_status": status,
                "ats_platform": ats,
                "location": location,
                "job_url": job_url,
                "confidence": max(parsed.confidence, 0.85),
                "used_llm_fallback": True,
            }
        )
