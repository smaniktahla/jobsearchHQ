"""Permitted public ATS, remote feed, and authorized REST job ingestion adapters.

Every adapter implements SourceAdapter (ingestion/base.py) and uses only official
public JSON endpoints or authorized API keys. Zero anti-bot/CAPTCHA bypassing.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from ingestion.base import (
    SourceAdapter,
    detect_work_mode,
    format_pay_range,
    normalize_html_to_text,
    normalize_job_type,
    parse_iso_datetime,
)
from ingestion.http_client import DEFAULT_USER_AGENT, request_with_backoff
from ingestion.models import AdapterError, FailureCategory, NormalizedJob

logger = logging.getLogger(__name__)

# Curated, live-verified public ATS board slugs spanning remote, enterprise tech,
# data/BI, AI/DevOps, and defense/govtech. Overridable via AppConfig.ats_boards
# or JobSearchRequest.ats_boards.
DEFAULT_ATS_BOARDS: dict[str, list[str]] = {
    "greenhouse": [
        "databricks",
        "anthropic",
        "stripe",
        "cloudflare",
        "gitlab",
        "elastic",
        "fivetran",
        "grafanalabs",
        "datadog",
        "andurilindustries",
    ],
    "lever": [
        "palantir",
        "veeva",
        "zoox",
        "coupa",
        "outreach",
    ],
    "ashby": [
        "openai",
        "snowflake",
        "cohere",
        "perplexity",
        "supabase",
        "modal",
        "hex",
        "ramp",
        "vanta",
    ],
}


def _display_company_from_slug(slug: str) -> str:
    cleaned = re.sub(r"[-_]+", " ", (slug or "").strip())
    return cleaned.title() if cleaned else ""


def _resolve_ats_boards(ats_name: str, req: Any, config: Any) -> list[str]:
    """Resolve board tokens: request override -> user config -> curated defaults."""
    req_boards = getattr(req, "ats_boards", None) or {}
    if isinstance(req_boards, dict) and ats_name in req_boards:
        tokens = [str(t).strip() for t in req_boards[ats_name] if str(t).strip()]
        if tokens:
            return list(dict.fromkeys(tokens))
    cfg_boards = getattr(config, "ats_boards", None) or {}
    if isinstance(cfg_boards, dict) and ats_name in cfg_boards:
        tokens = [str(t).strip() for t in cfg_boards[ats_name] if str(t).strip()]
        if tokens:
            return list(dict.fromkeys(tokens))
    return list(DEFAULT_ATS_BOARDS.get(ats_name, []))


def _http_client(timeout: float = 20.0, headers: dict[str, str] | None = None) -> httpx.Client:
    merged = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"}
    if headers:
        merged.update(headers)
    return httpx.Client(follow_redirects=True, timeout=timeout, headers=merged)


def parse_ats_board_url(url: str) -> tuple[str, str] | None:
    """Detect Greenhouse, Lever, or Ashby board URLs and return (ats_name, board_token)."""
    raw = (url or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = parsed.netloc.lower()
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return None

    # boards.greenhouse.io/{token}, job-boards.greenhouse.io/{token}, boards-api.greenhouse.io/v1/boards/{token}/jobs
    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io"):
        if parts[0] == "embed":
            return None
        return ("greenhouse", parts[0])
    if host == "boards-api.greenhouse.io" and len(parts) >= 3 and parts[1] == "boards":
        return ("greenhouse", parts[2])

    # jobs.lever.co/{company}, jobs.eu.lever.co/{company}, api.lever.co/v0/postings/{company}
    if host in ("jobs.lever.co", "jobs.eu.lever.co"):
        return ("lever", parts[0])
    if host == "api.lever.co" and len(parts) >= 3 and parts[1] == "postings":
        return ("lever", parts[2])

    # jobs.ashbyhq.com/{company}, api.ashbyhq.com/posting-api/job-board/{company}
    if host == "jobs.ashbyhq.com":
        return ("ashby", parts[0])
    if host == "api.ashbyhq.com" and len(parts) >= 3 and parts[1] == "job-board":
        return ("ashby", parts[2])

    return None


# ── Greenhouse Public Job Board API ────────────────────────────────────────────


def _parse_greenhouse_payload(payload: dict, board_token: str, company_override: str = "") -> list[NormalizedJob]:
    jobs: list[NormalizedJob] = []
    default_company = company_override.strip() or _display_company_from_slug(board_token)
    for item in payload.get("jobs") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        company = str(item.get("company_name") or "").strip() or default_company
        loc_obj = item.get("location")
        location = str(loc_obj.get("name") if isinstance(loc_obj, dict) else loc_obj or "").strip()
        url = str(item.get("absolute_url") or "").strip()
        description = normalize_html_to_text(str(item.get("content") or ""))
        req_id = str(item.get("requisition_id") or item.get("internal_job_id") or item.get("id") or "").strip()
        posted_dt = parse_iso_datetime(item.get("first_published") or item.get("updated_at"))
        date_posted = posted_dt.isoformat() if posted_dt else ""
        deadline_dt = parse_iso_datetime(item.get("application_deadline"))
        expires_at = deadline_dt.isoformat() if deadline_dt else ""

        mode = detect_work_mode(title, location, description, is_remote_flag="remote" in location.lower())
        jobs.append(
            NormalizedJob(
                title=title,
                company=company,
                url=url,
                ats_url=url,
                source="ats_greenhouse",
                adapter_name="greenhouse",
                description=description,
                location=location,
                work_mode=mode,
                is_remote=(mode == "remote"),
                job_type="",
                date_posted=date_posted,
                expires_at=expires_at,
                requisition_id=req_id,
                source_attribution=f"Greenhouse Public API ({board_token})",
            )
        )
    return jobs


class GreenhouseAdapter(SourceAdapter):
    """Official Greenhouse Job Board API (boards-api.greenhouse.io/v1/boards/{token}/jobs)."""

    name = "greenhouse"
    display_name = "Greenhouse Public ATS"
    access_method = "public_ats_api"
    source_prefix = "ats_greenhouse"
    permitted = True
    requires_credentials = False

    def fetch_board(
        self,
        client: httpx.Client,
        board_token: str,
        company_override: str = "",
    ) -> tuple[list[NormalizedJob], AdapterError | None]:
        url = f"https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs"
        resp, err = request_with_backoff(
            client, "GET", url, source=f"greenhouse:{board_token}", params={"content": "true"}
        )
        if err or resp is None:
            return [], err
        try:
            payload = resp.json()
        except ValueError as exc:
            return [], AdapterError(
                source=f"greenhouse:{board_token}",
                category=FailureCategory.PARSE_ERROR,
                message=f"Invalid JSON from Greenhouse board '{board_token}': {exc}",
            )
        if not isinstance(payload, dict):
            return [], AdapterError(
                source=f"greenhouse:{board_token}",
                category=FailureCategory.PARSE_ERROR,
                message=f"Unexpected payload shape from Greenhouse board '{board_token}'",
            )
        return _parse_greenhouse_payload(payload, board_token, company_override), None

    def fetch(
        self,
        req: Any,
        config: Any = None,
        cancel: threading.Event | None = None,
    ) -> tuple[list[NormalizedJob], list[AdapterError]]:
        boards = _resolve_ats_boards(self.name, req, config)
        if not boards:
            return [], [
                AdapterError(
                    source=self.name,
                    category=FailureCategory.CONFIG_ERROR,
                    message="No Greenhouse board tokens configured",
                    remediation="Configure ats_boards.greenhouse with one or more company slugs.",
                )
            ]
        all_jobs: list[NormalizedJob] = []
        errors: list[AdapterError] = []
        with _http_client() as client:
            for token in boards:
                if cancel is not None and cancel.is_set():
                    break
                jobs, err = self.fetch_board(client, token)
                if err:
                    errors.append(err)
                else:
                    all_jobs.extend(jobs)
        return all_jobs, errors


# ── Lever Public Postings API ──────────────────────────────────────────────────


def _parse_lever_payload(payload: list, company_slug: str, company_override: str = "") -> list[NormalizedJob]:
    jobs: list[NormalizedJob] = []
    company = company_override.strip() or _display_company_from_slug(company_slug)
    for item in payload:
        if not isinstance(item, dict):
            continue
        title = str(item.get("text") or "").strip()
        if not title:
            continue
        cats = item.get("categories") if isinstance(item.get("categories"), dict) else {}
        location = str(cats.get("location") or "").strip()
        all_locs = cats.get("allLocations")
        if not location and isinstance(all_locs, list):
            location = ", ".join(str(x).strip() for x in all_locs if str(x).strip())
        commitment = str(cats.get("commitment") or "").strip()
        workplace = str(item.get("workplaceType") or "").strip().lower()
        hosted_url = str(item.get("hostedUrl") or "").strip()
        apply_url = str(item.get("applyUrl") or hosted_url).strip()

        parts: list[str] = []
        for field in ("openingPlain", "descriptionPlain", "descriptionBodyPlain"):
            val = str(item.get(field) or "").strip()
            if val and val not in parts:
                parts.append(val)
        for lst in item.get("lists") or []:
            if isinstance(lst, dict):
                hdr = str(lst.get("text") or "").strip()
                content = normalize_html_to_text(str(lst.get("content") or ""))
                if hdr or content:
                    parts.append(f"{hdr}\n{content}".strip())
        addl = str(item.get("additionalPlain") or "").strip()
        if addl:
            parts.append(addl)
        description = "\n\n".join(parts).strip()
        if not description:
            description = normalize_html_to_text(str(item.get("description") or ""))
        description = normalize_html_to_text(description)

        posted_dt = parse_iso_datetime(item.get("createdAt"))
        date_posted = posted_dt.isoformat() if posted_dt else ""
        is_remote_flag = workplace == "remote" or "remote" in location.lower()
        if workplace in ("remote", "hybrid", "onsite"):
            mode = workplace
        else:
            mode = detect_work_mode(title, location, description, is_remote_flag=is_remote_flag)

        tags = [str(cats[k]).strip() for k in ("department", "team") if cats.get(k)]
        jobs.append(
            NormalizedJob(
                title=title,
                company=company,
                url=hosted_url or apply_url,
                ats_url=apply_url or hosted_url,
                source="ats_lever",
                adapter_name="lever",
                description=description,
                location=location,
                work_mode=mode,
                is_remote=(mode == "remote"),
                job_type=normalize_job_type(commitment),
                date_posted=date_posted,
                requisition_id=str(item.get("id") or "").strip(),
                source_attribution=f"Lever Public API ({company_slug})",
                tags=tags,
            )
        )
    return jobs


class LeverAdapter(SourceAdapter):
    """Official Lever Postings API (api.lever.co/v0/postings/{company}?mode=json)."""

    name = "lever"
    display_name = "Lever Public ATS"
    access_method = "public_ats_api"
    source_prefix = "ats_lever"
    permitted = True
    requires_credentials = False

    def fetch_board(
        self,
        client: httpx.Client,
        company_slug: str,
        company_override: str = "",
    ) -> tuple[list[NormalizedJob], AdapterError | None]:
        url = f"https://api.lever.co/v0/postings/{company_slug}"
        resp, err = request_with_backoff(
            client, "GET", url, source=f"lever:{company_slug}", params={"mode": "json"}
        )
        if err or resp is None:
            return [], err
        try:
            payload = resp.json()
        except ValueError as exc:
            return [], AdapterError(
                source=f"lever:{company_slug}",
                category=FailureCategory.PARSE_ERROR,
                message=f"Invalid JSON from Lever board '{company_slug}': {exc}",
            )
        if not isinstance(payload, list):
            return [], AdapterError(
                source=f"lever:{company_slug}",
                category=FailureCategory.PARSE_ERROR,
                message=f"Unexpected payload shape from Lever board '{company_slug}'",
            )
        return _parse_lever_payload(payload, company_slug, company_override), None

    def fetch(
        self,
        req: Any,
        config: Any = None,
        cancel: threading.Event | None = None,
    ) -> tuple[list[NormalizedJob], list[AdapterError]]:
        boards = _resolve_ats_boards(self.name, req, config)
        if not boards:
            return [], [
                AdapterError(
                    source=self.name,
                    category=FailureCategory.CONFIG_ERROR,
                    message="No Lever company slugs configured",
                    remediation="Configure ats_boards.lever with one or more company slugs.",
                )
            ]
        all_jobs: list[NormalizedJob] = []
        errors: list[AdapterError] = []
        with _http_client() as client:
            for slug in boards:
                if cancel is not None and cancel.is_set():
                    break
                jobs, err = self.fetch_board(client, slug)
                if err:
                    errors.append(err)
                else:
                    all_jobs.extend(jobs)
        return all_jobs, errors


# ── Ashby Public Job Board API ─────────────────────────────────────────────────


def _extract_ashby_compensation(comp: Any) -> str:
    if not isinstance(comp, dict):
        return ""
    for key in ("scrapeableCompensationSalarySummary", "compensationTierSummary"):
        val = str(comp.get(key) or "").strip()
        if val:
            return val
    for component in comp.get("summaryComponents") or []:
        if isinstance(component, dict) and str(component.get("compensationType") or "").lower() == "salary":
            formatted = format_pay_range(
                component.get("minValue"),
                component.get("maxValue"),
                str(component.get("interval") or "yearly"),
                str(component.get("currencyCode") or "USD"),
            )
            if formatted:
                return formatted
    return ""


def _parse_ashby_payload(payload: dict, company_slug: str, company_override: str = "") -> list[NormalizedJob]:
    jobs: list[NormalizedJob] = []
    company = company_override.strip() or _display_company_from_slug(company_slug)
    for item in payload.get("jobs") or []:
        if not isinstance(item, dict):
            continue
        if item.get("isListed") is False:
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        location = str(item.get("location") or "").strip()
        secondary = item.get("secondaryLocations") or []
        if isinstance(secondary, list) and secondary:
            sec_names = [
                str(s.get("location") if isinstance(s, dict) else s).strip()
                for s in secondary
            ]
            sec_names = [s for s in sec_names if s and s != location]
            if sec_names:
                location = "; ".join([location, *sec_names[:2]]) if location else "; ".join(sec_names[:2])

        job_url = str(item.get("jobUrl") or "").strip()
        apply_url = str(item.get("applyUrl") or job_url).strip()
        description = str(item.get("descriptionPlain") or "").strip()
        if not description:
            description = normalize_html_to_text(str(item.get("descriptionHtml") or ""))
        else:
            description = normalize_html_to_text(description)

        workplace = str(item.get("workplaceType") or "").strip().lower()
        is_remote_flag = bool(item.get("isRemote")) or workplace == "remote" or "remote" in location.lower()
        if workplace in ("remote", "hybrid", "onsite"):
            mode = workplace
        else:
            mode = detect_work_mode(title, location, description, is_remote_flag=is_remote_flag)

        posted_dt = parse_iso_datetime(item.get("publishedAt"))
        date_posted = posted_dt.isoformat() if posted_dt else ""
        tags = [str(item[k]).strip() for k in ("department", "team") if item.get(k)]

        jobs.append(
            NormalizedJob(
                title=title,
                company=company,
                url=job_url or apply_url,
                ats_url=apply_url or job_url,
                source="ats_ashby",
                adapter_name="ashby",
                description=description,
                location=location,
                work_mode=mode,
                is_remote=(mode == "remote"),
                job_type=normalize_job_type(item.get("employmentType")),
                pay_range=_extract_ashby_compensation(item.get("compensation")),
                date_posted=date_posted,
                requisition_id=str(item.get("id") or "").strip(),
                source_attribution=f"Ashby Public API ({company_slug})",
                tags=tags,
            )
        )
    return jobs


class AshbyAdapter(SourceAdapter):
    """Official Ashby Public Job Board API (api.ashbyhq.com/posting-api/job-board/{company})."""

    name = "ashby"
    display_name = "Ashby Public ATS"
    access_method = "public_ats_api"
    source_prefix = "ats_ashby"
    permitted = True
    requires_credentials = False

    def fetch_board(
        self,
        client: httpx.Client,
        company_slug: str,
        company_override: str = "",
    ) -> tuple[list[NormalizedJob], AdapterError | None]:
        url = f"https://api.ashbyhq.com/posting-api/job-board/{company_slug}"
        resp, err = request_with_backoff(
            client,
            "GET",
            url,
            source=f"ashby:{company_slug}",
            params={"includeCompensation": "true"},
        )
        if err or resp is None:
            return [], err
        try:
            payload = resp.json()
        except ValueError as exc:
            return [], AdapterError(
                source=f"ashby:{company_slug}",
                category=FailureCategory.PARSE_ERROR,
                message=f"Invalid JSON from Ashby board '{company_slug}': {exc}",
            )
        if not isinstance(payload, dict):
            return [], AdapterError(
                source=f"ashby:{company_slug}",
                category=FailureCategory.PARSE_ERROR,
                message=f"Unexpected payload shape from Ashby board '{company_slug}'",
            )
        return _parse_ashby_payload(payload, company_slug, company_override), None

    def fetch(
        self,
        req: Any,
        config: Any = None,
        cancel: threading.Event | None = None,
    ) -> tuple[list[NormalizedJob], list[AdapterError]]:
        boards = _resolve_ats_boards(self.name, req, config)
        if not boards:
            return [], [
                AdapterError(
                    source=self.name,
                    category=FailureCategory.CONFIG_ERROR,
                    message="No Ashby company slugs configured",
                    remediation="Configure ats_boards.ashby with one or more company slugs.",
                )
            ]
        all_jobs: list[NormalizedJob] = []
        errors: list[AdapterError] = []
        with _http_client() as client:
            for slug in boards:
                if cancel is not None and cancel.is_set():
                    break
                jobs, err = self.fetch_board(client, slug)
                if err:
                    errors.append(err)
                else:
                    all_jobs.extend(jobs)
        return all_jobs, errors


# ── Remotive Official Public Remote Jobs API ───────────────────────────────────


class RemotiveAdapter(SourceAdapter):
    """Official Remotive public remote jobs API (remotive.com/api/remote-jobs)."""

    name = "remotive"
    display_name = "Remotive Remote Jobs API"
    access_method = "public_json_api"
    source_prefix = "feed_remotive"
    permitted = True
    requires_credentials = False

    def fetch(
        self,
        req: Any,
        config: Any = None,
        cancel: threading.Event | None = None,
    ) -> tuple[list[NormalizedJob], list[AdapterError]]:
        params: dict[str, Any] = {"limit": max(int(getattr(req, "results_wanted", 25)) * 3, 50)}
        term = (getattr(req, "search_term", "") or "").strip()
        if term:
            params["search"] = term

        with _http_client() as client:
            resp, err = request_with_backoff(
                client, "GET", "https://remotive.com/api/remote-jobs", source=self.name, params=params
            )
        if err or resp is None:
            return [], [err] if err else []
        try:
            payload = resp.json()
        except ValueError as exc:
            return [], [
                AdapterError(
                    source=self.name,
                    category=FailureCategory.PARSE_ERROR,
                    message=f"Invalid JSON from Remotive API: {exc}",
                )
            ]

        jobs: list[NormalizedJob] = []
        for item in payload.get("jobs") or []:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            loc = str(item.get("candidate_required_location") or "Remote").strip()
            location = f"{loc} (Remote)" if loc and "remote" not in loc.lower() else (loc or "Remote")
            posted_dt = parse_iso_datetime(item.get("publication_date"))
            tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()]
            if item.get("category"):
                tags.append(str(item["category"]).strip())

            jobs.append(
                NormalizedJob(
                    title=title,
                    company=str(item.get("company_name") or "").strip(),
                    url=str(item.get("url") or "").strip(),
                    source="feed_remotive",
                    adapter_name=self.name,
                    description=normalize_html_to_text(str(item.get("description") or "")),
                    location=location,
                    work_mode="remote",
                    is_remote=True,
                    job_type=normalize_job_type(item.get("job_type")),
                    pay_range=str(item.get("salary") or "").strip(),
                    date_posted=posted_dt.isoformat() if posted_dt else "",
                    requisition_id=str(item.get("id") or "").strip(),
                    source_attribution="Remotive Public API",
                    tags=tags,
                )
            )
        return jobs, []


# ── Arbeitnow Public Job Board API ─────────────────────────────────────────────


class ArbeitnowAdapter(SourceAdapter):
    """Official Arbeitnow public JSON job board API (arbeitnow.com/api/job-board-api)."""

    name = "arbeitnow"
    display_name = "Arbeitnow Public Job API"
    access_method = "public_json_api"
    source_prefix = "feed_arbeitnow"
    permitted = True
    requires_credentials = False
    max_pages = 3

    def fetch(
        self,
        req: Any,
        config: Any = None,
        cancel: threading.Event | None = None,
    ) -> tuple[list[NormalizedJob], list[AdapterError]]:
        jobs: list[NormalizedJob] = []
        errors: list[AdapterError] = []
        with _http_client() as client:
            for page in range(1, self.max_pages + 1):
                if cancel is not None and cancel.is_set():
                    break
                resp, err = request_with_backoff(
                    client,
                    "GET",
                    "https://www.arbeitnow.com/api/job-board-api",
                    source=self.name,
                    params={"page": page},
                )
                if err or resp is None:
                    if err:
                        errors.append(err)
                    break
                try:
                    payload = resp.json()
                except ValueError as exc:
                    errors.append(
                        AdapterError(
                            source=self.name,
                            category=FailureCategory.PARSE_ERROR,
                            message=f"Invalid JSON from Arbeitnow API: {exc}",
                        )
                    )
                    break

                items = payload.get("data") or []
                if not items:
                    break
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    title = str(item.get("title") or "").strip()
                    if not title:
                        continue
                    location = str(item.get("location") or "").strip()
                    is_remote_flag = bool(item.get("remote"))
                    if is_remote_flag and "remote" not in location.lower():
                        location = f"{location} (Remote)" if location else "Remote"
                    description = normalize_html_to_text(str(item.get("description") or ""))
                    mode = detect_work_mode(title, location, description, is_remote_flag=is_remote_flag)
                    posted_dt = parse_iso_datetime(item.get("created_at"))
                    tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()]

                    jobs.append(
                        NormalizedJob(
                            title=title,
                            company=str(item.get("company_name") or "").strip(),
                            url=str(item.get("url") or "").strip(),
                            source="feed_arbeitnow",
                            adapter_name=self.name,
                            description=description,
                            location=location,
                            work_mode=mode,
                            is_remote=(mode == "remote"),
                            job_type=normalize_job_type(item.get("job_types")),
                            date_posted=posted_dt.isoformat() if posted_dt else "",
                            requisition_id=str(item.get("slug") or "").strip(),
                            source_attribution="Arbeitnow Public API",
                            tags=tags,
                        )
                    )
                links = payload.get("links") or {}
                if not links.get("next"):
                    break
        return jobs, errors


# ── Himalayas Public Remote Jobs API ───────────────────────────────────────────


class HimalayasAdapter(SourceAdapter):
    """Official Himalayas public remote jobs API (himalayas.app/jobs/api)."""

    name = "himalayas"
    display_name = "Himalayas Remote Jobs API"
    access_method = "public_json_api"
    source_prefix = "feed_himalayas"
    permitted = True
    requires_credentials = False
    max_pages = 3
    page_size = 50

    def fetch(
        self,
        req: Any,
        config: Any = None,
        cancel: threading.Event | None = None,
    ) -> tuple[list[NormalizedJob], list[AdapterError]]:
        jobs: list[NormalizedJob] = []
        errors: list[AdapterError] = []
        with _http_client() as client:
            for page in range(self.max_pages):
                if cancel is not None and cancel.is_set():
                    break
                offset = page * self.page_size
                resp, err = request_with_backoff(
                    client,
                    "GET",
                    "https://himalayas.app/jobs/api",
                    source=self.name,
                    params={"limit": self.page_size, "offset": offset},
                )
                if err or resp is None:
                    if err:
                        errors.append(err)
                    break
                try:
                    payload = resp.json()
                except ValueError as exc:
                    errors.append(
                        AdapterError(
                            source=self.name,
                            category=FailureCategory.PARSE_ERROR,
                            message=f"Invalid JSON from Himalayas API: {exc}",
                        )
                    )
                    break

                items = payload.get("jobs") or []
                if not items:
                    break
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    title = str(item.get("title") or "").strip()
                    if not title:
                        continue
                    locs = item.get("locationRestrictions") or []
                    loc_str = ", ".join(str(x).strip() for x in locs if str(x).strip())
                    location = f"{loc_str} (Remote)" if loc_str else "Remote"
                    url = str(item.get("guid") or item.get("applicationLink") or "").strip()
                    ats_url = str(item.get("applicationLink") or "").strip()
                    description = normalize_html_to_text(
                        str(item.get("description") or item.get("excerpt") or "")
                    )
                    pay_range = format_pay_range(
                        item.get("minSalary"),
                        item.get("maxSalary"),
                        str(item.get("salaryPeriod") or "yearly"),
                        str(item.get("currency") or "USD"),
                    )
                    posted_dt = parse_iso_datetime(item.get("pubDate"))
                    expiry_dt = parse_iso_datetime(item.get("expiryDate"))
                    tags = [
                        str(t).strip()
                        for t in [*(item.get("categories") or []), *(item.get("seniority") or [])]
                        if str(t).strip()
                    ]

                    jobs.append(
                        NormalizedJob(
                            title=title,
                            company=str(item.get("companyName") or "").strip(),
                            url=url,
                            ats_url=ats_url if ats_url != url else "",
                            source="feed_himalayas",
                            adapter_name=self.name,
                            description=description,
                            location=location,
                            work_mode="remote",
                            is_remote=True,
                            job_type=normalize_job_type(item.get("employmentType")),
                            pay_range=pay_range,
                            date_posted=posted_dt.isoformat() if posted_dt else "",
                            expires_at=expiry_dt.isoformat() if expiry_dt else "",
                            source_attribution="Himalayas Public API",
                            tags=tags,
                        )
                    )
                if len(items) < self.page_size:
                    break
        return jobs, errors


# ── USAJOBS Official Federal Jobs REST API ─────────────────────────────────────


class USAJobsAdapter(SourceAdapter):
    """Official US Federal USAJOBS REST API (data.usajobs.gov/api/search).

    Requires free registration at https://developer.usajobs.gov/
    (USAJOBS_API_KEY + USAJOBS_USER_AGENT email).
    """

    name = "usajobs"
    display_name = "USAJOBS Official Federal API"
    access_method = "authorized_rest_api"
    source_prefix = "api_usajobs"
    permitted = True
    requires_credentials = True

    def _credentials(self, config: Any = None) -> tuple[str, str]:
        api_key = (
            (getattr(config, "usajobs_api_key", "") or "").strip()
            or os.environ.get("USAJOBS_API_KEY", "").strip()
        )
        user_agent = (
            (getattr(config, "usajobs_user_agent", "") or "").strip()
            or os.environ.get("USAJOBS_USER_AGENT", "").strip()
            or (getattr(config, "author_email", "") or "").strip()
        )
        return api_key, user_agent

    def is_configured(self, config: Any = None, req: Any = None) -> tuple[bool, str]:
        api_key, user_agent = self._credentials(config)
        if not api_key or not user_agent:
            return (
                False,
                "Set USAJOBS_API_KEY + USAJOBS_USER_AGENT (or config.usajobs_api_key / usajobs_user_agent); "
                "free key at https://developer.usajobs.gov/",
            )
        return True, ""

    def fetch(
        self,
        req: Any,
        config: Any = None,
        cancel: threading.Event | None = None,
    ) -> tuple[list[NormalizedJob], list[AdapterError]]:
        api_key, user_agent = self._credentials(config)
        if not api_key or not user_agent:
            return [], [
                AdapterError(
                    source=self.name,
                    category=FailureCategory.AUTH_REQUIRED,
                    message="USAJOBS API credentials not configured",
                    remediation=(
                        "Register a free key at https://developer.usajobs.gov/ and configure "
                        "USAJOBS_API_KEY + USAJOBS_USER_AGENT (contact email)."
                    ),
                )
            ]

        remote_only = req.work_modes == ["remote"] or (not req.work_modes and req.is_remote)
        params: dict[str, Any] = {
            "Keyword": req.search_term,
            "ResultsPerPage": min(max(int(req.results_wanted), 25), 100),
        }
        if remote_only:
            params["RemoteIndicator"] = "True"
        elif req.location:
            params["LocationName"] = req.location
        if req.hours_old and req.hours_old > 0:
            params["DatePosted"] = max(1, min(60, (int(req.hours_old) + 23) // 24))

        headers = {
            "Host": "data.usajobs.gov",
            "User-Agent": user_agent,
            "Authorization-Key": api_key,
        }
        with _http_client(headers=headers) as client:
            resp, err = request_with_backoff(
                client,
                "GET",
                "https://data.usajobs.gov/api/search",
                source=self.name,
                params=params,
            )
        if err or resp is None:
            return [], [err] if err else []
        try:
            payload = resp.json()
        except ValueError as exc:
            return [], [
                AdapterError(
                    source=self.name,
                    category=FailureCategory.PARSE_ERROR,
                    message=f"Invalid JSON from USAJOBS API: {exc}",
                )
            ]

        items = (payload.get("SearchResult") or {}).get("SearchResultItems") or []
        jobs: list[NormalizedJob] = []
        for entry in items:
            desc = (entry or {}).get("MatchedObjectDescriptor") or {}
            title = str(desc.get("PositionTitle") or "").strip()
            if not title:
                continue
            company = str(desc.get("OrganizationName") or desc.get("DepartmentName") or "US Federal").strip()
            location = str(desc.get("PositionLocationDisplay") or "").strip()
            url = str(desc.get("PositionURI") or "").strip()
            apply_uris = desc.get("ApplyURI") or []
            ats_url = str(apply_uris[0]).strip() if isinstance(apply_uris, list) and apply_uris else ""

            remun = (desc.get("PositionRemuneration") or [{}])[0] if desc.get("PositionRemuneration") else {}
            pay_range = format_pay_range(
                remun.get("MinimumRange"),
                remun.get("MaximumRange"),
                str(remun.get("RateIntervalCode") or "yearly").replace("Per Year", "yearly").replace("Per Hour", "hourly"),
            )

            user_area = (desc.get("UserArea") or {}).get("Details") or {}
            summary = str(user_area.get("JobSummary") or "").strip()
            duties = user_area.get("MajorDuties") or []
            duties_text = "\n".join(str(d).strip() for d in duties if str(d).strip()) if isinstance(duties, list) else str(duties)
            quals = str(desc.get("QualificationSummary") or "").strip()
            description = "\n\n".join(p for p in (summary, duties_text, quals) if p).strip()
            is_remote_flag = bool(user_area.get("RemoteIndicator")) or "remote" in location.lower()
            mode = "remote" if is_remote_flag else detect_work_mode(title, location, description, is_remote_flag)

            posted_dt = parse_iso_datetime(desc.get("PublicationStartDate"))
            close_dt = parse_iso_datetime(desc.get("ApplicationCloseDate"))
            schedules = desc.get("PositionSchedule") or []
            schedule_name = schedules[0].get("Name", "") if schedules and isinstance(schedules[0], dict) else ""

            jobs.append(
                NormalizedJob(
                    title=title,
                    company=company,
                    url=url,
                    ats_url=ats_url if ats_url != url else "",
                    source="api_usajobs",
                    adapter_name=self.name,
                    description=normalize_html_to_text(description),
                    location=location,
                    work_mode=mode,
                    is_remote=(mode == "remote"),
                    job_type=normalize_job_type(schedule_name),
                    pay_range=pay_range,
                    date_posted=posted_dt.isoformat() if posted_dt else "",
                    expires_at=close_dt.isoformat() if close_dt else "",
                    requisition_id=str(desc.get("PositionID") or "").strip(),
                    source_attribution="USAJOBS Official Federal API",
                )
            )
        return jobs, []


# ── SerpApi Official Google Jobs API ───────────────────────────────────────────


class SerpApiGoogleJobsAdapter(SourceAdapter):
    """Authorized Google Jobs access via official SerpApi REST API (engine=google_jobs)."""

    name = "google_serpapi"
    display_name = "Google Jobs (SerpApi Official API)"
    access_method = "authorized_rest_api"
    source_prefix = "api_google_serpapi"
    permitted = True
    requires_credentials = True

    def _api_key(self, config: Any = None) -> str:
        return (
            (getattr(config, "serpapi_api_key", "") or "").strip()
            or os.environ.get("SERPAPI_API_KEY", "").strip()
        )

    def is_configured(self, config: Any = None, req: Any = None) -> tuple[bool, str]:
        if not self._api_key(config):
            return (
                False,
                "Set SERPAPI_API_KEY (or config.serpapi_api_key) to enable authorized Google Jobs ingestion.",
            )
        return True, ""

    def fetch(
        self,
        req: Any,
        config: Any = None,
        cancel: threading.Event | None = None,
    ) -> tuple[list[NormalizedJob], list[AdapterError]]:
        api_key = self._api_key(config)
        if not api_key:
            return [], [
                AdapterError(
                    source=self.name,
                    category=FailureCategory.AUTH_REQUIRED,
                    message="SerpApi API key not configured for Google Jobs",
                    remediation="Configure SERPAPI_API_KEY or config.serpapi_api_key (https://serpapi.com/google-jobs-api).",
                )
            ]

        remote_only = req.work_modes == ["remote"] or (not req.work_modes and req.is_remote)
        query_parts = [req.search_term.strip()]
        if remote_only:
            query_parts.append("remote")
        if req.job_type:
            query_parts.append(req.job_type)
        params: dict[str, Any] = {
            "engine": "google_jobs",
            "q": " ".join(p for p in query_parts if p),
            "api_key": api_key,
            "hl": "en",
            "gl": "us",
        }
        if req.location and not remote_only:
            params["location"] = req.location
        if remote_only:
            params["ltype"] = "1"  # SerpApi work-from-home filter

        with _http_client() as client:
            resp, err = request_with_backoff(
                client, "GET", "https://serpapi.com/search.json", source=self.name, params=params
            )
        if err or resp is None:
            return [], [err] if err else []
        try:
            payload = resp.json()
        except ValueError as exc:
            return [], [
                AdapterError(
                    source=self.name,
                    category=FailureCategory.PARSE_ERROR,
                    message=f"Invalid JSON from SerpApi: {exc}",
                )
            ]
        if payload.get("error"):
            return [], [
                AdapterError(
                    source=self.name,
                    category=FailureCategory.UPSTREAM_ERROR,
                    message=f"SerpApi error: {payload['error']}",
                )
            ]

        jobs: list[NormalizedJob] = []
        for item in payload.get("jobs_results") or []:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            ext = item.get("detected_extensions") if isinstance(item.get("detected_extensions"), dict) else {}
            apply_opts = item.get("apply_options") or []
            apply_link = str(apply_opts[0].get("link") or "").strip() if apply_opts and isinstance(apply_opts[0], dict) else ""
            share_link = str(item.get("share_link") or "").strip()
            url = apply_link or share_link
            location = str(item.get("location") or "").strip()
            is_remote_flag = bool(ext.get("work_from_home")) or "remote" in location.lower()
            description = normalize_html_to_text(str(item.get("description") or ""))
            mode = detect_work_mode(title, location, description, is_remote_flag=is_remote_flag)

            jobs.append(
                NormalizedJob(
                    title=title,
                    company=str(item.get("company_name") or "").strip(),
                    url=url,
                    ats_url=apply_link if apply_link != url else "",
                    source="api_google_serpapi",
                    adapter_name="google",
                    description=description,
                    location=location,
                    work_mode=mode,
                    is_remote=(mode == "remote"),
                    job_type=normalize_job_type(ext.get("schedule_type")),
                    pay_range=str(ext.get("salary") or "").strip(),
                    date_posted=datetime.now(timezone.utc).date().isoformat() if ext.get("posted_at") else "",
                    requisition_id=str(item.get("job_id") or "").strip(),
                    source_attribution="Google Jobs (SerpApi Authorized API)",
                )
            )
        return jobs, []


# ── Adapter Registry & Helper ──────────────────────────────────────────────────

ADAPTER_REGISTRY: dict[str, SourceAdapter] = {
    "greenhouse": GreenhouseAdapter(),
    "lever": LeverAdapter(),
    "ashby": AshbyAdapter(),
    "remotive": RemotiveAdapter(),
    "arbeitnow": ArbeitnowAdapter(),
    "himalayas": HimalayasAdapter(),
    "usajobs": USAJobsAdapter(),
    "google_serpapi": SerpApiGoogleJobsAdapter(),
}

JOBSPY_BOARDS: dict[str, dict[str, Any]] = {
    "indeed": {
        "display_name": "Indeed (JobSpy GraphQL)",
        "access_method": "jobspy_board",
        "permitted": True,
        "requires_credentials": False,
    },
    "linkedin": {
        "display_name": "LinkedIn (JobSpy Guest)",
        "access_method": "jobspy_board",
        "permitted": True,
        "requires_credentials": False,
    },
    "google": {
        "display_name": "Google Jobs (JobSpy / SerpApi)",
        "access_method": "jobspy_board_or_authorized_api",
        "permitted": True,
        "requires_credentials": False,
    },
    "glassdoor": {
        "display_name": "Glassdoor (JobSpy)",
        "access_method": "jobspy_board",
        "permitted": True,
        "requires_credentials": False,
    },
    "zip_recruiter": {
        "display_name": "ZipRecruiter (JobSpy)",
        "access_method": "jobspy_board",
        "permitted": True,
        "requires_credentials": False,
    },
}


def get_adapter(name: str) -> SourceAdapter | None:
    return ADAPTER_REGISTRY.get((name or "").strip().lower())


def list_adapters(config: Any = None) -> list[dict[str, Any]]:
    """Return metadata for all registered permitted adapters + JobSpy boards."""
    items: list[dict[str, Any]] = []
    for name, adapter in ADAPTER_REGISTRY.items():
        configured, reason = adapter.is_configured(config)
        entry: dict[str, Any] = {
            "name": name,
            "display_name": adapter.display_name,
            "access_method": adapter.access_method,
            "source_prefix": adapter.source_prefix,
            "permitted": adapter.permitted,
            "requires_credentials": adapter.requires_credentials,
            "configured": configured,
            "configuration_hint": reason,
        }
        if name in DEFAULT_ATS_BOARDS:
            entry["default_boards"] = list(DEFAULT_ATS_BOARDS[name])
        items.append(entry)
    for name, meta in JOBSPY_BOARDS.items():
        items.append({
            "name": name,
            "display_name": meta["display_name"],
            "access_method": meta["access_method"],
            "source_prefix": f"jobspy_{name}",
            "permitted": meta["permitted"],
            "requires_credentials": meta["requires_credentials"],
            "configured": True,
            "configuration_hint": "",
        })
    return items


def fetch_single_ats_board(
    ats_name: str,
    board_token: str,
    company_override: str = "",
) -> tuple[list[NormalizedJob], AdapterError | None]:
    """Fetch a single Greenhouse/Lever/Ashby board via its official public JSON API."""
    adapter = get_adapter(ats_name)
    if adapter is None or not hasattr(adapter, "fetch_board"):
        return [], AdapterError(
            source=f"{ats_name}:{board_token}",
            category=FailureCategory.CONFIG_ERROR,
            message=f"Unsupported ATS board type: {ats_name}",
        )
    with _http_client() as client:
        return adapter.fetch_board(client, board_token, company_override)
