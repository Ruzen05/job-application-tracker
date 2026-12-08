"""Domain models, enums, and pipeline stage transition rules."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class ApplicationStatus(StrEnum):
    """Supported application lifecycle stages."""

    APPLIED = "applied"
    SCREENING = "screening"
    INTERVIEW = "interview"
    OFFER = "offer"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"


class ATSPlatform(StrEnum):
    """Supported ATS and recruiting channel classifications."""

    GREENHOUSE = "Greenhouse"
    LEVER = "Lever"
    WORKDAY = "Workday"
    ASHBY = "Ashby"
    LINKEDIN = "LinkedIn"
    DIRECT = "Direct"


STAGE_ORDER: dict[ApplicationStatus, int] = {
    ApplicationStatus.APPLIED: 1,
    ApplicationStatus.SCREENING: 2,
    ApplicationStatus.INTERVIEW: 3,
    ApplicationStatus.OFFER: 4,
}

PRE_OFFER_STAGES: frozenset[ApplicationStatus] = frozenset(
    {
        ApplicationStatus.APPLIED,
        ApplicationStatus.SCREENING,
        ApplicationStatus.INTERVIEW,
    }
)

TERMINAL_STAGES: frozenset[ApplicationStatus] = frozenset(
    {
        ApplicationStatus.OFFER,
        ApplicationStatus.REJECTED,
        ApplicationStatus.WITHDRAWN,
    }
)


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(tz=UTC).replace(microsecond=0).isoformat()


def can_transition(
    current: ApplicationStatus,
    target: ApplicationStatus,
    *,
    allow_downgrade: bool = False,
) -> bool:
    """Determine whether transitioning from ``current`` to ``target`` is permitted.

    Monotonic progression allows ``applied -> screening -> interview -> offer``.
    ``rejected`` is allowed from any pre-offer stage (and cannot be overwritten by
    stale earlier-stage confirmations). ``withdrawn`` is terminal unless
    ``allow_downgrade=True``.
    """
    if current == target:
        return False
    if allow_downgrade:
        return True

    if current in (ApplicationStatus.REJECTED, ApplicationStatus.WITHDRAWN):
        return False

    if target == ApplicationStatus.REJECTED:
        return current in PRE_OFFER_STAGES

    if target == ApplicationStatus.WITHDRAWN:
        return True

    current_rank = STAGE_ORDER.get(current, 0)
    target_rank = STAGE_ORDER.get(target, 0)
    return target_rank > current_rank


class ApplicationCreate(BaseModel):
    """Input payload for creating a job application."""

    company: str = Field(min_length=1, max_length=200)
    role_title: str = Field(min_length=1, max_length=200)
    ats_platform: ATSPlatform = ATSPlatform.DIRECT
    status: ApplicationStatus = ApplicationStatus.APPLIED
    location: str = ""
    job_url: str = ""
    notes: str = ""
    applied_at: str | None = None


class ApplicationUpdate(BaseModel):
    """Input payload for patching an existing application."""

    company: str | None = Field(default=None, min_length=1, max_length=200)
    role_title: str | None = Field(default=None, min_length=1, max_length=200)
    ats_platform: ATSPlatform | None = None
    status: ApplicationStatus | None = None
    location: str | None = None
    job_url: str | None = None
    notes: str | None = None
    allow_downgrade: bool = False


class Application(BaseModel):
    """Persisted job application record."""

    id: int
    company: str
    role_title: str
    ats_platform: str
    status: ApplicationStatus
    location: str = ""
    job_url: str = ""
    applied_at: str
    updated_at: str
    notes: str = ""


class ApplicationEvent(BaseModel):
    """Audit trail event for an application."""

    id: int
    application_id: int
    old_status: str | None = None
    new_status: str
    source: str
    summary: str = ""
    occurred_at: str


class ParsedEmail(BaseModel):
    """Structured result extracted from an email message."""

    email_hash: str
    message_id: str = ""
    subject: str = ""
    sender: str = ""
    received_at: str = ""
    company: str
    role_title: str
    ats_platform: ATSPlatform = ATSPlatform.DIRECT
    detected_status: ApplicationStatus = ApplicationStatus.APPLIED
    location: str = ""
    job_url: str = ""
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    used_llm_fallback: bool = False
    summary: str = ""


class IngestItemResult(BaseModel):
    """Outcome of ingesting a single email into the tracker."""

    email_hash: str
    message_id: str = ""
    subject: str = ""
    application_id: int | None = None
    company: str
    role_title: str
    ats_platform: str
    detected_status: ApplicationStatus
    action: str  # created | updated | deduplicated | skipped_downgrade | unchanged
    previous_status: ApplicationStatus | None = None
    current_status: ApplicationStatus | None = None
    used_llm_fallback: bool = False


class IngestSummary(BaseModel):
    """Aggregated summary for batch or single-email ingestion."""

    total_messages: int = 0
    created: int = 0
    updated: int = 0
    deduplicated: int = 0
    skipped_downgrade: int = 0
    errors: list[str] = Field(default_factory=list)
    items: list[IngestItemResult] = Field(default_factory=list)


class FunnelMetrics(BaseModel):
    """Pipeline conversion funnel metrics."""

    total: int
    active_count: int
    by_status: dict[str, int]
    reached_screening: int
    reached_interview: int
    reached_offer: int
    interview_rate: float
    offer_rate: float
