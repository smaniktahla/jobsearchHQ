"""
Scheduler for Job Search HQ v2.
Runs automated daily job board searches, scoring, and resume/cover letter generation.

v2 architecture: per-user storage under /app/data/users/{user_id}/
- start_scheduler()        — called at app startup, no user context needed
- update_schedule()        — called when a user saves config; re-applies their cron job
- run_pipeline_now()       — manual trigger for a specific user
- get_schedule_status()    — status for a specific user
- shutdown_scheduler()     — called at app shutdown
"""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

import storage
import scoring
import jobspy_search
import email_intake
import docx_builder
import jd_cleanup
import archiving
import job_liveness
import ai_router
import auto_approve
import rejection_intake
import backfill
import quotas
import research_batch
from models import AppConfig, JobStatus

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None

LOG_DIR = Path("/app/data/scheduler_logs")


# ── Timezone inference ──────────────────────────────────────────────────────

# US state → dominant IANA timezone (best-effort; a few states span more than
# one zone — this picks the zone covering the state's population center).
# Only used when config.timezone is blank; an explicit setting always wins.
_STATE_TIMEZONES = {
    "AL": "America/Chicago", "AK": "America/Anchorage", "AZ": "America/Phoenix",
    "AR": "America/Chicago", "CA": "America/Los_Angeles", "CO": "America/Denver",
    "CT": "America/New_York", "DE": "America/New_York", "DC": "America/New_York",
    "FL": "America/New_York", "GA": "America/New_York", "HI": "Pacific/Honolulu",
    "ID": "America/Denver", "IL": "America/Chicago", "IN": "America/Indiana/Indianapolis",
    "IA": "America/Chicago", "KS": "America/Chicago", "KY": "America/New_York",
    "LA": "America/Chicago", "ME": "America/New_York", "MD": "America/New_York",
    "MA": "America/New_York", "MI": "America/New_York", "MN": "America/Chicago",
    "MS": "America/Chicago", "MO": "America/Chicago", "MT": "America/Denver",
    "NE": "America/Chicago", "NV": "America/Los_Angeles", "NH": "America/New_York",
    "NJ": "America/New_York", "NM": "America/Denver", "NY": "America/New_York",
    "NC": "America/New_York", "ND": "America/Chicago", "OH": "America/New_York",
    "OK": "America/Chicago", "OR": "America/Los_Angeles", "PA": "America/New_York",
    "RI": "America/New_York", "SC": "America/New_York", "SD": "America/Chicago",
    "TN": "America/Chicago", "TX": "America/Chicago", "UT": "America/Denver",
    "VT": "America/New_York", "VA": "America/New_York", "WA": "America/Los_Angeles",
    "WV": "America/New_York", "WI": "America/Chicago", "WY": "America/Denver",
}

DEFAULT_TIMEZONE = "America/New_York"


BACKFILL_PER_RUN = 10  # max backfilled resumes per daily pipeline run


def effective_timezone(config: AppConfig) -> str:
    """
    Explicit config.timezone always wins. Otherwise infer from
    author_state, falling back to scanning author_location text for a
    state code, then to DEFAULT_TIMEZONE.
    """
    if config.timezone:
        return config.timezone
    state = (config.author_state or "").strip().upper()
    if state in _STATE_TIMEZONES:
        return _STATE_TIMEZONES[state]
    location = f" {(config.author_location or '').upper()} "
    for code, tz in _STATE_TIMEZONES.items():
        if f" {code} " in location or f" {code}," in location or location.strip().endswith(code):
            return tz
    return DEFAULT_TIMEZONE


# ── Scheduler lifecycle ────────────────────────────────────────────────────────

def get_scheduler() -> BackgroundScheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = BackgroundScheduler(timezone="America/New_York")
    return _scheduler


def start_scheduler():
    """
    Called once at app startup — no user context available here.
    Discovers all existing users and schedules any that have scheduled_search_enabled=True.
    """
    sched = get_scheduler()
    if sched.running:
        return
    sched.start()
    logger.info("Scheduler started")

    sched.add_job(
        _run_jd_cleanup_all_users,
        trigger=CronTrigger(hour=5, minute=30),
        id="daily_jd_cleanup",
        name="Daily JD Cleanup (all users)",
        replace_existing=True,
    )
    logger.info("Scheduled daily JD cleanup at 05:30 ET")

    sched.add_job(
        _run_archive_all_users,
        trigger=CronTrigger(hour=5, minute=0),
        id="daily_archive",
        name="Daily Job Archive (all users)",
        replace_existing=True,
    )
    logger.info("Scheduled daily job archive at 05:00 ET")

    sched.add_job(
        _run_posting_check_all_users,
        trigger=CronTrigger(hour=6, minute=0),
        id="daily_posting_check",
        name="Daily Posting Open/Closed Check (all users)",
        replace_existing=True,
    )
    logger.info("Scheduled daily posting liveness check at 06:00 ET")

    # Walk all user dirs and re-apply their schedules
    users_dir = Path("/app/data/users")
    if not users_dir.exists():
        return
    for user_dir in users_dir.iterdir():
        if not user_dir.is_dir():
            continue
        user_id = user_dir.name
        try:
            config = storage.load_config(user_id)
            if config.scheduled_search_enabled:
                _apply_schedule(user_id, config)
                logger.info(f"Restored schedule for user {user_id}")
        except Exception as e:
            logger.warning(f"Could not restore schedule for user {user_id}: {e}")


def shutdown_scheduler():
    """Gracefully shut down the scheduler."""
    sched = get_scheduler()
    if sched.running:
        sched.shutdown(wait=False)
        logger.info("Scheduler shut down")


def _run_jd_cleanup_all_users():
    """Daily sweep across every user: re-scrape jobs with broken raw_jd."""
    users_dir = Path("/app/data/users")
    if not users_dir.exists():
        return
    for user_dir in users_dir.iterdir():
        if not user_dir.is_dir():
            continue
        try:
            result = jd_cleanup.cleanup_all(user_dir.name)
            logger.info(
                f"[{user_dir.name}] Daily JD cleanup: {result['fixed']} fixed, "
                f"{result['unresolved']} unresolved, {len(result['errors'])} errors"
            )
        except Exception as e:
            logger.error(f"JD cleanup failed for {user_dir.name}: {e}")


def _run_posting_check_all_users():
    """Nightly sweep: verify tracked postings are still open, mark closed ones."""
    users_dir = Path("/app/data/users")
    if not users_dir.exists():
        return
    for user_dir in users_dir.iterdir():
        if not user_dir.is_dir():
            continue
        try:
            config = storage.load_config(user_dir.name)
            if not config.posting_check_enabled or config.job_search_paused:
                continue
            job_liveness.run_pass(user_dir.name, config.posting_check_batch)
        except Exception as e:
            logger.error(f"Posting check failed for {user_dir.name}: {e}")


def _run_archive_all_users():
    """Nightly sweep across every user: archive old, dead-ended jobs off the hot path."""
    users_dir = Path("/app/data/users")
    if not users_dir.exists():
        return
    for user_dir in users_dir.iterdir():
        if not user_dir.is_dir():
            continue
        try:
            result = archiving.run_archive_pass(user_dir.name)
            logger.info(f"[{user_dir.name}] Daily archive: {result['archived_count']} archived")
        except Exception as e:
            logger.error(f"Archive pass failed for {user_dir.name}: {e}")


# ── Per-user schedule management ──────────────────────────────────────────────

def update_schedule(config: AppConfig, user_id: str):
    """Called when a user saves their config. Re-applies or removes their cron job."""
    _apply_schedule(user_id, config)


def _apply_schedule(user_id: str, config: AppConfig):
    """Add/replace/remove the cron job for a specific user."""
    sched = get_scheduler()
    if not sched.running:
        return

    job_id = f"daily_search_{user_id}"

    if sched.get_job(job_id):
        sched.remove_job(job_id)
        logger.info(f"Removed existing schedule for user {user_id}")

    if not config.scheduled_search_enabled:
        logger.info(f"Scheduled search disabled for user {user_id}")
        return

    try:
        parts = config.scheduled_search_time.split(":")
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
    except (ValueError, IndexError):
        hour, minute = 7, 0
        logger.warning(
            f"Invalid schedule_time '{config.scheduled_search_time}' for user {user_id}, "
            f"defaulting to 07:00"
        )

    tz = effective_timezone(config)
    sched.add_job(
        run_daily_pipeline,
        trigger=CronTrigger(hour=hour, minute=minute, timezone=tz),
        id=job_id,
        name=f"Daily Search — {user_id}",
        replace_existing=True,
        kwargs={"user_id": user_id},
    )
    logger.info(f"Scheduled daily search for user {user_id} at {hour:02d}:{minute:02d} {tz}")


# ── Status & logs ──────────────────────────────────────────────────────────────

def get_schedule_status(user_id: str) -> dict:
    """Return current scheduler status for a specific user."""
    sched = get_scheduler()
    config = storage.load_config(user_id)
    job_id = f"daily_search_{user_id}"
    job = sched.get_job(job_id) if sched.running else None

    return {
        "scheduler_running": sched.running if sched else False,
        "enabled": config.scheduled_search_enabled,
        "schedule_time": config.scheduled_search_time,
        "timezone": effective_timezone(config),
        "timezone_explicit": bool(config.timezone),
        "next_run": str(job.next_run_time) if job else None,
        "auto_score": config.auto_score_new_jobs,
        "auto_generate": config.auto_generate_above_threshold,
        "score_threshold": config.auto_generate_threshold,
        "search_terms": config.scheduled_search_terms,
        "search_sites": config.scheduled_search_sites,
        "company_sites": config.scheduled_company_sites,
        "search_location": config.scheduled_search_location,
        "search_results_wanted": config.scheduled_search_results,
        "search_hours_old": config.scheduled_search_hours_old,
        "search_job_type": config.scheduled_search_job_type,
        "search_tracks": [track.model_dump() for track in config.scheduled_search_tracks],
    }


def get_recent_logs(count: int = 10) -> list[dict]:
    """Return the most recent scheduler run logs (across all users)."""
    if not LOG_DIR.exists():
        return []
    logs = []
    for f in sorted(LOG_DIR.glob("run_*.json"), reverse=True)[:count]:
        try:
            logs.append(json.loads(f.read_text()))
        except Exception:
            continue
    return logs


# ── Pipeline ───────────────────────────────────────────────────────────────────

def run_pipeline_now(user_id: str) -> dict:
    """Manually trigger the pipeline for a specific user."""
    return run_daily_pipeline(user_id=user_id)


@ai_router.batch_mode()
def run_daily_pipeline(user_id: str) -> dict:
    """
    The main automated pipeline for a single user:
    1. Run job board searches with the user's configured parameters
    2. Optionally auto-score new jobs that have descriptions
    3. Optionally auto-generate resumes/cover letters for high scorers
    """
    config = storage.load_config(user_id)
    run_log = {
        "user_id": user_id,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "search_results": [],
        "email_alerts": {},
        "scored": [],
        "generated": [],
        "errors": [],
    }

    logger.info(f"=== Daily pipeline started for user {user_id} ===")

    if config.job_search_paused:
        logger.info(f"[{user_id}] Job search is paused — skipping pipeline run")
        run_log["errors"].append("Job search is paused")
        run_log["finished_at"] = datetime.now(timezone.utc).isoformat()
        _save_run_log(run_log)
        return run_log

    all_created_ids = []

    # ── Step 1a: LinkedIn Job Alert emails ──────────────────────────────────────
    try:
        email_result = email_intake.process_linkedin_alerts(user_id)
        if email_result.get("error"):
            run_log["errors"].append(f"Email alerts: {email_result['error']}")
        else:
            all_created_ids.extend(j["id"] for j in email_result["created"])
            run_log["email_alerts"] = {
                "emails_processed": email_result["emails_processed"],
                "created": email_result["count_created"],
                "skipped": email_result["count_skipped"],
                "errors": email_result["count_errors"],
            }
            logger.info(
                f"[{user_id}] LinkedIn email alerts: {email_result['emails_processed']} emails, "
                f"{email_result['count_created']} new, {email_result['count_skipped']} dupes"
            )
    except Exception as e:
        logger.error(f"[{user_id}] Email alert intake failed: {e}", exc_info=True)
        run_log["errors"].append(f"Email alerts: {str(e)}")

    # ── Step 1b: Search job boards ───────────────────────────────────────────────
    primary_modes = jobspy_search.modes_from_flags(
        config.scheduled_search_remote, config.scheduled_search_hybrid, config.scheduled_search_onsite
    )
    primary_searches = [
        (t.strip(), config.scheduled_search_job_type, primary_modes, None, config.scheduled_company_sites)
        for t in config.scheduled_search_terms if t.strip()
    ]
    searches = []
    for track in config.scheduled_search_tracks:
        modes = [] if track.work_mode == "any" else [track.work_mode]
        if config.scheduled_search_sites:
            searches.extend(
                (term, track.job_type, modes, track, [])
                for term in dict.fromkeys(t.strip() for t in track.terms) if term
            )
    # A new listing that matches several searches gets one record. Give explicit
    # pipelines first claim, in configured order; do not move existing jobs.
    searches.extend(primary_searches)
    if not searches:
        logger.warning(f"No search terms configured for user {user_id}, skipping search")
        run_log["errors"].append("No search terms configured")
        _save_run_log(run_log)
        return run_log

    for term, job_type, modes, track, company_sites in searches:
        track_name = track.name if track else "Primary"
        try:
            req = jobspy_search.JobSearchRequest(
                search_term=term,
                location=config.scheduled_search_location,
                sites=config.scheduled_search_sites,
                company_sites=company_sites,
                results_wanted=config.scheduled_search_results,
                hours_old=config.scheduled_search_hours_old,
                is_remote=modes == ["remote"],
                work_modes=modes,
                job_type=job_type,
                linkedin_fetch_description=True,
                skip_existing=True,
            )
            if track:
                req._pipeline_id = track.id
                req._pipeline_name = track.name
                req._pipeline_resume_lane = track.resume_lane
            result = jobspy_search.run_search(req, user_id)
            created_ids = [j["id"] for j in result.created]
            all_created_ids.extend(created_ids)

            run_log["search_results"].append({
                "term": term,
                "track": track_name,
                "job_type": job_type,
                "created": len(result.created),
                "skipped": len(result.skipped),
                "errors": len(result.errors),
                "total_scraped": result.total_scraped,
            })
            logger.info(
                f"[{user_id}] Search '{term}': {result.total_scraped} scraped, "
                f"{len(result.created)} new, {len(result.skipped)} dupes"
            )
        except Exception as e:
            logger.error(f"[{user_id}] Search failed for '{term}': {e}")
            run_log["errors"].append(f"Search '{track_name}: {term}': {str(e)}")

    # ── Step 2: Auto-score new jobs ────────────────────────────────────────────
    if config.auto_score_new_jobs and all_created_ids:
        logger.info(f"[{user_id}] Auto-scoring {len(all_created_ids)} new jobs...")
        for job_id in all_created_ids:
            job = None
            try:
                job = storage.load_job(user_id, job_id)
                if not job or not config.allows_scheduled_processing(job) or not job.raw_jd or len(job.raw_jd.strip()) < 200:
                    continue

                score_result = scoring.score_job(job, user_id)
                job.set_model_score(score_result)
                job.update_status(JobStatus.SCORED)
                if score_result.recommended_lane:
                    job.market_lane = score_result.recommended_lane
                storage.save_job(user_id, job)

                run_log["scored"].append({
                    "id": job_id,
                    "title": job.title,
                    "company": job.company,
                    "total": score_result.total,
                })
                logger.info(
                    f"[{user_id}] Scored: {job.company} - {job.title} → {score_result.total}/10"
                )
            except quotas.QuotaExceededError as e:
                logger.info(f"[{user_id}] Stopping auto-scoring: {e}")
                run_log["errors"].append(str(e))
                break
            except Exception as e:
                logger.error(f"[{user_id}] Scoring failed for {job_id}: {e}", exc_info=True)
                job_label = f"{job.company} - {job.title}" if job else job_id
                run_log["errors"].append(f"Score {job_id} ({job_label}): {str(e)}")

    # ── Step 3: Auto-generate resume/cover letters for high scorers ────────────
    if config.auto_generate_above_threshold and all_created_ids:
        threshold = config.auto_generate_threshold
        logger.info(f"[{user_id}] Auto-generating for jobs scoring >= {threshold}...")
        resume_capped = False
        letter_capped = False

        for job_id in all_created_ids:
            if resume_capped and letter_capped:
                break
            job = None
            try:
                job = storage.load_job(user_id, job_id)
                if not job or not config.allows_scheduled_processing(job) or not job.score:
                    continue
                if job.effective_total < threshold:
                    continue

                # Generate tailored resume
                if not resume_capped:
                    try:
                        resume_text = scoring.generate_tailored_resume(job, user_id)
                        job.tailored_resume = resume_text
                        docx_path = docx_builder.generate_resume_docx(
                            resume_text, job.id, user_id, job.company, job.title
                        )
                        job.tailored_resume_docx = docx_path
                        storage.save_job(user_id, job)
                        logger.info(
                            f"[{user_id}] Generated resume for: {job.company} - {job.title}"
                        )
                    except quotas.QuotaExceededError as e:
                        logger.info(f"[{user_id}] Pausing auto-resume generation: {e}")
                        run_log["errors"].append(str(e))
                        resume_capped = True
                    except Exception as e:
                        logger.error(f"[{user_id}] Resume generation failed for {job_id}: {e}")
                        run_log["errors"].append(f"Resume {job_id}: {str(e)}")

                # Generate cover letters
                if not letter_capped:
                    try:
                        letters = scoring.generate_cover_letters(job, user_id)
                        job.cover_letters = letters
                        # Render the .docx files too: text alone isn't downloadable, so JobPilot would 404.
                        docx_builder.render_cover_letter_files(job, user_id, config)
                        storage.save_job(user_id, job)
                        logger.info(
                            f"[{user_id}] Generated cover letters for: {job.company} - {job.title}"
                        )
                    except quotas.QuotaExceededError as e:
                        logger.info(f"[{user_id}] Pausing auto-cover-letter generation: {e}")
                        run_log["errors"].append(str(e))
                        letter_capped = True
                    except Exception as e:
                        logger.error(f"[{user_id}] Cover letter gen failed for {job_id}: {e}")
                        run_log["errors"].append(f"Cover letter {job_id}: {str(e)}")

                run_log["generated"].append({
                    "id": job_id,
                    "title": job.title,
                    "company": job.company,
                    "total": job.effective_total,
                    "variant": job.score.recommended_resume if job.score else "base",
                })

            except Exception as e:
                logger.error(
                    f"[{user_id}] Generation pipeline failed for {job_id}: {e}", exc_info=True
                )
                job_label = f"{job.company} - {job.title}" if job else job_id
                run_log["errors"].append(f"Generate {job_id} ({job_label}): {str(e)}")

    # ── Step 4: Backfill resumes for scored jobs that missed step 3 ────────────
    # Step 3 only sees jobs created in this run; this catches jobs scored later (manual add,
    # intake, re-score). Capped so one run can't spend unbounded credits; the rest wait a day.
    if config.auto_generate_above_threshold:
        try:
            # With auto-approve on, fill at least as many jobs per night as may be approved per day.
            per_run = max(BACKFILL_PER_RUN, config.auto_approve_daily_cap) if config.auto_approve_enabled else BACKFILL_PER_RUN
            res = backfill.generate_missing(user_id, config.auto_generate_threshold, per_run, scheduled_config=config)
            run_log["backfilled"] = res["generated"]
            run_log["errors"].extend(f"Backfill {e}" for e in res["errors"])
            logger.info(f"[{user_id}] Backfilled {len(res['generated'])} resumes, {res['remaining']} remaining")
        except Exception as e:
            logger.error(f"[{user_id}] Resume backfill failed: {e}")
            run_log["errors"].append(f"Backfill: {e}")

    # ── Step 5: Research companies for high-scoring jobs ───────────────────────
    # Capped per run; the rest wait for the next one. Stops early if the search backend is down.
    if config.auto_research_enabled:
        try:
            res = research_batch.research_missing(
                user_id, config.auto_research_threshold, config.auto_research_daily_cap, scheduled_config=config)
            run_log["researched"] = res["researched"]
            run_log["errors"].extend(f"Research {e}" for e in res["errors"])
            if res["aborted"]:
                run_log["errors"].append(f"Research {res['aborted']}")
            logger.info(f"[{user_id}] Researched {len(res['researched'])} companies, {res['remaining']} remaining")
        except Exception as e:
            logger.error(f"[{user_id}] Company research failed: {e}")
            run_log["errors"].append(f"Research: {e}")

    # ── Step 5: Auto-approve jobs whose documents are ready (opt-in) ───────────
    try:
        res = auto_approve.run(user_id, config)
        run_log["auto_approved"] = res["approved"]
    except Exception as e:
        logger.error(f"[{user_id}] Auto-approve failed: {e}")
        run_log["errors"].append(f"Auto-approve: {e}")

    # ── Step 6: Mark applied jobs rejected from rejection emails in the inbox ──
    try:
        res = rejection_intake.run(user_id, config) if config.inbox_rejections_enabled else {"error": "disabled"}
        if not res.get("error"):
            run_log["inbox_rejections"] = [r["id"] for r in res["rejected"]]
    except Exception as e:
        logger.error(f"[{user_id}] Inbox rejection scan failed: {e}")
        run_log["errors"].append(f"Inbox rejections: {e}")

    run_log["finished_at"] = datetime.now(timezone.utc).isoformat()
    _save_run_log(run_log)

    total_new = sum(r["created"] for r in run_log["search_results"])
    logger.info(
        f"=== [{user_id}] Pipeline complete: {total_new} new, "
        f"{len(run_log['scored'])} scored, {len(run_log['generated'])} generated, "
        f"{len(run_log['errors'])} errors ==="
    )
    return run_log


def _save_run_log(run_log: dict):
    """Persist the run log."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    user_id = run_log.get("user_id", "unknown")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    log_path = LOG_DIR / f"run_{user_id}_{timestamp}.json"
    log_path.write_text(json.dumps(run_log, indent=2))

    # Keep only last 30 logs total
    logs = sorted(LOG_DIR.glob("run_*.json"), reverse=True)
    for old_log in logs[30:]:
        old_log.unlink()
