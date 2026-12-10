"""
JobSpy and unified adapter integration for Job Search Command Center.
Supports permitted public ATS boards (Greenhouse, Lever, Ashby), public remote
feeds (Remotive, Arbeitnow, Himalayas), authorized REST APIs (USAJOBS, SerpApi
Google Jobs), company career sites, and JobSpy boards (Indeed, LinkedIn,
Glassdoor, Google, ZipRecruiter).
"""

import logging
import math
import multiprocessing
import re
import threading
import time
from datetime import datetime
import pandas as pd
from pydantic import BaseModel, Field, PrivateAttr
from jobspy import scrape_jobs

from models import Job, JobStatus, MarketLane, IntakeSource
import company_site_search
import ingestion
from ingestion.models import AdapterRunSummary, FailureCategory
import storage
import scoring

logger = logging.getLogger(__name__)

_BROAD_REMOTE_LOCATIONS = {"", "remote", "usa", "united states", "us", "anywhere"}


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
    # Optional per-request ATS board overrides: {"greenhouse": ["stripe"], "lever": ["palantir"], "ashby": ["openai"]}
    ats_boards: dict[str, list[str]] = Field(default_factory=dict)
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
    adapter_runs: list[dict] = []


def find_existing(
    dedup_index: list[dict],
    title: str,
    company: str,
    url: str,
    *,
    ats_url: str = "",
    requisition_id: str = "",
) -> dict | None:
    """Check for duplicate by URL, ATS URL, requisition ID, or title+company against
    the dedup index (covers both active and archived jobs, without loading either)."""
    return storage.find_in_dedup_index(
        dedup_index,
        title,
        company,
        url,
        ats_url=ats_url,
        requisition_id=requisition_id,
    )


def _clean_cell(val) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and math.isnan(val):
        return ""
    text = str(val).strip()
    return "" if text.lower() in ("nan", "none") else text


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


def _run_permitted_adapter(
    adapter_name: str,
    req: JobSearchRequest,
    user_id: str,
    config,
    dedup_index: list[dict],
    cancel: threading.Event | None = None,
    *,
    report_name: str | None = None,
) -> JobSearchResult:
    """Run one SourceAdapter through the shared fetch -> filter -> dedup -> persist -> health pipeline."""
    adapter = ingestion.get_adapter(adapter_name)
    if adapter is None:
        return JobSearchResult(errors=[{"error": f"{adapter_name}: unknown adapter"}])

    started = time.monotonic()
    jobs, adapter_errors = adapter.fetch(req, config=config, cancel=cancel)
    if cancel is not None and cancel.is_set():
        return JobSearchResult(cancelled=True)

    # Server-filtered APIs (USAJOBS, SerpApi Google Jobs) already apply the search query;
    # still enforce expiration, work_mode, job_type, and dedup uniformly.
    apply_term_filter = adapter_name not in ("usajobs", "google_serpapi")
    apply_hours_filter = adapter_name not in ("google_serpapi",)

    imported = ingestion.import_normalized_jobs(
        jobs,
        req=req,
        user_id=user_id,
        dedup_index=dedup_index,
        cancel=cancel,
        apply_term_filter=apply_term_filter,
        apply_hours_filter=apply_hours_filter,
    )
    duration_ms = int((time.monotonic() - started) * 1000)

    error_dicts: list[dict] = list(imported["errors"])
    for err in adapter_errors:
        error_dicts.append({
            "source": err.source,
            "category": err.category.value,
            "error": f"{err.source}: {err.message}",
            "remediation": err.remediation,
        })

    # If every sub-board failed (no jobs fetched and errors present), mark run failed.
    primary_err = adapter_errors[0] if adapter_errors else None
    run_ok = (not adapter_errors) or len(jobs) > 0
    summary = AdapterRunSummary(
        adapter=report_name or adapter_name,
        ok=run_ok,
        failure_category=FailureCategory.NONE if run_ok else (primary_err.category if primary_err else FailureCategory.UNKNOWN),
        error_message="" if run_ok else (primary_err.message if primary_err else ""),
        remediation="" if run_ok else (primary_err.remediation if primary_err else ""),
        http_status=None if run_ok else (primary_err.http_status if primary_err else None),
        fetched=len(jobs),
        matched=imported["matched"],
        created=len(imported["created"]),
        skipped_duplicate=imported["skipped_duplicate"],
        skipped_expired=imported["skipped_expired"],
        skipped_filter=imported["skipped_filter"],
        latest_job_posted_at=imported["latest_job_posted_at"],
        duration_ms=duration_ms,
    )
    ingestion.record_adapter_run(user_id, summary, config=config)

    return JobSearchResult(
        created=imported["created"],
        skipped=imported["skipped"],
        errors=error_dicts,
        total_scraped=len(jobs),
        cancelled=bool(cancel is not None and cancel.is_set()),
        adapter_runs=[summary.model_dump(mode="json")],
    )


def run_search(req: JobSearchRequest, user_id: str, cancel: threading.Event | None = None) -> JobSearchResult:
    """Search company career pages (req.company_sites), permitted public ATS/feed adapters,
    and JobSpy boards (req.sites), then import and record health telemetry.
    With a cancel event the JobSpy board scrape runs in a killable child process and importing stops when set."""
    raw_sites = [s.strip().lower() for s in req.sites if s and s.strip() and s.strip().lower() != "company_site"]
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
    if not raw_sites:
        return result

    config = storage.load_config(user_id, initialize=False)
    serpapi_adapter = ingestion.get_adapter("google_serpapi")
    serpapi_ready = bool(serpapi_adapter and serpapi_adapter.is_configured(config)[0])

    adapter_sites: list[tuple[str, str]] = []  # (registry_name, report_name)
    board_sites: list[str] = []
    for s in raw_sites:
        if s == "google" and serpapi_ready:
            adapter_sites.append(("google_serpapi", "google"))
        elif ingestion.get_adapter(s) is not None:
            adapter_sites.append((s, s))
        else:
            board_sites.append(s)

    if adapter_sites:
        dedup_index = storage.load_dedup_index(user_id) if req.skip_existing else []
        for reg_name, rep_name in adapter_sites:
            if cancel is not None and cancel.is_set():
                result.cancelled = True
                return result
            sub = _run_permitted_adapter(
                reg_name,
                req,
                user_id,
                config,
                dedup_index,
                cancel=cancel,
                report_name=rep_name,
            )
            result.created.extend(sub.created)
            result.skipped.extend(sub.skipped)
            result.errors.extend(sub.errors)
            result.total_scraped += sub.total_scraped
            result.adapter_runs.extend(sub.adapter_runs)
            if sub.cancelled:
                result.cancelled = True
                return result

    if not board_sites:
        return result

    boards = _run_board_search(req.model_copy(update={"sites": board_sites}), user_id, cancel)
    result.created.extend(boards.created)
    result.skipped.extend(boards.skipped)
    result.errors.extend(boards.errors)
    result.total_scraped += boards.total_scraped
    result.adapter_runs.extend(boards.adapter_runs)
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


def _needs_indeed_remote_location_fix(sites: list[str], location: str, remote_only: bool) -> bool:
    """python-jobspy==1.5.0 intersects Indeed's city-radius location with DSQF7 (Remote)
    + MUST_NOT PAXZC (Hybrid), which silently returns 0 rows. Clearing city location for
    remote-only Indeed searches restores nationwide US remote results within country_indeed."""
    return (
        remote_only
        and "indeed" in sites
        and (location or "").strip().lower() not in _BROAD_REMOTE_LOCATIONS
    )


def _merge_dataframes(dfs: list[pd.DataFrame]) -> pd.DataFrame:
    valid = [d for d in dfs if d is not None]
    merged_errors: dict[str, str] = {}
    merged_warnings: dict[str, list[str]] = {}
    for d in valid:
        attrs = getattr(d, "attrs", None) or {}
        for k, v in (attrs.get("errors") or {}).items():
            merged_errors[k] = v
        for k, v in (attrs.get("warnings") or {}).items():
            vals = [v] if isinstance(v, str) else list(v or [])
            merged_warnings.setdefault(k, []).extend(vals)
    non_empty = [d for d in valid if not d.empty]
    merged = pd.concat(non_empty, ignore_index=True) if non_empty else pd.DataFrame()
    merged.attrs = {"errors": merged_errors, "warnings": merged_warnings}
    return merged


def _build_jobspy_kwargs(req: JobSearchRequest, sites: list[str], location: str, remote_only: bool) -> dict:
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
        loc = (location or "").strip()
        kwargs["google_search_term"] = (
            f"{req.search_term}{remote_str} jobs near {loc}" if loc else f"{req.search_term}{remote_str} jobs"
        )

    if req.job_type:
        kwargs["job_type"] = req.job_type

    return kwargs


def _record_board_health(
    user_id: str,
    sites: list[str],
    df,
    *,
    created_by_site: dict[str, int],
    dupes_by_site: dict[str, int],
    filter_skipped_by_site: dict[str, int],
    latest_posted_by_site: dict[str, str],
    duration_ms: int,
    fatal_error: str = "",
) -> list[dict]:
    attrs = getattr(df, "attrs", None) or {}
    errors_map = attrs.get("errors") or {}
    warnings_map = attrs.get("warnings") or {}
    fetched_by_site: dict[str, int] = {}
    if df is not None and not df.empty and "site" in df.columns:
        fetched_by_site = {str(k).strip().lower(): int(v) for k, v in df["site"].value_counts().to_dict().items()}

    summaries: list[dict] = []
    config = storage.load_config(user_id, initialize=False)
    for raw_site in sites:
        site = raw_site.strip().lower()
        fetched = fetched_by_site.get(site, 0)
        raw_err = errors_map.get(site) or fatal_error
        raw_warns = warnings_map.get(site) or []
        warns = [raw_warns] if isinstance(raw_warns, str) else list(raw_warns)

        if raw_err:
            classified = ingestion.classify_jobspy_issue(site, str(raw_err))
            summary = AdapterRunSummary(
                adapter=site,
                ok=False,
                failure_category=classified.category,
                error_message=classified.message,
                remediation=classified.remediation,
                http_status=classified.http_status,
                fetched=fetched,
                matched=fetched,
                created=created_by_site.get(site, 0),
                skipped_duplicate=dupes_by_site.get(site, 0),
                skipped_filter=filter_skipped_by_site.get(site, 0),
                latest_job_posted_at=latest_posted_by_site.get(site, ""),
                duration_ms=duration_ms,
            )
        elif fetched == 0 and warns and any("429" in str(w) for w in warns):
            classified = ingestion.classify_jobspy_issue(site, str(warns[0]))
            summary = AdapterRunSummary(
                adapter=site,
                ok=False,
                failure_category=classified.category,
                error_message=classified.message,
                remediation=classified.remediation,
                http_status=classified.http_status,
                fetched=0,
                duration_ms=duration_ms,
            )
        else:
            summary = AdapterRunSummary(
                adapter=site,
                ok=True,
                failure_category=FailureCategory.NONE,
                fetched=fetched,
                matched=fetched,
                created=created_by_site.get(site, 0),
                skipped_duplicate=dupes_by_site.get(site, 0),
                skipped_filter=filter_skipped_by_site.get(site, 0),
                latest_job_posted_at=latest_posted_by_site.get(site, ""),
                duration_ms=duration_ms,
            )

        ingestion.record_adapter_run(user_id, summary, config=config)
        summaries.append(summary.model_dump(mode="json"))
    return summaries


def _run_board_search(req: JobSearchRequest, user_id: str, cancel: threading.Event | None = None) -> JobSearchResult:
    """The JobSpy board half of run_search (req.sites are boards only)."""
    started = time.monotonic()
    remote_only = req.work_modes == ["remote"] or (not req.work_modes and req.is_remote)

    def _invoke(kwargs: dict):
        return scrape_jobs(**kwargs) if cancel is None else _scrape_cancellable(kwargs, cancel)

    logger.info(f"JobSpy search: sites={req.sites}, term='{req.search_term}', location='{req.location}'")
    try:
        if _needs_indeed_remote_location_fix(req.sites, req.location, remote_only):
            other_sites = [s for s in req.sites if s != "indeed"]
            dfs: list[pd.DataFrame] = []
            indeed_kwargs = _build_jobspy_kwargs(req, ["indeed"], "", remote_only)
            logger.info(
                "Indeed remote-only search: omitting city location '%s' (country_indeed=%s) "
                "to avoid empty city+remote GraphQL filter intersection",
                req.location,
                req.country_indeed,
            )
            df_indeed = _invoke(indeed_kwargs)
            if cancel is not None and cancel.is_set():
                return JobSearchResult(cancelled=True)
            if df_indeed is not None:
                dfs.append(df_indeed)
            if other_sites:
                other_kwargs = _build_jobspy_kwargs(req, other_sites, req.location, remote_only)
                df_other = _invoke(other_kwargs)
                if cancel is not None and cancel.is_set():
                    return JobSearchResult(cancelled=True)
                if df_other is not None:
                    dfs.append(df_other)
            df = _merge_dataframes(dfs) if dfs else pd.DataFrame()
        else:
            kwargs = _build_jobspy_kwargs(req, req.sites, req.location, remote_only)
            df = _invoke(kwargs)
    except Exception as e:
        logger.error(f"JobSpy scrape failed: {e}", exc_info=True)
        duration_ms = int((time.monotonic() - started) * 1000)
        summaries = _record_board_health(
            user_id,
            req.sites,
            None,
            created_by_site={},
            dupes_by_site={},
            filter_skipped_by_site={},
            latest_posted_by_site={},
            duration_ms=duration_ms,
            fatal_error=str(e),
        )
        return JobSearchResult(errors=[{"error": f"Scrape failed: {str(e)}"}], adapter_runs=summaries)

    if cancel is not None and cancel.is_set():
        return JobSearchResult(cancelled=True)

    issues = _board_issues(df)
    if df is None or df.empty:
        logger.info("JobSpy returned 0 results")
        duration_ms = int((time.monotonic() - started) * 1000)
        summaries = _record_board_health(
            user_id,
            req.sites,
            df,
            created_by_site={},
            dupes_by_site={},
            filter_skipped_by_site={},
            latest_posted_by_site={},
            duration_ms=duration_ms,
        )
        return JobSearchResult(total_scraped=0, errors=issues, adapter_runs=summaries)

    # Log per-site breakdown
    if "site" in df.columns:
        site_counts = df["site"].value_counts().to_dict()
        logger.info(f"JobSpy results by site: {site_counts}")
    logger.info(f"JobSpy total results: {len(df)}")

    result = JobSearchResult(total_scraped=len(df), errors=issues)
    dedup_index = storage.load_dedup_index(user_id) if req.skip_existing else []

    created_by_site: dict[str, int] = {}
    dupes_by_site: dict[str, int] = {}
    filter_skipped_by_site: dict[str, int] = {}
    latest_posted_by_site: dict[str, str] = {}

    for _, row in df.iterrows():
        if cancel is not None and cancel.is_set():
            result.cancelled = True
            break
        try:
            title = _clean_cell(row.get("title", ""))
            company = _clean_cell(row.get("company", ""))
            job_url = _clean_cell(row.get("job_url", ""))
            ats_url = _clean_cell(row.get("job_url_direct", ""))
            if ats_url == job_url:
                ats_url = ""
            description = _clean_cell(row.get("description", ""))
            site = _clean_cell(row.get("site", "")).lower()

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
                filter_skipped_by_site[site] = filter_skipped_by_site.get(site, 0) + 1
                result.skipped.append({"id": "", "title": title, "company": company, "reason": "job type mismatch"})
                continue

            # Skip duplicates
            if req.skip_existing:
                existing = find_existing(dedup_index, title, company, job_url, ats_url=ats_url)
                if existing:
                    dupes_by_site[site] = dupes_by_site.get(site, 0) + 1
                    result.skipped.append({
                        "id": existing["id"],
                        "title": title,
                        "company": company,
                        "reason": "duplicate",
                    })
                    continue

            # Work-arrangement filter (remote-only is already enforced by the boards)
            if req.work_modes and not remote_only:
                _c = _clean_cell(row.get("city", ""))
                _st = _clean_cell(row.get("state", ""))
                mode = detect_work_mode(title, f"{_c} {_st}", description, bool(row.get("is_remote", False)))
                if mode not in req.work_modes:
                    filter_skipped_by_site[site] = filter_skipped_by_site.get(site, 0) + 1
                    result.skipped.append({"id": "", "title": title, "company": company, "reason": f"work mode: {mode}"})
                    continue

            # Build location string
            city = _clean_cell(row.get("city", ""))
            state = _clean_cell(row.get("state", ""))
            location_str = ", ".join(filter(None, [city, state]))
            is_remote = bool(row.get("is_remote", False))
            if is_remote:
                location_str = f"{location_str} (Remote)" if location_str else "Remote"

            # Build pay range string
            pay_range = ""
            min_amt = row.get("min_amount")
            max_amt = row.get("max_amount")
            interval = _clean_cell(row.get("interval", ""))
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
            job_type_raw = _clean_cell(row.get("job_type", "")).lower()

            # Build notes
            date_posted = ""
            raw_date = row.get("date_posted")
            if raw_date and _clean_cell(raw_date):
                try:
                    date_posted = str(raw_date)[:10]
                    if date_posted > latest_posted_by_site.get(site, ""):
                        latest_posted_by_site[site] = date_posted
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
            is_contract = "contract" in board_types or "contract" in job_type_raw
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
                raw_jd=raw_jd,
                pay_range=pay_range,
                market_lane=MarketLane.CONTRACT if is_contract else MarketLane.W2_SNIPER,
                notes=" | ".join(notes_parts),
            )

            storage.save_job(user_id, job)
            dedup_index.append(storage.dedup_entry(job))
            created_by_site[site] = created_by_site.get(site, 0) + 1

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

    duration_ms = int((time.monotonic() - started) * 1000)
    result.adapter_runs = _record_board_health(
        user_id,
        req.sites,
        df,
        created_by_site=created_by_site,
        dupes_by_site=dupes_by_site,
        filter_skipped_by_site=filter_skipped_by_site,
        latest_posted_by_site=latest_posted_by_site,
        duration_ms=duration_ms,
    )
    return result
