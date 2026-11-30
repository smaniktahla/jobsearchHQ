"""
Archives stale jobs off the hot path (load_all_jobs) while keeping a lightweight
dedup fingerprint on disk (see storage.dedup_index) so scrapers never re-import
something we already looked at.

A job is archivable once it's both old AND either dead-ended or low value:
  - status is rejected or passed, or
  - it was scored below min_score
A job whose posting is closed is archived CLOSED_GRACE_DAYS after it was marked closed.

Anything still active (applied/interview/offer), unscored, or recently touched
is left alone regardless of how it would otherwise score, so nothing you're
actively tracking silently disappears from the tracker view.
"""

import logging
from datetime import datetime, timedelta, timezone

from models import Job, JobStatus, ReviewStatus
import storage

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = {JobStatus.REJECTED, JobStatus.PASSED}
ACTIVE_STATUSES = {JobStatus.APPLIED, JobStatus.INTERVIEW, JobStatus.OFFER}  # never auto-archived
DEFAULT_MAX_AGE_DAYS = 60
DEFAULT_MIN_SCORE = 5


def _parse_dt(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def is_archivable(job: Job, cutoff: datetime, min_score: int) -> bool:
    updated = _parse_dt(job.updated_at)
    if updated is None or updated >= cutoff:
        return False
    if job.status in TERMINAL_STATUSES:
        return True
    if job.effective_total is not None and job.effective_total < min_score:
        return True
    return False


# Jobs scored below the user's tracking threshold are archived once they've sat
# this long, so a freshly scored job is still visible in the Tracker for a bit.
SCORE_GRACE_DAYS = 3
SCORE_ARCHIVE_STATUSES = {JobStatus.NEW, JobStatus.SCORED}


def below_tracking_threshold(job: Job, grace_cutoff: datetime, min_score: int) -> bool:
    """Scored under the threshold and not in any application stage. Unscored jobs
    are left alone (nothing to judge them by yet)."""
    if job.effective_total is None or job.effective_total >= min_score:
        return False
    if job.status not in SCORE_ARCHIVE_STATUSES:
        return False
    if job.review_status == ReviewStatus.APPROVED:   # approved by hand below the threshold: keep it queued
        return False
    updated = _parse_dt(job.updated_at)
    return updated is not None and updated < grace_cutoff


# A closed posting can't be applied to, so it leaves the Tracker a day after it was closed
# (long enough to undo a mistaken "Mark closed"). Application stages stay put.
CLOSED_GRACE_DAYS = 1
CLOSED_ARCHIVE_STATUSES = {JobStatus.NEW, JobStatus.SCORED}


def closed_posting(job: Job, closed_cutoff: datetime) -> bool:
    if job.posting_status != "closed" or job.status not in CLOSED_ARCHIVE_STATUSES:
        return False
    closed_at = _parse_dt(job.posting_closed_at) or _parse_dt(job.posting_checked_at)
    return closed_at is not None and closed_at < closed_cutoff


def run_archive_pass(
    user_id: str,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    min_score: int | None = None,
) -> dict:
    """Archive qualifying active jobs for one user. Returns a summary dict.

    min_score=None uses the user's tracking threshold (Settings → Automation).
    Besides the older rules in is_archivable (kept for rejected/passed jobs),
    anything scored below the threshold is archived after a short grace period."""
    if min_score is None:
        min_score = storage.load_config(user_id).tracking_min_score
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=max_age_days)
    grace_cutoff = now - timedelta(days=SCORE_GRACE_DAYS)
    closed_cutoff = now - timedelta(days=CLOSED_GRACE_DAYS)
    jobs = storage.load_all_jobs(user_id, copy=False)
    archived = []
    for job in jobs:
        if is_archivable(job, cutoff, min_score) and job.status not in ACTIVE_STATUSES or \
           below_tracking_threshold(job, grace_cutoff, min_score) or \
           closed_posting(job, closed_cutoff):
            if storage.archive_job(user_id, job.id):
                archived.append({"id": job.id, "title": job.title, "company": job.company})

    if archived:
        logger.info(f"[{user_id}] Archived {len(archived)} stale jobs (age>{max_age_days}d, score<{min_score})")

    return {
        "archived_count": len(archived),
        "archived": archived,
        "max_age_days": max_age_days,
        "min_score": min_score,
    }
