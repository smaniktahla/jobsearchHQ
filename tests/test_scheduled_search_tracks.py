"""A saved settings change must reach the actual scheduled board searches."""
from pathlib import Path

import pandas as pd
import pytest

import auth
import jobspy_search
import main
import scheduler
import storage
from models import AppConfig


@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient
    from http.cookies import SimpleCookie
    from starlette.responses import Response

    monkeypatch.setattr(auth, "is_setup_complete", lambda: True)
    monkeypatch.setattr(auth, "get_session_secret", lambda: "synthetic-session-secret")
    monkeypatch.setattr(scheduler, "update_schedule", lambda *args: None)
    response = Response()
    auth.set_session_cookie(response, "tracks-test", "test@example.test", "Test")
    test_client = TestClient(main.app)
    test_client.cookies.set(
        auth.COOKIE_NAME, SimpleCookie(response.headers["set-cookie"])[auth.COOKIE_NAME].value
    )
    return test_client


@pytest.fixture
def offline_search(monkeypatch):
    requests = []
    monkeypatch.setattr(scheduler.email_intake, "process_linkedin_alerts", lambda _: {
        "created": [], "emails_processed": 0, "count_created": 0, "count_skipped": 0, "count_errors": 0,
    })
    monkeypatch.setattr(scheduler.auto_approve, "run", lambda *a: {"approved": []})
    monkeypatch.setattr(scheduler, "_save_run_log", lambda _: None)
    monkeypatch.setattr(
        jobspy_search, "run_search",
        lambda req, _: requests.append(req) or jobspy_search.JobSearchResult()
    )
    return requests


def test_settings_roundtrip_then_run_search_tracks(client, offline_search):
    track = {"name": "Remote contracts", "terms": ["ERP migration", " SQL reconciliation ", "ERP migration"],
             "job_type": "contract", "work_mode": "remote"}
    company_sites = [{"company": "Example", "url": "https://example.test/careers"}]
    settings = {"scheduled_search_terms": ["Data director"], "scheduled_search_sites": ["indeed", "google"],
                "scheduled_search_job_type": "fulltime", "scheduled_search_remote": False,
                "scheduled_search_hybrid": True, "scheduled_company_sites": company_sites,
                "scheduled_search_tracks": [track]}
    assert client.put("/api/config", json=settings).status_code == 200
    saved = client.get("/api/config").json()
    assert saved["scheduled_search_job_type"] == "fulltime"
    stored_track, = saved["scheduled_search_tracks"]
    assert all(stored_track[k] == v for k, v in track.items())
    assert len(stored_track["id"]) == 32

    # Exercise the same route as the Run Pipeline Now button and the same
    # run_daily_pipeline entry point the scheduler calls.
    result = client.post("/api/scheduler/run-now")
    assert result.status_code == 200
    assert not result.json()["errors"]
    assert [(r.search_term, r.job_type, r.work_modes, r.is_remote) for r in offline_search] == [
        ("ERP migration", "contract", ["remote"], True),
        ("SQL reconciliation", "contract", ["remote"], True),
        ("Data director", "fulltime", ["hybrid"], False),
    ]
    assert all(r.sites == ["indeed", "google"] for r in offline_search)
    assert [len(r.company_sites) for r in offline_search] == [0, 0, 1]
    assert [r["track"] for r in result.json()["search_results"]] == ["Remote contracts", "Remote contracts", "Primary"]


def test_legacy_settings_remain_unfiltered_and_a_track_works_without_primary(offline_search):
    config = AppConfig.model_validate({"scheduled_search_terms": ["Finance"], "scheduled_search_sites": ["indeed"]})
    assert config.scheduled_search_tracks == []
    storage.save_config("tracks-test", config)
    scheduler.run_daily_pipeline("tracks-test")
    assert [(r.search_term, r.job_type) for r in offline_search] == [("Finance", "")]

    offline_search.clear()
    storage.save_config("tracks-test", AppConfig(scheduled_search_tracks=[
        {"name": "Reporting", "terms": ["Power BI"], "job_type": "parttime", "work_mode": "any"}
    ]))
    scheduler.run_daily_pipeline("tracks-test")
    assert [(r.search_term, r.job_type, r.work_modes) for r in offline_search] == [("Power BI", "parttime", [])]


def test_settings_legacy_clients_preserve_tracks_and_explicit_clear_works(client):
    track = {"name": "Contract", "terms": ["SQL"], "job_type": "contract", "work_mode": "remote"}
    settings = {"scheduled_search_job_type": "parttime", "scheduled_search_tracks": [track]}
    assert client.put("/api/config", json=settings).status_code == 200
    r = client.put("/api/config", json={"scheduled_search_terms": ["Different term"]})
    preserved, = r.json()["scheduled_search_tracks"]
    assert all(preserved[k] == v for k, v in track.items())
    assert r.json()["scheduled_search_job_type"] == "parttime"
    assert client.put("/api/config", json={"scheduled_search_job_type": "invalid"}).status_code == 422
    r = client.put("/api/config", json={"scheduled_search_tracks": [], "scheduled_search_job_type": ""})
    assert r.json()["scheduled_search_tracks"] == []
    assert r.json()["scheduled_search_job_type"] == ""


def test_board_filter_sent_without_overriding_google_query(monkeypatch):
    captured = []
    def scrape(**kwargs):
        captured.append(kwargs)
        return pd.DataFrame()
    monkeypatch.setattr(jobspy_search, "scrape_jobs", scrape)
    req = jobspy_search.JobSearchRequest(search_term="ERP migration", sites=["google", "indeed"],
                                         work_modes=["remote"], job_type="contract")
    jobspy_search.run_search(req, "tracks-test")
    jobspy_search.run_search(req.model_copy(update={"job_type": ""}), "tracks-test")
    assert captured[0]["job_type"] == "contract" and captured[0]["is_remote"] is True
    assert "google_search_term" not in captured[0]
    assert "job_type" not in captured[1] and "google_search_term" in captured[1]


def test_typed_board_search_rejects_explicit_mismatch(monkeypatch):
    monkeypatch.setattr(jobspy_search, "scrape_jobs", lambda **kwargs: pd.DataFrame([
        {"title": "Analyst", "company": "Example", "job_url": "https://example.test/job",
         "site": "indeed", "job_type": ["fulltime"]},
    ]))
    req = jobspy_search.JobSearchRequest(search_term="analyst", sites=["indeed"], job_type="contract")
    result = jobspy_search.run_search(req, "tracks-test")
    assert result.created == []
    assert result.skipped[0]["reason"] == "job type mismatch"


def test_settings_template_reads_and_writes_track_fields():
    html = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text()
    assert 'id="cfg-sched-track-template"' in html
    assert "scheduled_search_tracks:scheduledTracks" in html
    assert "(c.scheduled_search_tracks||[]).forEach(addScheduledTrack)" in html
    assert "scheduled_search_job_type:document.getElementById('cfg-sched-job-type').value" in html


def test_imported_job_retains_pipeline_and_resume_with_no_auto_approval(client, monkeypatch):
    import auto_approve
    import lanes
    import scoring
    from models import Job, ScoreBreakdown

    settings = {"scheduled_search_sites": ["indeed"], "auto_score_new_jobs": True,
                "scheduled_search_tracks": [{"name": "Gigs", "terms": ["SQL"], "job_type": "contract",
                                             "resume_lane": "contract", "auto_process": False}]}
    saved = client.put("/api/config", json=settings).json()
    track_id = saved["scheduled_search_tracks"][0]["id"]
    monkeypatch.setattr(scheduler.email_intake, "process_linkedin_alerts", lambda _: {"error": "disabled"})
    monkeypatch.setattr(scheduler, "_save_run_log", lambda _: None)
    calls = []
    monkeypatch.setattr(scoring, "score_job", lambda *args: calls.append(args))
    monkeypatch.setattr(jobspy_search, "scrape_jobs", lambda **kwargs: pd.DataFrame([
        {"title": "SQL Analyst", "company": "Synthetic", "job_url": "https://example.test/contracts/1",
         "site": "indeed", "job_type": ["contract"], "description": "Details " * 35, "is_remote": True}
    ]))
    result = client.post("/api/scheduler/run-now").json()
    assert result["search_results"][0]["created"] == 1
    assert calls == []
    row, = client.get("/api/jobs?slim=true").json()
    assert row["search_pipeline_name"] == "Gigs"
    assert row["search_pipeline_id"] == track_id
    assert row["resume_lane"] == "contract"
    job = storage.load_job("tracks-test", row["id"])
    job.score = ScoreBreakdown(skills_match=4, scope_impact=3, pay_alignment=2, recommended_resume="director")
    assert lanes.resolve(job, "tracks-test", ["director", "base"]) == ("contract", "pipeline")
    with pytest.raises(ValueError, match="contract"):
        scoring.generate_tailored_resume(job, "tracks-test")
    job.resume_lane_override = "base"
    assert lanes.resolve(job, "tracks-test", ["director", "base"]) == ("base", "manual")
    # The dashboard can be separated without moving or duplicating earlier job records.
    monkeypatch.setattr(Job, "ready_to_apply", property(lambda self: True))
    job.score_override = None
    assert auto_approve.is_eligible(Job(score=ScoreBreakdown(skills_match=4, scope_impact=3, pay_alignment=2)), 0)
    assert not auto_approve.is_eligible(job, 0)
    result = client.post("/api/scheduler/run-now").json()
    assert result["search_results"][0]["created"] == 0
    assert len(client.get("/api/jobs?slim=true").json()) == 1
