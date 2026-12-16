"""Tests for Indeed scraping (GraphQL URL lookup, board remote+city workaround, liveness)
and multi-section career-site JD extraction (e.g. Radancy/Kenexa postings with split fields).
"""
import json
import math
from unittest.mock import MagicMock

import pandas as pd
import pytest

import company_site_search
import intake
import jd_cleanup
import job_liveness
import jobspy_search
import storage


# ── Indeed URL parsing & GraphQL lookup ───────────────────────────────────────

@pytest.mark.parametrize("url,expected", [
    ("https://www.indeed.com/viewjob?jk=abcdef1234567890", "abcdef1234567890"),
    ("https://indeed.com/viewjob?cmp=Acme&jk=abcdef1234567890&vjs=3", "abcdef1234567890"),
    ("https://www.indeed.com/jobs?q=architect&l=Remote&vjk=1234567890abcdef", "1234567890abcdef"),
    ("https://www.indeed.com/rc/clk?jk=fedcba0987654321&bb=xyz", "fedcba0987654321"),
    ("https://uk.indeed.com/viewjob?jk=ukjobkey12345678", "ukjobkey12345678"),
    ("https://careers.example.test/job/123/?codes=1-INDEED&jk=ignored123456", ""),
    ("https://www.indeed.com/viewjob?jk=bad;drop", ""),
    ("https://www.indeed.com/jobs?q=architect", ""),
])
def test_extract_indeed_job_key(url, expected):
    assert company_site_search._extract_indeed_job_key(url) == expected


@pytest.mark.parametrize("url,expected", [
    ("https://www.indeed.com/viewjob?jk=abcdef1234567890", ("US", "en-US")),
    ("https://indeed.com/viewjob?jk=abcdef1234567890", ("US", "en-US")),
    ("https://m.indeed.com/viewjob?jk=abcdef1234567890", ("US", "en-US")),
    ("https://uk.indeed.com/viewjob?jk=abcdef1234567890", ("GB", "en-GB")),
    ("https://ca.indeed.com/viewjob?jk=abcdef1234567890", ("CA", "en-CA")),
    ("https://de.indeed.com/viewjob?jk=abcdef1234567890", ("DE", "de-DE")),
])
def test_indeed_country_locale(url, expected):
    assert company_site_search._indeed_country_locale(url) == expected


def test_format_indeed_compensation_variants():
    assert company_site_search._format_indeed_compensation({
        "currencyCode": "USD",
        "baseSalary": {"unitOfWork": "YEAR", "range": {"min": 120000, "max": 180000}},
    }) == "$120,000 - $180,000/year"
    assert company_site_search._format_indeed_compensation({
        "estimated": {
            "currencyCode": "USD",
            "baseSalary": {"unitOfWork": "HOUR", "range": {"min": 75.5, "max": 95}},
        },
    }) == "$75.50 - $95/hour"
    assert company_site_search._format_indeed_compensation({
        "currencyCode": "USD",
        "baseSalary": {"unitOfWork": "YEAR", "range": {"min": 140000}},
    }) == "From $140,000/year"
    assert company_site_search._format_indeed_compensation({
        "currencyCode": "GBP",
        "baseSalary": {"unitOfWork": "YEAR", "range": {"value": 90000}},
    }) == "GBP 90,000/year"


def _mock_httpx_post(monkeypatch, payload: dict, status_code: int = 200):
    calls = []

    class FakeResp:
        def __init__(self):
            self.status_code = status_code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return payload

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, json=None):
            calls.append((url, self.kwargs.get("headers"), json))
            return FakeResp()

        def get(self, url):
            raise AssertionError(f"Unexpected HTML GET fallback to {url}")

    monkeypatch.setattr(company_site_search.httpx, "Client", FakeClient)
    return calls


def test_indeed_url_scrape_uses_graphql_and_canonicalizes_vjk(monkeypatch):
    desc_html = (
        "<div><h2>Responsibilities</h2>"
        "<p>Lead enterprise data integration and migration architecture across CRM and ERP systems. "
        "Define reusable integration standards, mentor engineers, and partner with stakeholders.</p>"
        "<h2>Qualifications</h2>"
        "<ul><li>10+ years of integration and data architecture experience</li></ul></div>"
    )
    calls = _mock_httpx_post(monkeypatch, {
        "data": {
            "jobData": {
                "results": [{
                    "job": {
                        "key": "abcdef1234567890",
                        "title": "Integration Architect",
                        "sourceEmployerName": "Acme Software Inc.",
                        "employer": {"name": "Acme Software"},
                        "description": {"html": desc_html},
                        "location": {"city": "Reston", "admin1Code": "VA", "countryCode": "US"},
                        "attributes": [{"key": "DSQF7"}],
                        "compensation": {
                            "currencyCode": "USD",
                            "baseSalary": {"unitOfWork": "YEAR", "range": {"min": 130000, "max": 185000}},
                        },
                    }
                }]
            }
        }
    })

    parsed = intake.process_intake(
        "url_scrape",
        "https://www.indeed.com/jobs?q=architect&vjk=abcdef1234567890",
    )
    assert len(calls) == 1
    assert calls[0][0] == company_site_search.INDEED_API_URL
    assert calls[0][1]["indeed-co"] == "US"
    assert parsed["title"] == "Integration Architect"
    assert parsed["company"] == "Acme Software"
    assert parsed["url"] == "https://www.indeed.com/viewjob?jk=abcdef1234567890"
    assert parsed["pay_range"] == "$130,000 - $185,000/year"
    assert "Responsibilities" in parsed["raw_jd"]
    assert "Qualifications" in parsed["raw_jd"]
    assert not jd_cleanup.is_junk_jd(parsed["raw_jd"])


def test_indeed_missing_job_reports_unavailable_without_403_fallback(monkeypatch):
    _mock_httpx_post(monkeypatch, {"data": {"jobData": {"results": []}}})

    parsed = intake.process_intake("url_scrape", "https://www.indeed.com/viewjob?jk=0000000000000000")
    assert parsed["raw_jd"].startswith("(Failed to scrape URL:")
    assert "not found or has expired" in parsed["raw_jd"]


def test_job_liveness_uses_indeed_graphql(monkeypatch):
    monkeypatch.setattr(job_liveness, "_throttle", lambda host: None)

    _mock_httpx_post(monkeypatch, {
        "data": {"jobData": {"results": [{
            "job": {
                "key": "abcdef1234567890",
                "title": "Data Architect",
                "employer": {"name": "Acme"},
                "description": {"html": "<p>Responsibilities: own data architecture " + ("x" * 300) + "</p>"},
                "location": {},
                "attributes": [],
                "compensation": None,
            }
        }]}}
    })
    assert job_liveness.check_url("https://www.indeed.com/viewjob?jk=abcdef1234567890") == ("open", "Indeed listing active")

    _mock_httpx_post(monkeypatch, {"data": {"jobData": {"results": []}}})
    assert job_liveness.check_url("https://www.indeed.com/viewjob?jk=0000000000000000") == ("closed", "Indeed listing not found")


# ── Multi-section career-site extraction (Radancy/Kenexa/Phenom) ──────────────

def test_extract_phenom_combines_split_jd_sections_and_prefers_richest_blob():
    boilerplate = (
        "As a leading software provider for project-based businesses, ExampleCo delivers "
        "solutions to help organizations thrive in a collaborative values-driven culture. " * 6
    ).strip()
    responsibilities = (
        "<div data-field='responsibilities'><p>Design, govern, and modernize the enterprise "
        "integration and data fabric across CRM, billing, and ERP systems.</p>"
        "<ul><li>Define API and iPaaS integration standards.</li>"
        "<li>Lead data migration architecture for new system rollouts.</li></ul></div>"
    )
    qualifications = (
        "<div data-field='qualifications'><ul>"
        "<li>12+ years of experience in enterprise architecture and data migration.</li>"
        "<li>Deep knowledge of Salesforce, ERP integration, and cloud data platforms.</li>"
        "</ul></div>"
    )
    compensation = (
        "<div data-field='compensation'>The U.S. salary range for this position is "
        "$125,000.00-$195,000.00 depending on experience and location.</div>"
    )

    # Put boilerplate-only JSON-LD *before* the rich career-site JSON blob to ensure we pick the richest one.
    jsonld_blob = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": "Data Migration & Integration Architect",
        "description": boilerplate,
        "hiringOrganization": {"name": "ExampleCo"},
    }
    cws_blob = {
        "company_name": "ExampleCo",
        "ref": "99001BR",
        "title": "Data Migration & Integration Architect",
        "primary_city": "Herndon",
        "primary_state": "VA",
        "primary_country": "US",
        "location_type": "Remote",
        "primary_category": "Information Technology",
        "open_date": "December 10, 2026",
        "description": f"<div class='jd-description'>{boilerplate}</div>",
        "responsibilities": responsibilities,
        "qualifications": qualifications,
        "compensation": compensation,
        "salary": "",
    }
    html = (
        f"<html><head>"
        f"<script type='application/ld+json'>{json.dumps(jsonld_blob)}</script>"
        f"<script>window.__JOB_DATA__ = {json.dumps(cws_blob)};</script>"
        f"</head><body><h1>Data Migration & Integration Architect</h1></body></html>"
    )

    job = company_site_search._parse_job_page(
        "https://careers.exampleco.test/job/12345/data-migration-architect/?codes=1-INDEED",
        html,
        "ExampleCo",
    )
    assert job.extraction_method == "phenom_json"
    assert job.title == "Data Migration & Integration Architect"
    assert job.company == "ExampleCo"
    assert job.location == "Herndon, VA, US (Remote)"
    assert job.pay_range == "$125,000.00-$195,000.00"
    assert "Job ID: 99001BR" in job.raw_jd
    assert "Responsibilities" in job.raw_jd
    assert "enterprise integration and data fabric" in job.raw_jd
    assert "Qualifications" in job.raw_jd
    assert "12+ years of experience" in job.raw_jd
    assert "$125,000.00-$195,000.00" in job.raw_jd
    assert not jd_cleanup.is_junk_jd(job.raw_jd)


def test_extract_structured_jd_sections_deduplicates_overlapping_fields():
    full_desc = "Responsibilities\nBuild reliable data pipelines.\n\nQualifications\n10+ years SQL."
    body = company_site_search._extract_structured_jd_sections({
        "description": full_desc,
        "responsibilities": "Build reliable data pipelines.",
        "qualifications": "10+ years SQL.",
    })
    assert body.count("Build reliable data pipelines.") == 1
    assert body.count("10+ years SQL.") == 1


def test_boilerplate_jsonld_falls_back_to_richer_html_dom():
    boilerplate = "ExampleCo is a global innovator focused on helping teams work better together. " * 6
    jsonld = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": "Principal Data Architect",
        "description": boilerplate,
        "hiringOrganization": {"name": "ExampleCo"},
    }
    html = (
        f"<html><head><script type='application/ld+json'>{json.dumps(jsonld)}</script></head>"
        f"<body><h1>Principal Data Architect</h1>"
        f"<section><h2>Responsibilities</h2>"
        f"<p>Architect enterprise analytics platforms, define governance standards, lead migrations, "
        f"and collaborate with engineering leadership across multiple product lines. " + ("Details. " * 40) + "</p>"
        f"<h2>Qualifications</h2><p>10+ years of experience in data architecture, SQL, and cloud platforms. "
        f"Salary range: $160,000 – $200,000.</p></section></body></html>"
    )
    job = company_site_search._parse_job_page("https://careers.exampleco.test/job/1", html, "ExampleCo")

    assert job.extraction_method == "html_text"
    assert job.title == "Principal Data Architect"
    assert job.company == "ExampleCo"
    assert job.pay_range == "$160,000 – $200,000"
    assert "Responsibilities" in job.raw_jd
    assert "Qualifications" in job.raw_jd


# ── JobSpy Indeed remote+city workaround & row parsing ───────────────────────

def test_indeed_remote_with_city_splits_and_clears_indeed_location(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    seen = []

    def fake_scrape(**kwargs):
        seen.append(kwargs)
        site = kwargs["site_name"][0]
        return pd.DataFrame([{
            "title": f"{site} Data Architect",
            "company": "Synthetic Corp",
            "site": site,
            "job_url": f"https://www.{site}.com/viewjob?jk=1234567890abcdef",
            "job_url_direct": "https://careers.synthetic.test/jobs/42" if site == "indeed" else float("nan"),
            "location": "Herndon, VA, USA" if site == "indeed" else "Washington, DC",
            "is_remote": True,
            "description": "Responsibilities: architect cloud data platforms. " * 10,
            "min_amount": 150000.0,
            "max_amount": 190000.0,
            "interval": "yearly",
        }])

    monkeypatch.setattr(jobspy_search, "scrape_jobs", fake_scrape)

    req = jobspy_search.JobSearchRequest(
        search_term="Data Architect",
        location="Washington, DC",
        sites=["indeed", "linkedin"],
        work_modes=["remote"],
    )
    res = jobspy_search._run_board_search(req, "u-remote-split")
    assert len(seen) == 2
    assert seen[0]["site_name"] == ["indeed"] and seen[0]["location"] == ""
    assert seen[1]["site_name"] == ["linkedin"] and seen[1]["location"] == "Washington, DC"
    assert res.total_scraped == 2
    assert len(res.created) == 2

    saved_jobs = {j.source: j for j in storage.load_all_jobs("u-remote-split")}
    indeed_job = saved_jobs["jobspy_indeed"]
    assert indeed_job.ats_url == "https://careers.synthetic.test/jobs/42"
    assert "Herndon, VA, USA (Remote)" in indeed_job.notes
    assert saved_jobs["jobspy_linkedin"].ats_url == ""


def test_indeed_non_remote_keeps_city_location(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    seen = []
    monkeypatch.setattr(jobspy_search, "scrape_jobs", lambda **kw: seen.append(kw) or pd.DataFrame())

    req = jobspy_search.JobSearchRequest(
        search_term="Data Architect",
        location="Washington, DC",
        sites=["indeed"],
        is_remote=False,
        work_modes=["hybrid", "onsite"],
    )
    jobspy_search._run_board_search(req, "u-local")
    assert len(seen) == 1
    assert seen[0]["site_name"] == ["indeed"]
    assert seen[0]["location"] == "Washington, DC"
    assert seen[0]["is_remote"] is False


def test_refresh_from_url_preserves_existing_jd_on_scrape_failure(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from http.cookies import SimpleCookie
    from starlette.responses import Response
    import auth
    import main
    from models import Job

    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auth, "is_setup_complete", lambda: True)
    monkeypatch.setattr(auth, "get_session_secret", lambda: "synthetic-session-secret")
    monkeypatch.setattr(main, "process_intake", lambda source, raw, user_id="": {
        "raw_jd": "(Failed to scrape URL: Indeed job listing was not found or has expired)",
        "title": "",
        "company": "",
        "source": "url_scrape",
        "url": raw,
        "pay_range": "",
    })

    job = Job(
        title="Data Architect",
        company="Synthetic Corp",
        url="https://www.indeed.com/viewjob?jk=0000000000000000",
        raw_jd="Existing JD text that must not be overwritten.",
    )
    storage.save_job("refresh-test", job)

    response = Response()
    auth.set_session_cookie(response, "refresh-test", "test@example.test", "Test")
    client = TestClient(main.app)
    client.cookies.set(
        auth.COOKIE_NAME, SimpleCookie(response.headers["set-cookie"])[auth.COOKIE_NAME].value
    )

    r = client.post(f"/api/jobs/{job.id}/refresh-from-url")
    assert r.status_code == 502
    assert "not found or has expired" in r.json()["detail"]
    reloaded = storage.load_job("refresh-test", job.id)
    assert reloaded.raw_jd == "Existing JD text that must not be overwritten."
