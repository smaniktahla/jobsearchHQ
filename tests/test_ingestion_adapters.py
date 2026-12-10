"""Comprehensive regression tests for JSHQ ingestion adapters, Indeed/Google remediation,
backoff/retry, expiration, cross-source deduplication, health telemetry, and log retention."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie

import httpx
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from starlette.responses import Response

import auth
import company_site_search
import ingestion
import jobspy_search
import main
import scheduler
import storage
from ingestion.adapters import (
    ArbeitnowAdapter,
    AshbyAdapter,
    GreenhouseAdapter,
    HimalayasAdapter,
    LeverAdapter,
    RemotiveAdapter,
    SerpApiGoogleJobsAdapter,
    USAJobsAdapter,
    parse_ats_board_url,
)
from ingestion.http_client import classify_jobspy_issue, request_with_backoff
from ingestion.models import FailureCategory
from models import AppConfig, MarketLane


# ── Helpers & Fixtures ─────────────────────────────────────────────────────────


def _mock_client(handler, headers=None, **_kwargs):
    """Build an httpx.Client backed by httpx.MockTransport (zero network)."""
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True, headers=headers or {})


@pytest.fixture
def authed_client(monkeypatch):
    monkeypatch.setattr(auth, "is_setup_complete", lambda: True)
    monkeypatch.setattr(auth, "get_session_secret", lambda: "synthetic-session-secret")
    monkeypatch.setattr(scheduler, "update_schedule", lambda *args: None)
    resp = Response()
    auth.set_session_cookie(resp, "ingest-user", "ingest@example.test", "Ingest User")
    client = TestClient(main.app)
    client.cookies.set(
        auth.COOKIE_NAME,
        SimpleCookie(resp.headers["set-cookie"])[auth.COOKIE_NAME].value,
    )
    return client


# ── 1. Indeed Root-Cause Remediation ──────────────────────────────────────────


def test_indeed_remote_only_clears_city_location_to_avoid_empty_intersection(monkeypatch):
    calls = []

    def fake_scrape(**kwargs):
        calls.append(kwargs)
        return pd.DataFrame([
            {
                "title": "Director of Data Engineering",
                "company": "Synthetic Data Corp",
                "job_url": "https://www.indeed.com/viewjob?jk=abc123",
                "job_url_direct": "https://boards.greenhouse.io/synthetic/jobs/999",
                "site": "indeed",
                "is_remote": True,
                "job_type": ["fulltime"],
                "description": "Lead remote data platform engineering across distributed teams. " * 8,
                "date_posted": datetime.now(timezone.utc).date().isoformat(),
            }
        ])

    monkeypatch.setattr(jobspy_search, "scrape_jobs", fake_scrape)
    req = jobspy_search.JobSearchRequest(
        search_term="director data engineering",
        location="Washington, DC",
        sites=["indeed"],
        is_remote=True,
        work_modes=["remote"],
        hours_old=24,
    )
    result = jobspy_search.run_search(req, "indeed-u1")

    assert len(calls) == 1
    assert calls[0]["site_name"] == ["indeed"]
    assert calls[0]["location"] == ""
    assert calls[0]["is_remote"] is True
    assert calls[0]["country_indeed"] == "USA"
    assert len(result.created) == 1
    assert result.adapter_runs[0]["adapter"] == "indeed"
    assert result.adapter_runs[0]["ok"] is True

    # Verify ats_url and market_lane fix (fulltime -> W2_SNIPER, not CONTRACT)
    saved = storage.load_job("indeed-u1", result.created[0]["id"])
    assert saved is not None
    assert saved.ats_url == "https://boards.greenhouse.io/synthetic/jobs/999"
    assert saved.market_lane == MarketLane.W2_SNIPER


def test_indeed_mixed_with_linkedin_splits_location_cleanly(monkeypatch):
    calls = []

    def fake_scrape(**kwargs):
        calls.append(kwargs)
        site = kwargs["site_name"][0]
        df = pd.DataFrame([
            {
                "title": f"Principal Data Architect ({site})",
                "company": "Example Org",
                "job_url": f"https://example.test/{site}/1",
                "site": site,
                "is_remote": True,
                "description": "Enterprise data architecture role. " * 10,
            }
        ])
        df.attrs = {"errors": {}, "warnings": {}}
        return df

    monkeypatch.setattr(jobspy_search, "scrape_jobs", fake_scrape)
    req = jobspy_search.JobSearchRequest(
        search_term="data architect",
        location="Washington, DC",
        sites=["indeed", "linkedin"],
        work_modes=["remote"],
    )
    result = jobspy_search.run_search(req, "indeed-u2")

    assert len(calls) == 2
    by_site = {c["site_name"][0]: c for c in calls}
    assert by_site["indeed"]["location"] == ""
    assert by_site["linkedin"]["location"] == "Washington, DC"
    assert len(result.created) == 2


def test_indeed_non_remote_preserves_city_location(monkeypatch):
    calls = []
    monkeypatch.setattr(jobspy_search, "scrape_jobs", lambda **kw: calls.append(kw) or pd.DataFrame())
    req = jobspy_search.JobSearchRequest(
        search_term="data architect",
        location="Washington, DC",
        sites=["indeed"],
        is_remote=False,
        work_modes=["hybrid"],
    )
    jobspy_search.run_search(req, "indeed-u3")
    assert calls[0]["location"] == "Washington, DC"
    assert calls[0]["is_remote"] is False


# ── 2. Google Jobs Remediation & Failure Classification ───────────────────────


def test_google_empty_location_omits_dangling_near_clause(monkeypatch):
    captured = {}

    def fake_scrape(**kwargs):
        captured.update(kwargs)
        df = pd.DataFrame()
        df.attrs = {"errors": {"google": "no job data returned"}, "warnings": {}}
        return df

    monkeypatch.setattr(jobspy_search, "scrape_jobs", fake_scrape)
    req = jobspy_search.JobSearchRequest(search_term="data engineering", location="", sites=["google"], is_remote=True)
    result = jobspy_search.run_search(req, "google-u1")

    assert captured["google_search_term"] == "data engineering remote jobs"
    assert "near" not in captured["google_search_term"]
    assert result.errors == [{"error": "google: no job data returned"}]
    assert result.adapter_runs[0]["ok"] is False
    assert result.adapter_runs[0]["failure_category"] == FailureCategory.ANTI_BOT_BLOCKED.value
    assert "SERPAPI_API_KEY" in result.adapter_runs[0]["remediation"]

    health = ingestion.build_health_report("google-u1")
    assert health["adapters"]["google"]["status"] == "blocked"
    assert health["adapters"]["google"]["last_failure_category"] == "anti_bot_blocked"


def test_google_routes_to_serpapi_when_authorized_key_configured(monkeypatch):
    storage.save_config("google-serp", AppConfig(serpapi_api_key="synthetic-serp-key"))

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "serpapi.com"
        assert request.url.params["engine"] == "google_jobs"
        assert request.url.params["api_key"] == "synthetic-serp-key"
        return httpx.Response(
            200,
            json={
                "jobs_results": [
                    {
                        "title": "VP of Data Platform",
                        "company_name": "CloudScale Inc",
                        "location": "Anywhere",
                        "description": "Own enterprise data engineering and BI architecture. " * 8,
                        "apply_options": [{"link": "https://boards.greenhouse.io/cloudscale/jobs/42"}],
                        "detected_extensions": {
                            "work_from_home": True,
                            "schedule_type": "Full-time",
                            "salary": "$210,000 - $250,000/year",
                            "posted_at": "1 day ago",
                        },
                        "job_id": "serp-job-42",
                    }
                ]
            },
        )

    monkeypatch.setattr(ingestion.adapters, "_http_client", lambda **kw: _mock_client(handler, **kw))
    # Ensure python-jobspy is NOT called when SerpApi handles google
    monkeypatch.setattr(jobspy_search, "scrape_jobs", lambda **kw: (_ for _ in ()).throw(AssertionError("should not scrape")))

    req = jobspy_search.JobSearchRequest(search_term="data platform", sites=["google"], is_remote=True)
    result = jobspy_search.run_search(req, "google-serp")

    assert len(result.created) == 1
    assert result.created[0]["title"] == "VP of Data Platform"
    assert result.created[0]["pay_range"] == "$210,000 - $250,000/year"
    assert result.adapter_runs[0]["adapter"] == "google"
    assert result.adapter_runs[0]["ok"] is True

    health = ingestion.build_health_report("google-serp")
    assert health["adapters"]["google"]["status"] == "healthy"
    assert health["adapters"]["google"]["last_successful_run"]


def test_classify_jobspy_issue_categories():
    assert classify_jobspy_issue("google", "no job data returned").category == FailureCategory.ANTI_BOT_BLOCKED
    assert classify_jobspy_issue("linkedin", "response status code 429 (blocked: use a proxy)").category == FailureCategory.RATE_LIMITED
    assert classify_jobspy_issue("zip_recruiter", "response status code 307").category == FailureCategory.ANTI_BOT_BLOCKED
    assert classify_jobspy_issue("indeed", "API error: timeout").category == FailureCategory.NETWORK_TIMEOUT
    assert classify_jobspy_issue("indeed", "API error: internal server error").category == FailureCategory.UPSTREAM_ERROR


# ── 3. Public ATS Adapters (Greenhouse, Lever, Ashby) ─────────────────────────


def test_greenhouse_adapter_parses_filters_expires_and_handles_bad_board(monkeypatch):
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(hours=4)).isoformat()
    past_deadline = (now - timedelta(days=2)).isoformat()
    future_deadline = (now + timedelta(days=14)).isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        if "/boards/missing-co/" in str(request.url):
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": 1001,
                        "requisition_id": "REQ-1001",
                        "title": "Senior Data Engineering Manager",
                        "company_name": "Acme Analytics",
                        "absolute_url": "https://boards.greenhouse.io/acme/jobs/1001",
                        "location": {"name": "Remote - US"},
                        "first_published": recent,
                        "application_deadline": future_deadline,
                        "content": "<p>Lead data pipelines, SQL, and cloud BI engineering.</p>" * 10,
                    },
                    {
                        "id": 1002,
                        "requisition_id": "REQ-1002",
                        "title": "Expired Data Engineering Lead",
                        "company_name": "Acme Analytics",
                        "absolute_url": "https://boards.greenhouse.io/acme/jobs/1002",
                        "location": {"name": "Remote - US"},
                        "first_published": recent,
                        "application_deadline": past_deadline,
                        "content": "<p>Expired role that should never be imported.</p>" * 10,
                    },
                    {
                        "id": 1003,
                        "title": "Office Facilities Coordinator",
                        "company_name": "Acme Analytics",
                        "absolute_url": "https://boards.greenhouse.io/acme/jobs/1003",
                        "location": {"name": "New York, NY"},
                        "first_published": recent,
                        "content": "<p>Manage office supplies onsite.</p>" * 10,
                    },
                ]
            },
        )

    monkeypatch.setattr(ingestion.adapters, "_http_client", lambda **kw: _mock_client(handler, **kw))
    req = jobspy_search.JobSearchRequest(
        search_term="data engineering",
        sites=["greenhouse"],
        ats_boards={"greenhouse": ["acme", "missing-co"]},
        is_remote=True,
        hours_old=48,
    )
    result = jobspy_search.run_search(req, "gh-user")

    assert len(result.created) == 1
    assert result.created[0]["title"] == "Senior Data Engineering Manager"
    assert any(s["reason"] == "expired" for s in result.skipped)
    assert any(e["category"] == "config_error" for e in result.errors)

    saved = storage.load_job("gh-user", result.created[0]["id"])
    assert saved.source == "ats_greenhouse"
    assert saved.requisition_id == "REQ-1001"
    assert saved.ats_url == "https://boards.greenhouse.io/acme/jobs/1001"
    assert "Greenhouse Public API (acme)" in saved.notes


def test_lever_adapter_parses_fixture_and_job_type(monkeypatch):
    created_ms = int((datetime.now(timezone.utc) - timedelta(hours=3)).timestamp() * 1000)

    def handler(request: httpx.Request) -> httpx.Response:
        assert "api.lever.co/v0/postings/govtech" in str(request.url)
        return httpx.Response(
            200,
            json=[
                {
                    "id": "lev-1",
                    "text": "AI DevOps Platform Architect",
                    "hostedUrl": "https://jobs.lever.co/govtech/lev-1",
                    "applyUrl": "https://jobs.lever.co/govtech/lev-1/apply",
                    "createdAt": created_ms,
                    "workplaceType": "remote",
                    "categories": {
                        "location": "Remote, US",
                        "commitment": "Contract",
                        "department": "Engineering",
                        "team": "AI Infrastructure",
                    },
                    "descriptionPlain": "Build scalable AI and DevOps infrastructure for federal clients. " * 6,
                    "lists": [{"text": "Requirements", "content": "<li>Kubernetes and Terraform</li>"}],
                }
            ],
        )

    monkeypatch.setattr(ingestion.adapters, "_http_client", lambda **kw: _mock_client(handler, **kw))
    req = jobspy_search.JobSearchRequest(
        search_term="AI DevOps",
        sites=["lever"],
        ats_boards={"lever": ["govtech"]},
        is_remote=True,
        job_type="contract",
    )
    result = jobspy_search.run_search(req, "lever-user")

    assert len(result.created) == 1
    saved = storage.load_job("lever-user", result.created[0]["id"])
    assert saved.source == "ats_lever"
    assert saved.market_lane == MarketLane.CONTRACT
    assert saved.ats_url == "https://jobs.lever.co/govtech/lev-1/apply"
    assert "Kubernetes and Terraform" in saved.raw_jd


def test_ashby_adapter_parses_compensation_and_skips_unlisted(monkeypatch):
    recent = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": "ash-1",
                        "title": "Staff Data Analytics Engineer",
                        "department": "Data",
                        "team": "BI",
                        "employmentType": "FullTime",
                        "location": "Remote (US)",
                        "isListed": True,
                        "isRemote": True,
                        "workplaceType": "Remote",
                        "publishedAt": recent,
                        "jobUrl": "https://jobs.ashbyhq.com/synthai/ash-1",
                        "applyUrl": "https://jobs.ashbyhq.com/synthai/ash-1/application",
                        "descriptionPlain": "Design enterprise analytics and BI models across Snowflake. " * 6,
                        "compensation": {
                            "scrapeableCompensationSalarySummary": "$195K - $245K",
                        },
                    },
                    {
                        "id": "ash-2",
                        "title": "Unlisted Data Analytics Role",
                        "isListed": False,
                        "isRemote": True,
                        "publishedAt": recent,
                        "jobUrl": "https://jobs.ashbyhq.com/synthai/ash-2",
                        "descriptionPlain": "Hidden draft role. " * 10,
                    },
                ]
            },
        )

    monkeypatch.setattr(ingestion.adapters, "_http_client", lambda **kw: _mock_client(handler, **kw))
    req = jobspy_search.JobSearchRequest(
        search_term="data analytics",
        sites=["ashby"],
        ats_boards={"ashby": ["synthai"]},
        is_remote=True,
    )
    result = jobspy_search.run_search(req, "ashby-user")

    assert len(result.created) == 1
    assert result.created[0]["pay_range"] == "$195K - $245K"
    saved = storage.load_job("ashby-user", result.created[0]["id"])
    assert saved.source == "ats_ashby"
    assert saved.requisition_id == "ash-1"


def test_company_site_search_upgrades_known_ats_urls_to_public_api(monkeypatch):
    assert parse_ats_board_url("https://boards.greenhouse.io/databricks") == ("greenhouse", "databricks")
    assert parse_ats_board_url("https://jobs.lever.co/palantir") == ("lever", "palantir")
    assert parse_ats_board_url("https://jobs.ashbyhq.com/openai") == ("ashby", "openai")
    assert parse_ats_board_url("https://careers.example.com/jobs") is None

    def handler(request: httpx.Request) -> httpx.Response:
        assert "boards-api.greenhouse.io/v1/boards/databricks/jobs" in str(request.url)
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": 77,
                        "title": "Director of AI Solutions Architecture",
                        "company_name": "Databricks",
                        "absolute_url": "https://boards.greenhouse.io/databricks/jobs/77",
                        "location": {"name": "Remote - USA"},
                        "content": "<p>Lead enterprise AI architecture engagements.</p>" * 10,
                    }
                ]
            },
        )

    monkeypatch.setattr(ingestion.adapters, "_http_client", lambda **kw: _mock_client(handler, **kw))
    out = company_site_search.search_company_sites(
        sites=[company_site_search.CompanySiteRequest(company="Databricks", url="https://boards.greenhouse.io/databricks")],
        search_term="AI Solutions Architecture",
        user_id="cs-ats-user",
    )
    assert len(out["created"]) == 1
    assert out["created"][0]["source"] == "greenhouse"


# ── 4. Permitted Public Remote Feeds & USAJOBS Official API ───────────────────


def test_remotive_arbeitnow_and_himalayas_adapters(monkeypatch):
    now = datetime.now(timezone.utc)
    recent_iso = (now - timedelta(hours=5)).isoformat()
    recent_epoch = int((now - timedelta(hours=5)).timestamp())
    expired_epoch = int((now - timedelta(days=1)).timestamp())
    future_epoch = int((now + timedelta(days=30)).timestamp())

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if "remotive.com" in host:
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": 501,
                            "url": "https://remotive.com/remote-jobs/data/501",
                            "title": "Remote BI Engineering Manager",
                            "company_name": "RemoteCo",
                            "category": "Data",
                            "tags": ["BI", "SQL"],
                            "job_type": "full_time",
                            "publication_date": recent_iso,
                            "candidate_required_location": "USA Only",
                            "salary": "$180k - $210k",
                            "description": "<p>Own BI engineering and warehouse governance.</p>" * 8,
                        }
                    ]
                },
            )
        if "arbeitnow.com" in host:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "slug": "bi-eng-1",
                            "company_name": "EuroCloud",
                            "title": "Senior BI & Data Platform Engineer",
                            "description": "<p>Build distributed BI pipelines and cloud analytics.</p>" * 8,
                            "remote": True,
                            "url": "https://www.arbeitnow.com/jobs/companies/eurocloud/bi-eng-1",
                            "tags": ["BI", "Data"],
                            "job_types": ["Full Time"],
                            "location": "Remote",
                            "created_at": recent_epoch,
                        }
                    ],
                    "links": {"next": None},
                },
            )
        if "himalayas.app" in host:
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "title": "Head of BI Engineering",
                            "companyName": "HimalayaTech",
                            "employmentType": "Full Time",
                            "minSalary": 200000,
                            "maxSalary": 240000,
                            "salaryPeriod": "yearly",
                            "currency": "USD",
                            "locationRestrictions": ["United States"],
                            "categories": ["Data"],
                            "seniority": ["Director"],
                            "description": "<p>Lead remote BI engineering organization.</p>" * 8,
                            "guid": "https://himalayas.app/companies/ht/jobs/head-bi",
                            "applicationLink": "https://jobs.lever.co/ht/head-bi",
                            "pubDate": recent_epoch,
                            "expiryDate": future_epoch,
                        },
                        {
                            "title": "Expired BI Role",
                            "companyName": "OldCo",
                            "description": "<p>Expired BI job.</p>" * 8,
                            "guid": "https://himalayas.app/companies/old/jobs/expired",
                            "pubDate": recent_epoch,
                            "expiryDate": expired_epoch,
                        },
                    ]
                },
            )
        raise AssertionError(f"Unexpected request URL: {request.url}")

    monkeypatch.setattr(ingestion.adapters, "_http_client", lambda **kw: _mock_client(handler, **kw))
    req = jobspy_search.JobSearchRequest(
        search_term="BI engineering",
        sites=["remotive", "arbeitnow", "himalayas"],
        is_remote=True,
        hours_old=48,
    )
    result = jobspy_search.run_search(req, "feeds-user")

    assert len(result.created) == 3
    sources = {c["source"] for c in result.created}
    assert sources == {"remotive", "arbeitnow", "himalayas"}
    assert any(s["reason"] == "expired" for s in result.skipped)
    himalayas_created = next(c for c in result.created if c["source"] == "himalayas")
    assert himalayas_created["pay_range"] == "$200,000 - $240,000/year"


def test_usajobs_unconfigured_fails_gracefully_and_configured_parses(monkeypatch):
    monkeypatch.delenv("USAJOBS_API_KEY", raising=False)
    monkeypatch.delenv("USAJOBS_USER_AGENT", raising=False)

    req = jobspy_search.JobSearchRequest(search_term="IT Specialist Data", sites=["usajobs"], is_remote=True)
    res_unconf = jobspy_search.run_search(req, "usa-unconf")
    assert res_unconf.created == []
    assert res_unconf.adapter_runs[0]["ok"] is False
    assert res_unconf.adapter_runs[0]["failure_category"] == FailureCategory.AUTH_REQUIRED.value

    future_close = (datetime.now(timezone.utc) + timedelta(days=10)).date().isoformat()
    recent_pub = datetime.now(timezone.utc).date().isoformat()
    storage.save_config(
        "usa-conf",
        AppConfig(usajobs_api_key="synthetic-usa-key", usajobs_user_agent="ops@example.test"),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization-Key"] == "synthetic-usa-key"
        assert request.headers["User-Agent"] == "ops@example.test"
        return httpx.Response(
            200,
            json={
                "SearchResult": {
                    "SearchResultItems": [
                        {
                            "MatchedObjectDescriptor": {
                                "PositionID": "FED-2026-001",
                                "PositionTitle": "Supervisory IT Specialist (DATAMGT)",
                                "OrganizationName": "General Services Administration",
                                "PositionURI": "https://www.usajobs.gov/job/999001",
                                "ApplyURI": ["https://www.usajobs.gov/job/999001/apply"],
                                "PositionLocationDisplay": "Location Negotiable After Selection, United States",
                                "PublicationStartDate": recent_pub,
                                "ApplicationCloseDate": future_close,
                                "PositionSchedule": [{"Name": "Full-Time"}],
                                "PositionRemuneration": [
                                    {"MinimumRange": "155000", "MaximumRange": "191900", "RateIntervalCode": "Per Year"}
                                ],
                                "QualificationSummary": "One year of specialized experience in federal data platforms.",
                                "UserArea": {
                                    "Details": {
                                        "RemoteIndicator": True,
                                        "JobSummary": "Lead federal enterprise data modernization.",
                                        "MajorDuties": ["Architect agency data lakehouse", "Manage BI governance"],
                                    }
                                },
                            }
                        }
                    ]
                }
            },
        )

    monkeypatch.setattr(ingestion.adapters, "_http_client", lambda **kw: _mock_client(handler, **kw))
    res_conf = jobspy_search.run_search(req, "usa-conf")
    assert len(res_conf.created) == 1
    saved = storage.load_job("usa-conf", res_conf.created[0]["id"])
    assert saved.source == "api_usajobs"
    assert saved.requisition_id == "FED-2026-001"
    assert saved.pay_range == "$155,000 - $191,900/year"


# ── 5. HTTP Backoff/Retry & Anti-Bot Fail-Fast ────────────────────────────────


def test_http_backoff_retries_transient_429_and_503():
    attempts = {"count": 0}
    sleeps = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, text="rate limited")
        if attempts["count"] == 2:
            return httpx.Response(503, text="service unavailable")
        return httpx.Response(200, json={"ok": True})

    with _mock_client(handler) as client:
        resp, err = request_with_backoff(
            client, "GET", "https://api.example.test/jobs", source="test", max_retries=3, sleep_fn=sleeps.append
        )
    assert err is None
    assert resp is not None and resp.status_code == 200
    assert attempts["count"] == 3
    assert len(sleeps) == 2
    assert sleeps[0] == 1.0  # honored Retry-After


def test_http_backoff_fails_fast_on_anti_bot_and_404():
    attempts = {"count": 0}
    sleeps = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if "challenge" in str(request.url):
            return httpx.Response(
                200,
                text='<meta content="0;url=/httpservice/retry/enablejs?sei=abc" http-equiv="refresh">',
            )
        return httpx.Response(404, text="not found")

    with _mock_client(handler) as client:
        resp1, err1 = request_with_backoff(
            client, "GET", "https://example.test/challenge", source="google", max_retries=3, sleep_fn=sleeps.append
        )
        resp2, err2 = request_with_backoff(
            client, "GET", "https://example.test/missing", source="gh", max_retries=3, sleep_fn=sleeps.append
        )

    assert resp1 is None and err1.category == FailureCategory.ANTI_BOT_BLOCKED
    assert resp2 is None and err2.category == FailureCategory.CONFIG_ERROR
    assert attempts["count"] == 2  # zero retries!
    assert sleeps == []


# ── 6. Cross-Source Deduplication & Health Metrics ────────────────────────────


def test_cross_source_dedup_by_ats_url_and_health_duplicate_rate(monkeypatch):
    recent = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": 88,
                        "requisition_id": "R-88",
                        "title": "Principal Platform Engineer",
                        "company_name": "Acme Cloud",
                        "absolute_url": "https://boards.greenhouse.io/acmecloud/jobs/88",
                        "location": {"name": "Remote"},
                        "first_published": recent,
                        "content": "<p>Build distributed cloud platform infrastructure.</p>" * 8,
                    }
                ]
            },
        )

    monkeypatch.setattr(ingestion.adapters, "_http_client", lambda **kw: _mock_client(handler, **kw))
    req = jobspy_search.JobSearchRequest(
        search_term="platform engineer",
        sites=["greenhouse"],
        ats_boards={"greenhouse": ["acmecloud"]},
        is_remote=True,
    )
    r1 = jobspy_search.run_search(req, "dedup-u")
    r2 = jobspy_search.run_search(req, "dedup-u")
    assert len(r1.created) == 1
    assert len(r2.created) == 0
    assert r2.skipped[0]["reason"] == "duplicate"

    # Now simulate Indeed returning the same role via job_url_direct (different board URL + slight title diff)
    monkeypatch.setattr(
        jobspy_search,
        "scrape_jobs",
        lambda **kw: pd.DataFrame([
            {
                "title": "Principal Platform Engineer (US Remote)",
                "company": "Acme Cloud Inc.",
                "job_url": "https://www.indeed.com/viewjob?jk=xyz999",
                "job_url_direct": "https://boards.greenhouse.io/acmecloud/jobs/88?utm_source=indeed",
                "site": "indeed",
                "is_remote": True,
                "description": "Same job cross-posted to Indeed. " * 10,
            }
        ]),
    )
    r3 = jobspy_search.run_search(
        jobspy_search.JobSearchRequest(search_term="platform engineer", sites=["indeed"], is_remote=True),
        "dedup-u",
    )
    assert r3.created == []
    assert r3.skipped[0]["reason"] == "duplicate"

    health = ingestion.build_health_report("dedup-u")
    gh = health["adapters"]["greenhouse"]
    assert gh["total_runs"] == 2
    assert gh["total_created"] == 1
    assert gh["total_duplicates"] == 1
    assert gh["duplicate_rate"] == 0.5
    assert gh["last_successful_run"]
    assert health["freshness"]["ats_greenhouse"]["active_jobs"] == 1
    assert health["dedup"]["index_coverage_ratio"] == 1.0


# ── 7. API Endpoints, Config Preservation & Scheduler Log Retention ───────────


def test_ingestion_health_and_adapters_endpoints_and_config_preservation(authed_client):
    r_adapters = authed_client.get("/api/ingestion/adapters")
    assert r_adapters.status_code == 200
    names = {a["name"] for a in r_adapters.json()["adapters"]}
    assert {"greenhouse", "lever", "ashby", "remotive", "arbeitnow", "himalayas", "usajobs", "indeed", "google"} <= names

    r_health = authed_client.get("/api/ingestion/health")
    assert r_health.status_code == 200
    body = r_health.json()
    assert "overall_status" in body and "adapters" in body and "freshness" in body and "dedup" in body

    # Config roundtrip & preservation for legacy Settings clients
    r_put = authed_client.put(
        "/api/config",
        json={"ats_boards": {"greenhouse": ["databricks", "stripe"]}, "serpapi_api_key": "k-123"},
    )
    assert r_put.status_code == 200
    assert r_put.json()["ats_boards"] == {"greenhouse": ["databricks", "stripe"]}
    assert r_put.json()["serpapi_api_key"] == "k-123"

    # Legacy client omits ats_boards / serpapi_api_key -> preserved
    r_legacy = authed_client.put("/api/config", json={"scheduled_search_terms": ["Data Architect"]})
    assert r_legacy.status_code == 200
    assert r_legacy.json()["ats_boards"] == {"greenhouse": ["databricks", "stripe"]}
    assert r_legacy.json()["serpapi_api_key"] == "k-123"


def test_scheduler_run_log_retention_is_per_user_and_sorted_by_timestamp(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler, "LOG_DIR", tmp_path)

    # Create 35 logs for an alphabetically-later user ("u_zzz") and 2 logs for "3d00_active"
    for i in range(35):
        p = tmp_path / f"run_u_zzz_20261201_{i:06d}.json"
        p.write_text(json.dumps({"user_id": "u_zzz", "seq": i}))
    for i in range(2):
        p = tmp_path / f"run_3d00_active_20261209_{i:06d}.json"
        p.write_text(json.dumps({"user_id": "3d00_active", "seq": i}))

    scheduler._save_run_log({"user_id": "u_zzz", "started_at": "2026-12-10T00:00:00+00:00"})

    # Active user's logs must NEVER be evicted by u_zzz
    active_files = list(tmp_path.glob("run_3d00_active_*.json"))
    zzz_files = list(tmp_path.glob("run_u_zzz_*.json"))
    assert len(active_files) == 2
    assert len(zzz_files) == 30

    # get_recent_logs must return newest timestamp first regardless of user_id prefix
    recent = scheduler.get_recent_logs(5)
    assert recent[0]["user_id"] == "u_zzz"  # 2026-12-10
    assert any(r["user_id"] == "3d00_active" for r in recent[:3])  # 2026-12-09 ahead of 2026-12-01
