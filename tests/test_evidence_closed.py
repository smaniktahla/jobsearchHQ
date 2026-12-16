"""Verify POST /api/agent/jobs/{id}/evidence persists posting_status='closed' for closed_posting verdicts."""
from datetime import datetime, timezone

import pytest

import storage
from models import CoverLetter, Job, JobStatus, MarketLane, PostingEvidence, ReviewStatus, ScoreBreakdown


def test_closed_posting_evidence_marks_job_closed(tmp_path, monkeypatch):
    # Import main lazily inside the test; skip gracefully if optional app deps aren't installed locally
    main = pytest.importorskip("main")
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    user_id = "u_test"
    resume = tmp_path / "resume.docx"; resume.write_text("resume")
    letter = tmp_path / "letter.docx"; letter.write_text("letter")
    job = Job(
        title="Sr. Data Engineer",
        company="Acme",
        raw_jd="x" * 300,
        url="https://acme.wd12.myworkdayjobs.com/job/123",
    )
    job.set_model_score(ScoreBreakdown(skills_match=4, scope_impact=3, pay_alignment=2, total=9,
                                       recommended_lane=MarketLane.CONTRACT, recommended_resume="base"))
    job.status = JobStatus.SCORED
    job.review_status = ReviewStatus.APPROVED
    job.tailored_resume_docx = str(resume)
    job.cover_letters = [CoverLetter(job_id=job.id, variant="direct", content="Hi", docx_path=str(letter))]
    storage.save_job(user_id, job)
    assert storage.load_job(user_id, job.id).ready_to_apply

    now = datetime.now(timezone.utc).isoformat()
    ev = PostingEvidence(
        kind="closed_posting",
        verdict="closed",
        url=job.url,
        observed_at=now,
        note="JobPilot liveness check (workday): posting closed on employer site",
    )
    resp = main.agent_record_evidence(job.id, ev, admin_id=user_id)
    assert resp["posting_status"] == "closed"

    reloaded = storage.load_job(user_id, job.id)
    assert reloaded.posting_status == "closed"
    assert reloaded.posting_closed_at == now
    assert reloaded.posting_checked_at == now
    assert "JobPilot liveness check" in reloaded.posting_reason
    assert not reloaded.ready_to_apply
