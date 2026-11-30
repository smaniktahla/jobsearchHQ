"""Queue contract follow-ups: per-job document folders, archived jobs stay archived, canonical-URL /
ATS / requisition dedup, and idempotent application results with an unconfirmed-submission hold."""
import pytest
from fastapi.testclient import TestClient

import auth
import docx_builder
import main
import storage
from models import CoverLetter, Job, JobStatus, MarketLane, ReviewStatus, ScoreBreakdown, User

ADMIN = "test-admin"
KEY = "test-agent-key"


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(auth, "SYSTEM_CONFIG_PATH", storage.SYSTEM_CONFIG_PATH)
    auth.save_system_config({"admin_user_id": ADMIN, "agent_api_key": KEY})
    return TestClient(main.app, headers={"X-API-Key": KEY})


def ready_job(tmp_path, **kw):
    resume = tmp_path / f"r-{kw.get('company', 'x')}.docx"; resume.write_text("resume")
    letter = tmp_path / f"l-{kw.get('company', 'x')}.docx"; letter.write_text("letter")
    j = Job(title=kw.pop("title", "Director"), company=kw.pop("company", "Acme"), raw_jd="x" * 300,
            url=kw.pop("url", "https://jobs.example.com/1"), **kw)
    j.set_model_score(ScoreBreakdown(skills_match=4, scope_impact=3, pay_alignment=2, total=9,
                                     recommended_lane=MarketLane.CONTRACT, recommended_resume="base"))
    j.status, j.review_status = JobStatus.SCORED, ReviewStatus.APPROVED
    j.tailored_resume_docx = str(resume)
    j.cover_letters = [CoverLetter(job_id=j.id, variant="direct", content="Dear team", docx_path=str(letter))]
    return j


# ── 1. per-job document folders ──────────────────────────────────────────────
def test_same_company_and_title_get_separate_files():
    a = docx_builder._job_out_dir(ADMIN, "job-a")
    b = docx_builder._job_out_dir(ADMIN, "job-b")
    assert a != b and a.name == "job-a" and a.parent == storage.get_generated_dir(ADMIN) and a.is_dir()


# ── 2. archived jobs stay archived ───────────────────────────────────────────
def test_saving_an_archived_job_keeps_it_archived():
    j = Job(title="T", company="C", url="https://x.example.com/1")
    storage.save_job(ADMIN, j)
    assert storage.archive_job(ADMIN, j.id)
    loaded = storage.load_job(ADMIN, j.id)
    loaded.notes = "rejection email arrived"
    storage.save_job(ADMIN, loaded)
    assert not (storage.get_user_dir(ADMIN) / "jobs" / f"{j.id}.json").exists()
    assert storage.load_job(ADMIN, j.id).notes == "rejection email arrived"
    assert all(e["archived"] for e in storage.load_dedup_index(ADMIN) if e["id"] == j.id)
    assert storage.unarchive_job(ADMIN, j.id)                      # the explicit path still works
    assert (storage.get_user_dir(ADMIN) / "jobs" / f"{j.id}.json").exists()


def test_job_writes_leave_no_temp_files():
    storage.save_job(ADMIN, Job(title="T", company="C"))
    assert not [p for p in (storage.get_user_dir(ADMIN) / "jobs").iterdir() if p.name.endswith(".tmp")]


# ── 3. dedup ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("a,b", [
    ("https://www.linkedin.com/jobs/view/123/?trk=abc&refId=x", "linkedin.com/jobs/view/123"),
    ("https://boards.example.com/j/9?utm_source=mail&gh_jid=9", "https://boards.example.com/j/9/?gh_jid=9"),
    ("https://www.indeed.com/viewjob?jk=abc&from=serp", "https://indeed.com/viewjob?jk=abc"),
])
def test_tracking_parameters_do_not_hide_duplicates(a, b):
    assert storage._normalize_url(a) == storage._normalize_url(b)
    assert storage._normalize_url(storage._normalize_url(a)) == storage._normalize_url(a)   # idempotent


def test_identity_parameters_are_kept():
    assert storage._normalize_url("https://indeed.com/viewjob?jk=a") != storage._normalize_url("https://indeed.com/viewjob?jk=b")


def test_ats_link_and_requisition_match():
    j = Job(title="Data Lead", company="Acme", url="https://board.example.com/1",
            ats_url="https://acme.wd1.myworkdayjobs.com/job/77", requisition_id="R-77")
    storage.save_job(ADMIN, j)
    idx = storage.load_dedup_index(ADMIN)
    assert storage.find_in_dedup_index(idx, "", "", "https://acme.wd1.myworkdayjobs.com/job/77?src=li")["id"] == j.id
    assert storage.find_in_dedup_index(idx, "Different title", "Acme", "", requisition_id="r-77")["id"] == j.id
    assert storage.find_in_dedup_index(idx, "Different title", "Other Co", "", requisition_id="R-77") is None


def test_old_index_entries_are_compared_canonically():
    j = Job(title="A", company="B", url="https://x.example.com/p/1")
    storage.save_job(ADMIN, j)
    raw = storage._load_dedup_raw(ADMIN)
    raw[0]["url_key"] = "https://www.x.example.com/p/1?utm_campaign=z"     # written by an older version
    storage._save_dedup_index(ADMIN, raw)
    assert storage.find_in_dedup_index(storage.load_dedup_index(ADMIN), "", "", "x.example.com/p/1")["id"] == j.id


def test_manual_add_returns_the_existing_job(monkeypatch):
    monkeypatch.setattr(auth, "is_setup_complete", lambda: True)
    monkeypatch.setattr(auth, "get_session_secret", lambda: "synthetic-session-secret")
    user = User(id=ADMIN, email="a@example.test", name="A")
    main.app.dependency_overrides[main.get_current_user] = lambda: user
    try:
        c = TestClient(main.app)
        body = {"raw_jd": "x" * 200, "title": "Data Lead", "company": "Acme", "url": "https://www.example.com/jobs/5?utm_source=a"}
        first = c.post("/api/jobs", json=body).json()
        second = c.post("/api/jobs", json={**body, "url": "https://example.com/jobs/5"}).json()
        assert second["id"] == first["id"] and second.get("duplicate") is True
        assert len(storage.load_all_jobs(ADMIN)) == 1
    finally:
        main.app.dependency_overrides.clear()


# ── 4. idempotent application results + unconfirmed hold ─────────────────────
def test_repeat_confirmed_report_is_a_no_op(api, tmp_path):
    j = ready_job(tmp_path); storage.save_job(ADMIN, j)
    body = {"status": "applied", "notes": "JobPilot run r1", "run_id": "r1", "idempotency_key": f"{j.id}:r1:confirmed",
            "outcome": "confirmed", "evidence": {"url": "https://acme.example.com/thanks", "text_sha256": "ab" * 32}}
    assert api.post(f"/api/agent/jobs/{j.id}/application-result", json=body).status_code == 200
    first = storage.load_job(ADMIN, j.id)
    assert api.post(f"/api/agent/jobs/{j.id}/application-result", json=body).status_code == 200
    again = storage.load_job(ADMIN, j.id)
    assert first.status == again.status == JobStatus.APPLIED
    assert len(again.submissions) == 1 and len(again.status_history) == len(first.status_history)
    assert again.notes.count("JobPilot run r1") == 1 and again.submissions[0].evidence["url"].endswith("/thanks")


def test_plain_repeat_applied_does_not_duplicate_history(api, tmp_path):
    j = ready_job(tmp_path); storage.save_job(ADMIN, j)
    for _ in range(2):
        api.post(f"/api/agent/jobs/{j.id}/application-result", json={"status": "applied"})
    assert len(storage.load_job(ADMIN, j.id).status_history) == 1


def test_unconfirmed_holds_the_job_out_of_the_queue(api, tmp_path):
    j = ready_job(tmp_path); storage.save_job(ADMIN, j)
    assert j.id in [x["id"] for x in api.get("/api/agent/ready-queue").json()["jobs"]]
    r = api.post(f"/api/agent/jobs/{j.id}/application-result", json={"status": "applied", "outcome": "unconfirmed",
                 "run_id": "r2", "idempotency_key": f"{j.id}:r2:unconfirmed", "notes": "confirmation not seen"})
    assert r.status_code == 200 and r.json()["submission_unconfirmed"] is True
    held = storage.load_job(ADMIN, j.id)
    assert held.status == JobStatus.SCORED and not held.applied_at        # never marked applied
    assert j.id not in [x["id"] for x in api.get("/api/agent/ready-queue").json()["jobs"]]
    # confirmed later: applied, hold gone
    api.post(f"/api/agent/jobs/{j.id}/application-result", json={"status": "applied", "outcome": "confirmed",
             "run_id": "r2", "idempotency_key": f"{j.id}:r2:confirmed"})
    done = storage.load_job(ADMIN, j.id)
    assert done.status == JobStatus.APPLIED and not done.submission_unconfirmed


def test_not_submitted_clears_the_hold(api, tmp_path):
    j = ready_job(tmp_path); storage.save_job(ADMIN, j)
    post = lambda o, k: api.post(f"/api/agent/jobs/{j.id}/application-result", json={"outcome": o, "run_id": "r3", "idempotency_key": k})
    post("unconfirmed", "k1")
    assert not storage.load_job(ADMIN, j.id).ready_to_apply
    post("not_submitted", "k2")
    back = storage.load_job(ADMIN, j.id)
    assert back.ready_to_apply and back.status == JobStatus.SCORED


def test_unknown_outcome_is_rejected(api, tmp_path):
    j = ready_job(tmp_path); storage.save_job(ADMIN, j)
    assert api.post(f"/api/agent/jobs/{j.id}/application-result", json={"outcome": "maybe"}).status_code == 400
