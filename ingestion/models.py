"""Shared data contracts for JSHQ job ingestion adapters and health telemetry."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class FailureCategory(str, Enum):
    """Canonical failure classification for ingestion sources."""

    NONE = "none"
    ANTI_BOT_BLOCKED = "anti_bot_blocked"
    RATE_LIMITED = "rate_limited"
    AUTH_REQUIRED = "auth_required"
    EMPTY_FILTER_INTERSECTION = "empty_filter_intersection"
    UPSTREAM_ERROR = "upstream_error"
    NETWORK_TIMEOUT = "network_timeout"
    PARSE_ERROR = "parse_error"
    CONFIG_ERROR = "config_error"
    UNKNOWN = "unknown"


class NormalizedJob(BaseModel):
    """Canonical job posting emitted by every ingestion adapter before dedup & save."""

    title: str
    company: str = ""
    url: str = ""
    ats_url: str = ""
    source: str = ""
    adapter_name: str = ""
    description: str = ""
    location: str = ""
    work_mode: str = ""  # "remote" | "hybrid" | "onsite" | ""
    is_remote: bool = False
    job_type: str = ""  # "fulltime" | "contract" | "parttime" | "internship" | ""
    pay_range: str = ""
    date_posted: str = ""  # ISO date/timestamp (YYYY-MM-DD or full ISO8601)
    expires_at: str = ""  # ISO date/timestamp if upstream provides closing/expiry date
    requisition_id: str = ""
    source_attribution: str = ""
    tags: list[str] = Field(default_factory=list)


class AdapterError(BaseModel):
    """Structured error/diagnostic emitted by an adapter run."""

    source: str
    category: FailureCategory = FailureCategory.UNKNOWN
    message: str
    http_status: Optional[int] = None
    retryable: bool = False
    remediation: str = ""


class AdapterRunSummary(BaseModel):
    """Per-adapter telemetry for one search invocation."""

    adapter: str
    ok: bool = True
    failure_category: FailureCategory = FailureCategory.NONE
    error_message: str = ""
    remediation: str = ""
    http_status: Optional[int] = None
    fetched: int = 0
    matched: int = 0
    created: int = 0
    skipped_duplicate: int = 0
    skipped_expired: int = 0
    skipped_filter: int = 0
    latest_job_posted_at: str = ""
    duration_ms: int = 0
    ran_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class AdapterHealthRecord(BaseModel):
    """Persisted health & reliability counters for a single ingestion adapter."""

    adapter: str
    display_name: str = ""
    access_method: str = ""
    permitted: bool = True
    configured: bool = True
    status: str = "unknown"  # "healthy" | "degraded" | "blocked" | "unconfigured" | "unknown"
    last_run_at: str = ""
    last_successful_run: str = ""
    last_failure_at: str = ""
    last_failure_category: FailureCategory = FailureCategory.NONE
    last_error_message: str = ""
    remediation: str = ""
    consecutive_failures: int = 0
    total_runs: int = 0
    total_successes: int = 0
    total_failures: int = 0
    total_fetched: int = 0
    total_created: int = 0
    total_duplicates: int = 0
    duplicate_rate: float = 0.0
    latest_job_posted_at: str = ""
    avg_duration_ms: int = 0
