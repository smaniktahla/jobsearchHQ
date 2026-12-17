"""
JobSpy integration for Job Search Command Center.
Scrapes LinkedIn, Indeed, Glassdoor, Google, ZipRecruiter for job postings.
"""

import logging
import re
import math
import threading
import multiprocessing
from datetime import datetime
from urllib.parse import urlparse
import pandas as pd
from pydantic import BaseModel, PrivateAttr
from jobspy import scrape_jobs

from models import Job, JobStatus, MarketLane, IntakeSource
import company_site_search
import storage
import scoring

logger = logging.getLogger(__name__)


class JobSearchRequest(BaseModel):
    # Internal provenance is set by the scheduler, not by public search request JSON.
    _pipeline_id: str = PrivateAttr("")
    _pipeline_name: str = PrivateAttr("")
    _pipeline_resume_lane: str = PrivateAttr("")
    search_term: str
    location: str = ""
    sites: list[str] = ["indeed", "linkedin", "google"]
    # Company career pages to scrape (search_company_sites). Searched in addition to / instead of the boards.
    company_sites: list[company_site_search.CompanySiteRequest] = []
    results_wanted: int = 25
    hours_old: int = 72
    is_remote: bool = True
    # Work arrangement filter: subset of "remote" | "hybrid" | "onsite". Empty = fall back to
    # is_remote (legacy). ["remote"] alone means remote-only and is pushed down to the boards;
    # any other selection searches wide and filters results by detected arrangement.
    work_modes: list[str] = []
    job_type: str = ""  # fulltime, parttime, contract, internship, or empty for all
    distance: int = 50
    linkedin_fetch_description: bool = True
    country_indeed: str = "USA"
    auto_score: bool = False  # score jobs with full descriptions
    skip_existing: bool = True


def modes_from_flags(remote_only: bool, hybrid: bool, onsite: bool) -> list[str]:
    """Settings checkboxes -> work_modes. Remote-only is exclusive of the others."""
    if remote_only:
        return ["remote"]
    return [m for m, on in (("hybrid", hybrid), ("onsite", onsite)) if on]


def detect_work_mode(title: str, location: str, description: str, is_remote_flag: bool) -> str:
    """Best-effort arrangement from what the boards give us. 'remote' only comes from the
    board flag or title/location (descriptions mention 'remote' in unrelated ways)."""
    if re.search(r"\bhybrid\b", f"{title} {location} {description[:3000]}", re.I):
        return "hybrid"
    if is_remote_flag or re.search(r"\bremote\b", f"{title} {location}", re.I):
        return "remote"
    return "onsite"


class JobSearchResult(BaseModel):
    created: list[dict] = []
    skipped: list[dict] = []
    errors: list[dict] = []
    total_scraped: int = 0
    cancelled: bool = False


def find_existing(dedup_index: list[dict], title: str, company: str, url: str, ats_url: str = "") -> dict | None:
    """Check for duplicate by URL, ATS URL, or title+company against the dedup index
    (covers both active and archived jobs, without loading either)."""
    return storage.find_in_dedup_index(dedup_index, title, company, url, ats_url=ats_url)


MAX_SCRAPE_SECONDS = 600


def _scrape_cancellable(kwargs: dict, cancel: threading.Event, target=None):
    """scrape_jobs() in a child process so Stop can kill it. Returns the DataFrame, or None if cancelled."""
    import search_worker
    ctx = multiprocessing.get_context("spawn")
    recv, send = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=target or search_worker.scrape, args=(kwargs, send), daemon=True)
    proc.start()
    send.close()
    deadline = datetime.now().timestamp() + MAX_SCRAPE_SECONDS
    try:
        while True:
            if cancel.is_set():
                return None
            if recv.poll(0.5):
                kind, payload = recv.recv()
                if kind == "err":
                    raise RuntimeError(payload)
                return payload
            if not proc.is_alive() and not recv.poll():
                raise RuntimeError("search process exited unexpectedly")
            if datetime.now().timestamp() > deadline:
                raise RuntimeError(f"search timed out after {MAX_SCRAPE_SECONDS // 60} minutes")
    finally:
        if proc.is_alive():
            proc.terminate()
        proc.join(5)
        recv.close()


def run_search(req: JobSearchRequest, user_id: str, cancel: threading.Event | None = None) -> JobSearchResult:
    """Search company career pages (req.company_sites) and the job boards (req.sites) and import results.
    With a cancel event the board scrape runs in a killable child process and importing stops when set."""
    board_sites = [s for s in req.sites if s != "company_site"]
    result = JobSearchResult()

    if req.company_sites:
        company_result = company_site_search.search_company_sites(
            sites=req.company_sites,
            search_term=req.search_term,
            user_id=user_id,
            results_wanted=req.results_wanted,
            auto_score=req.auto_score,
            skip_existing=req.skip_existing,
            should_stop=(cancel.is_set if cancel is not None else None),
        )
        result.created.extend(company_result.get("created", []))
        result.skipped.extend(company_result.get("skipped", []))
        result.errors.extend(company_result.get("errors", []))
        result.total_scraped += company_result.get("total_scraped", 0)

    if cancel is not None and cancel.is_set():
        result.cancelled = True
        return result
    if not board_sites:
        return result

    boards = _run_board_search(req.model_copy(update={"sites": board_sites}), user_id, cancel)
    result.created.extend(boards.created)
    result.skipped.extend(boards.skipped)
    result.errors.extend(boards.errors)
    result.total_scraped += boards.total_scraped
    result.cancelled = boards.cancelled
    return result


def _board_issues(df) -> list[dict]:
    """Per-board failures/warnings python-jobspy >=1.4 records on the result's attrs, so a
    blocked or broken board is reported instead of looking like 'no jobs'."""
    out: list[dict] = []
    attrs = getattr(df, "attrs", None) or {}
    for site, msg in (attrs.get("errors") or {}).items():
        out.append({"error": f"{site}: {msg}"})
    for site, msgs in (attrs.get("warnings") or {}).items():
        msgs = [msgs] if isinstance(msgs, str) else list(msgs or [])
        if msgs:
            out.append({"error": f"{site}: {len(msgs)} warning(s), e.g. {msgs[0]}"})
    return out


def _cell_str(row, key: str, default: str = "") -> str:
    val = row.get(key)
    if val is None:
        return default
    if isinstance(val, float) and math.isnan(val):
        return default
    try:
        if pd.isna(val):
            return default
    except (TypeError, ValueError):
        pass
    s = str(val).strip()
    return default if s.lower() == "nan" else s


def _is_generic_remote_location(location: str) -> bool:
    return location.strip().lower() in {"", "remote", "usa", "us", "united states"}


def _build_scrape_kwargs(req: JobSearchRequest, sites: list[str], location: str, remote_only: bool) -> dict:
    kwargs = {
        "site_name": sites,
        "search_term": req.search_term,
        "location": location,
        "results_wanted": req.results_wanted,
        "hours_old": req.hours_old,
        "is_remote": remote_only,
        "distance": req.distance,
        "country_indeed": req.country_indeed,
        # python-jobspy >=1.2: fetch_description replaces linkedin_fetch_description and also
        # governs Glassdoor/ZipRecruiter descriptions. Field name kept for stored configs.
        "fetch_description": req.linkedin_fetch_description,
        "description_format": "markdown",
    }

    # Keep the legacy query for unfiltered Google searches. For a typed search,
    # let JobSpy build the query: an explicit google_search_term overrides its type filter.
    if "google" in sites and not req.job_type:
        remote_str = " remote" if remote_only else ""
        kwargs["google_search_term"] = f"{req.search_term}{remote_str} jobs near {location}"

    if req.job_type:
        kwargs["job_type"] = req.job_type
    return kwargs


def _run_board_search(req: JobSearchRequest, user_id: str, cancel: threading.Event | None = None) -> JobSearchResult:
    """The JobSpy board half of run_search (req.sites are boards only)."""

    remote_only = req.work_modes == ["remote"] or (not req.work_modes and req.is_remote)

    # Work around Indeed GraphQL returning 0 rows when python-jobspy combines a city/state
    # location radius with is_remote=True (Remote + MUST_NOT Hybrid). Searching Indeed with
    # location="" returns remote listings across country_indeed instead of an empty set.
    batches: list[tuple[list[str], str]] = []
    if remote_only and "indeed" in req.sites and not _is_generic_remote_location(req.location):
        batches.append((["indeed"], ""))
        other_sites = [s for s in req.sites if s != "indeed"]
        if other_sites:
            batches.append((other_sites, req.location))
    else:
        batches.append((list(req.sites), req.location))

    dfs: list[pd.DataFrame] = []
    issues: list[dict] = []
    for batch_sites, batch_location in batches:
        if cancel is not None and cancel.is_set():
            return JobSearchResult(cancelled=True)
        kwargs = _build_scrape_kwargs(req, batch_sites, batch_location, remote_only)
        logger.info(f"JobSpy search: sites={batch_sites}, term='{req.search_term}', location='{batch_location}'")
        try:
            batch_df = scrape_jobs(**kwargs) if cancel is None else _scrape_cancellable(kwargs, cancel)
        except Exception as e:
            logger.error(f"JobSpy scrape failed: {e}", exc_info=True)
            if len(batches) == 1:
                return JobSearchResult(errors=[{"error": f"Scrape failed: {str(e)}"}])
            issues.append({"error": f"{','.join(batch_sites)}: Scrape failed: {str(e)}"})
            continue
        if cancel is not None and cancel.is_set():
            return JobSearchResult(cancelled=True)
        issues.extend(_board_issues(batch_df))
        if batch_df is not None and not batch_df.empty:
            dfs.append(batch_df)

    if not dfs:
        logger.info("JobSpy returned 0 results")
        return JobSearchResult(total_scraped=0, errors=issues)

    df = dfs[0] if len(dfs) == 1 else pd.concat(dfs, ignore_index=True)

    # Log per-site breakdown
    if "site" in df.columns:
        site_counts = df["site"].value_counts().to_dict()
        logger.info(f"JobSpy results by site: {site_counts}")
    logger.info(f"JobSpy total results: {len(df)}")

    result = JobSearchResult(total_scraped=len(df), errors=issues)
    dedup_index = storage.load_dedup_index(user_id) if req.skip_existing else []

    for _, row in df.iterrows():
        if cancel is not None and cancel.is_set():
            result.cancelled = True
            break
        try:
            title = _cell_str(row, "title")
            company = _cell_str(row, "company")
            job_url = _cell_str(row, "job_url")
            job_url_direct = _cell_str(row, "job_url_direct")
            description = _cell_str(row, "description")
            site = _cell_str(row, "site")

            ats_url = ""
            if job_url_direct:
                parsed_direct = urlparse(job_url_direct)
                direct_host = (parsed_direct.hostname or "").lower()
                if parsed_direct.scheme in ("http", "https") and direct_host and not (
                    direct_host == "indeed.com" or direct_host.endswith(".indeed.com")
                ):
                    ats_url = job_url_direct

            if not title:
                continue

            # Some boards ignore unsupported filters. Reject an explicit mismatch;
            # unlabeled results can still be relevant if the board filtered upstream.
            raw_types = row.get("job_type")
            if isinstance(raw_types, str):
                raw_types = raw_types.split(",")
            board_types = (
                {re.sub(r"[\s_-]+", "", str(getattr(t, "value", t)).lower()) for t in raw_types}
                if isinstance(raw_types, (list, tuple)) else set()
            ) & {"fulltime", "parttime", "contract", "internship", "temporary", "volunteer", "perdiem"}
            if req.job_type and board_types and req.job_type not in board_types:
                result.skipped.append({"id": "", "title": title, "company": company, "reason": "job type mismatch"})
                continue

            # Skip duplicates
            if req.skip_existing:
                existing = find_existing(dedup_index, title, company, job_url, ats_url=ats_url) if ats_url else find_existing(dedup_index, title, company, job_url)
                if existing:
                    result.skipped.append({
                        "id": existing["id"],
                        "title": title,
                        "company": company,
                        "reason": "duplicate",
                    })
                    continue

            # Build location string (python-jobspy >=1.5 uses a single 'location' column)
            city = _cell_str(row, "city")
            state = _cell_str(row, "state")
            location_str = ", ".join(filter(None, [city, state])) or _cell_str(row, "location")

            # Work-arrangement filter (remote-only is already enforced by the boards)
            if req.work_modes and not remote_only:
                mode = detect_work_mode(title, location_str, description, bool(row.get("is_remote", False)))
                if mode not in req.work_modes:
                    result.skipped.append({"id": "", "title": title, "company": company, "reason": f"work mode: {mode}"})
                    continue

            is_remote = bool(row.get("is_remote", False))
            if is_remote and "remote" not in location_str.lower():
                location_str = f"{location_str} (Remote)" if location_str else "Remote"

            # Build pay range string
            pay_range = ""
            min_amt = row.get("min_amount")
            max_amt = row.get("max_amount")
            interval = _cell_str(row, "interval")
            currency = _cell_str(row, "currency", "USD")
            if min_amt and max_amt:
                try:
                    min_val = float(min_amt)
                    max_val = float(max_amt)
                    if math.isnan(min_val) or math.isnan(max_val):
                        raise ValueError("NaN")
                    if interval == "yearly":
                        pay_range = f"${min_val:,.0f} - ${max_val:,.0f}/year"
                    elif interval == "hourly":
                        pay_range = f"${min_val:.0f} - ${max_val:.0f}/hour"
                    else:
                        pay_range = f"${min_val:,.0f} - ${max_val:,.0f}"
                except (ValueError, TypeError):
                    pass

            # Build raw JD
            jd_parts = [description] if description and len(description) > 50 else []
            if not jd_parts:
                jd_parts = [
                    f"{title} at {company}",
                    f"Location: {location_str}" if location_str else "",
                    f"Pay: {pay_range}" if pay_range else "",
                ]
            raw_jd = "\n".join(p for p in jd_parts if p).strip()

            # Determine job type
            job_type_raw = _cell_str(row, "job_type").lower()

            # Build notes
            date_posted = ""
            if row.get("date_posted"):
                try:
                    date_posted = _cell_str(row, "date_posted")[:10]
                except Exception:
                    pass

            notes_parts = [f"Source: {site}"]
            if location_str:
                notes_parts.append(f"Location: {location_str}")
            if date_posted:
                notes_parts.append(f"Posted: {date_posted}")
            if job_type_raw:
                notes_parts.append(f"Type: {job_type_raw}")

            # Create the job
            job = Job(
                title=title,
                company=company,
                url=job_url,
                ats_url=ats_url,
                source=f"jobspy_{site}",
                intake_source=IntakeSource.API,
                search_pipeline_id=req._pipeline_id,
                search_pipeline_name=req._pipeline_name,
                search_pipeline_resume_lane=req._pipeline_resume_lane,
                search_term=req.search_term,
                raw_jd=raw_jd,
                pay_range=pay_range,
                market_lane=MarketLane.CONTRACT if job_type_raw == "contract" else MarketLane.CONTRACT,
                notes=" | ".join(notes_parts),
            )

            existing = storage.insert_or_existing(user_id, job, skip_existing=req.skip_existing)
            if existing:
                skipped.append({"id": existing.id, "title": job.title, "company": job.company, "reason": "duplicate"})
                continue
            dedup_index.append(storage.dedup_entry(job))

            score_val = None
            # Auto-score if requested and we have a real description
            if req.auto_score and len(raw_jd) > 200:
                try:
                    score_result = scoring.score_job(job, user_id)
                    job.set_model_score(score_result)
                    job.update_status(JobStatus.SCORED)
                    if score_result.recommended_lane:
                        job.market_lane = score_result.recommended_lane
                    storage.save_job(user_id, job)
                    score_val = score_result.total
                except Exception as e:
                    result.errors.append({
                        "title": title,
                        "company": company,
                        "error": f"scoring failed: {str(e)}",
                    })

            result.created.append({
                "id": job.id,
                "title": title,
                "company": company,
                "location": location_str,
                "pay_range": pay_range,
                "source": site,
                "has_description": len(raw_jd) > 200,
                "score": score_val,
            })

        except Exception as e:
            result.errors.append({
                "title": str(row.get("title", "?")),
                "company": str(row.get("company", "?")),
                "error": str(e),
            })

    return result
