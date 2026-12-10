"""Shared SourceAdapter interface and canonical normalization/filtering/import helpers."""

from __future__ import annotations

import html as html_lib
import logging
import re
import threading
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import Any

from bs4 import BeautifulSoup

import scoring
import storage
from ingestion.models import AdapterError, NormalizedJob
from models import IntakeSource, Job, JobStatus, MarketLane

logger = logging.getLogger(__name__)

_SHORT_TECH_TOKENS = {"ai", "bi", "ml", "qa", "go", "c#", "r", "it", "vp", "ui", "ux"}
_STOP_WORDS = {"and", "the", "for", "with", "from", "that", "this", "role", "job", "jobs", "near", "remote"}

_JOB_TYPE_MAP = {
    "fulltime": "fulltime",
    "full_time": "fulltime",
    "full-time": "fulltime",
    "full time": "fulltime",
    "permanent": "fulltime",
    "regular": "fulltime",
    "parttime": "parttime",
    "part_time": "parttime",
    "part-time": "parttime",
    "part time": "parttime",
    "contract": "contract",
    "contractor": "contract",
    "freelance": "contract",
    "temporary": "contract",
    "temp": "contract",
    "internship": "internship",
    "intern": "internship",
}


class SourceAdapter(ABC):
    """Unified interface implemented by every JSHQ job ingestion source adapter."""

    name: str = ""
    display_name: str = ""
    access_method: str = "public_json_api"
    source_prefix: str = ""
    permitted: bool = True
    requires_credentials: bool = False
    supports_remote: bool = True

    def is_configured(self, config: Any = None, req: Any = None) -> tuple[bool, str]:
        """Return (configured, reason_if_not)."""
        return True, ""

    @abstractmethod
    def fetch(
        self,
        req: Any,
        config: Any = None,
        cancel: threading.Event | None = None,
    ) -> tuple[list[NormalizedJob], list[AdapterError]]:
        """Fetch normalized job postings from the upstream source."""


def normalize_html_to_text(raw: str, max_len: int = 12000) -> str:
    """Convert HTML or HTML-escaped JD bodies to clean plain text with unicode sanitization."""
    if not raw:
        return ""
    text = raw
    if "<" in text and ">" in text:
        unescaped = html_lib.unescape(text)
        soup = BeautifulSoup(unescaped, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        text = soup.get_text("\n", strip=True)
    else:
        text = html_lib.unescape(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return storage.sanitize_unicode(text).strip()[:max_len]


def normalize_job_type(raw: Any) -> str:
    """Normalize upstream employment/job type strings to JSHQ canonical values."""
    if not raw:
        return ""
    if isinstance(raw, (list, tuple)):
        for item in raw:
            norm = normalize_job_type(item)
            if norm:
                return norm
        return ""
    cleaned = str(getattr(raw, "value", raw)).strip().lower()
    if cleaned in _JOB_TYPE_MAP:
        return _JOB_TYPE_MAP[cleaned]
    compact = re.sub(r"[\s_-]+", "", cleaned)
    return _JOB_TYPE_MAP.get(compact, "")


def detect_work_mode(title: str, location: str, description: str, is_remote_flag: bool) -> str:
    """Determine remote | hybrid | onsite consistently across all adapters."""
    if re.search(r"\bhybrid\b", f"{title} {location} {description[:3000]}", re.I):
        return "hybrid"
    if is_remote_flag or re.search(r"\b(remote|work from home|wfh|distributed)\b", f"{title} {location}", re.I):
        return "remote"
    return "onsite"


def format_pay_range(
    min_val: Any,
    max_val: Any,
    interval: str = "",
    currency: str = "USD",
) -> str:
    """Format numeric compensation bounds into a consistent display string."""
    try:
        lo = float(min_val) if min_val not in (None, "") else None
        hi = float(max_val) if max_val not in (None, "") else None
    except (ValueError, TypeError):
        return ""
    if lo is None and hi is None:
        return ""
    sym = "$" if (currency or "USD").upper() == "USD" else f"{currency.upper()} "
    norm_interval = (interval or "").strip().lower()
    if norm_interval in ("year", "yearly", "annual", "annually", "1 year"):
        suffix = "/year"
    elif norm_interval in ("hour", "hourly"):
        suffix = "/hour"
    elif norm_interval in ("month", "monthly"):
        suffix = "/month"
    else:
        suffix = f"/{norm_interval}" if norm_interval else ""
    if lo is not None and hi is not None:
        if suffix == "/hour":
            return f"{sym}{lo:.0f} - {sym}{hi:.0f}{suffix}"
        return f"{sym}{lo:,.0f} - {sym}{hi:,.0f}{suffix}"
    val = lo if lo is not None else hi
    return f"{sym}{val:,.0f}{suffix}"


def parse_iso_datetime(value: Any) -> datetime | None:
    """Parse ISO8601 strings or Unix timestamps (seconds or ms) into UTC datetime."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:  # milliseconds
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    raw = str(value).strip()
    if not raw:
        return None
    if re.fullmatch(r"\d{10,13}", raw):
        return parse_iso_datetime(int(raw))
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw[:10], fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def is_expired(expires_at: str, now: datetime | None = None) -> bool:
    """Return True if the job has an explicit closing/expiry timestamp in the past."""
    if not expires_at:
        return False
    dt = parse_iso_datetime(expires_at)
    if dt is None:
        return False
    ref = now or datetime.now(timezone.utc)
    return dt < ref


def within_hours_old(date_posted: str, hours_old: int | None, now: datetime | None = None) -> bool:
    """Return True if date_posted is missing or within hours_old (with 24h tolerance for date-only stamps)."""
    if not hours_old or hours_old <= 0 or not date_posted:
        return True
    dt = parse_iso_datetime(date_posted)
    if dt is None:
        return True
    ref = now or datetime.now(timezone.utc)
    # Date-only strings (YYYY-MM-DD) parse as 00:00 UTC; give a 24h cushion so same-day posts aren't dropped.
    cushion = 24 if len(date_posted.strip()) <= 10 else 0
    return (ref - dt) <= timedelta(hours=hours_old + cushion)


def tokenize_search_term(search_term: str) -> list[str]:
    """Extract meaningful search tokens including short tech tokens (AI, BI, ML, Go, C#)."""
    raw_tokens = re.findall(r"[a-zA-Z0-9+#.]+", (search_term or "").lower())
    out: list[str] = []
    for tok in raw_tokens:
        if tok in _STOP_WORDS:
            continue
        if len(tok) >= 3 or tok in _SHORT_TECH_TOKENS:
            if tok not in out:
                out.append(tok)
    return out


def matches_search_term(job: NormalizedJob, search_term: str) -> bool:
    """Match a NormalizedJob against a user search term.

    - Exact phrase match in title/description/tags always matches.
    - For multi-word queries (2+ meaningful tokens), require at least half the tokens
      (rounded up, capped at 2 for 3+ tokens) so broad boards don't flood unrelated jobs.
    """
    term = (search_term or "").strip().lower()
    if not term:
        return True
    title_l = (job.title or "").lower()
    tags_l = " ".join(job.tags or []).lower()
    haystack = f"{title_l}\n{tags_l}\n{(job.description or '').lower()}"
    if term in haystack:
        return True
    tokens = tokenize_search_term(term)
    if not tokens:
        return True
    hits = 0
    title_hits = 0
    for tok in tokens:
        pattern = rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])"
        if re.search(pattern, title_l):
            hits += 1
            title_hits += 1
        elif re.search(pattern, haystack):
            hits += 1
    if len(tokens) == 1:
        return hits >= 1
    if len(tokens) == 2:
        return hits == 2 or title_hits >= 1
    needed = min(len(tokens), max(2, (len(tokens) + 1) // 2))
    return hits >= needed


def matches_location(job: NormalizedJob, location: str, remote_only: bool) -> bool:
    """When not remote_only and a location is specified, prefer jobs matching the location or remote."""
    loc_query = (location or "").strip().lower()
    if remote_only or not loc_query or loc_query in ("remote", "anywhere", "usa", "united states", "us"):
        return True
    job_loc = (job.location or "").lower()
    if not job_loc or job.is_remote or "remote" in job_loc or "united states" in job_loc or "anywhere" in job_loc:
        return True
    parts = [p.strip() for p in re.split(r"[,;/]+", loc_query) if len(p.strip()) >= 2]
    return any(p in job_loc for p in parts)


def matches_work_modes(job: NormalizedJob, work_modes: list[str], remote_only: bool) -> bool:
    mode = job.work_mode or detect_work_mode(job.title, job.location, job.description, job.is_remote)
    if remote_only:
        return mode == "remote"
    if work_modes:
        return mode in work_modes
    return True


def matches_job_type(job: NormalizedJob, requested_job_type: str) -> bool:
    req_type = normalize_job_type(requested_job_type)
    if not req_type:
        return True
    job_type = normalize_job_type(job.job_type)
    if not job_type:
        return True  # unlabeled jobs pass through (matches jobspy_search policy)
    return job_type == req_type


def import_normalized_jobs(
    jobs: list[NormalizedJob],
    *,
    req: Any,
    user_id: str,
    dedup_index: list[dict],
    cancel: threading.Event | None = None,
    apply_term_filter: bool = True,
    apply_hours_filter: bool = True,
) -> dict[str, Any]:
    """Filter, deduplicate, attribute, persist, and optionally score NormalizedJob records.

    Returns counts and created/skipped/errors lists compatible with JobSearchResult.
    """
    remote_only = req.work_modes == ["remote"] or (not req.work_modes and req.is_remote)
    created: list[dict] = []
    skipped: list[dict] = []
    errors: list[dict] = []
    matched = 0
    skipped_duplicate = 0
    skipped_expired = 0
    skipped_filter = 0
    latest_posted = ""

    for item in jobs:
        if cancel is not None and cancel.is_set():
            break
        if len(created) >= req.results_wanted:
            break

        title = storage.sanitize_unicode(item.title or "").strip()
        company = storage.sanitize_unicode(item.company or "").strip()
        if not title:
            continue

        if is_expired(item.expires_at):
            skipped_expired += 1
            skipped.append({"id": "", "title": title, "company": company, "reason": "expired"})
            continue

        if apply_term_filter and not matches_search_term(item, req.search_term):
            skipped_filter += 1
            continue

        if apply_hours_filter and not within_hours_old(item.date_posted, req.hours_old):
            skipped_filter += 1
            continue

        if not matches_job_type(item, req.job_type):
            skipped_filter += 1
            skipped.append({"id": "", "title": title, "company": company, "reason": "job type mismatch"})
            continue

        if not matches_work_modes(item, req.work_modes, remote_only):
            skipped_filter += 1
            mode = item.work_mode or detect_work_mode(title, item.location, item.description, item.is_remote)
            skipped.append({"id": "", "title": title, "company": company, "reason": f"work mode: {mode}"})
            continue

        if not matches_location(item, req.location, remote_only):
            skipped_filter += 1
            continue

        matched += 1
        if item.date_posted and item.date_posted > latest_posted:
            latest_posted = item.date_posted

        if req.skip_existing:
            existing = storage.find_in_dedup_index(
                dedup_index,
                title,
                company,
                item.url,
                ats_url=item.ats_url,
                requisition_id=item.requisition_id,
            )
            if existing:
                skipped_duplicate += 1
                skipped.append({
                    "id": existing["id"],
                    "title": title,
                    "company": company,
                    "reason": "duplicate",
                })
                continue

        description = storage.sanitize_unicode(item.description or "").strip()
        if len(description) > 50:
            raw_jd = description
        else:
            raw_jd = "\n".join(
                p
                for p in (
                    f"{title} at {company}" if company else title,
                    f"Location: {item.location}" if item.location else "",
                    f"Pay: {item.pay_range}" if item.pay_range else "",
                )
                if p
            ).strip()

        notes_parts = [f"Source: {item.source_attribution or item.source or item.adapter_name}"]
        if item.location:
            notes_parts.append(f"Location: {item.location}")
        if item.date_posted:
            notes_parts.append(f"Posted: {item.date_posted[:10]}")
        if item.expires_at:
            notes_parts.append(f"Closes: {item.expires_at[:10]}")
        if item.job_type:
            notes_parts.append(f"Type: {item.job_type}")
        if item.requisition_id:
            notes_parts.append(f"Req ID: {item.requisition_id}")

        norm_type = normalize_job_type(item.job_type)
        lane = MarketLane.CONTRACT if norm_type == "contract" else MarketLane.W2_SNIPER

        try:
            job = Job(
                title=title,
                company=company,
                url=item.url,
                ats_url=item.ats_url,
                requisition_id=item.requisition_id,
                source=item.source or item.adapter_name,
                intake_source=IntakeSource.API,
                search_pipeline_id=getattr(req, "_pipeline_id", ""),
                search_pipeline_name=getattr(req, "_pipeline_name", ""),
                search_pipeline_resume_lane=getattr(req, "_pipeline_resume_lane", ""),
                raw_jd=raw_jd,
                pay_range=item.pay_range,
                market_lane=lane,
                notes=" | ".join(notes_parts),
            )
            storage.save_job(user_id, job)
            dedup_index.append(storage.dedup_entry(job))

            score_val = None
            if req.auto_score and len(raw_jd) > 200:
                try:
                    score_result = scoring.score_job(job, user_id)
                    job.set_model_score(score_result)
                    job.update_status(JobStatus.SCORED)
                    if score_result.recommended_lane:
                        job.market_lane = score_result.recommended_lane
                    storage.save_job(user_id, job)
                    score_val = score_result.total
                except Exception as exc:
                    errors.append({
                        "title": title,
                        "company": company,
                        "error": f"scoring failed: {exc}",
                    })

            created.append({
                "id": job.id,
                "title": title,
                "company": company,
                "location": item.location,
                "pay_range": item.pay_range,
                "source": item.adapter_name or item.source,
                "job_url": job.url,
                "has_description": len(raw_jd) > 200,
                "score": score_val,
            })
        except Exception as exc:
            errors.append({"title": title, "company": company, "error": str(exc)})

    return {
        "created": created,
        "skipped": skipped,
        "errors": errors,
        "matched": matched,
        "skipped_duplicate": skipped_duplicate,
        "skipped_expired": skipped_expired,
        "skipped_filter": skipped_filter,
        "latest_job_posted_at": latest_posted,
    }
