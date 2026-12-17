"""Synthetic, no-network import tests. Author: Codex."""
import multiprocessing
from concurrent.futures import ThreadPoolExecutor

import pytest

import scoring
import storage
from inbox_import import import_candidate
from models import AppConfig, Job, JobStatus, IntakeSource

CARD = dict(title="Supply Chain Intern", company="Sample", confidence="high",
            source="linkedin", url="https://www.linkedin.com/jobs/view/12345?trk=mail")


def test_inbox_tenant_and_archived_listing_identity():
    original = Job(title="Different", company="Sample", status=JobStatus.PASSED, notes="Keep",
                   url="https://linkedin.com/jobs/view/another-title-12345", resume_lane_override="base")
    storage.save_job("a", original)
    storage.archive_job("a", original.id)
    assert import_candidate("a", CARD, "k") == {"state": "duplicate", "job_id": original.id}
    assert storage.load_job("a", original.id) == original
    assert not storage.load_all_jobs("a")
    result = import_candidate("b", dict(CARD, user_id="a", status="applied", score=10), "k")
    job = storage.load_job("b", result["job_id"])
    assert job.user_id == "b" and job.status == JobStatus.NEW and not job.score
    assert job.source == "linkedin" and job.intake_source == IntakeSource.EMAIL_FORWARD
    assert not job.url and not job.ats_url and not job.raw_jd
    assert job.inbox_url.endswith("/12345")
    assert import_candidate("b", CARD, "other-key")["state"] == "duplicate"


def test_inbox_requisition_review_and_explicit_selection():
    existing = Job(title=CARD["title"], company=CARD["company"], requisition_id="A")
    storage.save_job("a", existing)
    assert import_candidate("a", dict(CARD, requisition_id="A"), "1")["state"] == "duplicate"
    candidate = dict(CARD, requisition_id="B")
    assert import_candidate("a", candidate, "2")["state"] == "review"
    assert import_candidate("a", dict(candidate, reviewed=True), "2")["state"] == "imported"
    assert len(storage.load_all_jobs("a")) == 2


@pytest.mark.parametrize("change", [{"url":"javascript:bad"}, {"title":"<img>"},
                                     {"company":""}, {"title":"a\nb"}, {"url":"http://127.0.0.1"}])
def test_inbox_review_cannot_bypass_validation(change):
    assert import_candidate("a", dict(CARD, reviewed=True, **change), "k")["state"] == "review"
    assert not storage.load_all_jobs("a")


@pytest.mark.parametrize("complete", [False, True])
def test_inbox_completeness(complete):
    card = dict(CARD, reviewed=True, description="some text " * 100, complete=complete)
    job = storage.load_job("a", import_candidate("a", card, "key")["job_id"])
    assert bool(job.raw_jd) == complete
    assert not AppConfig().allows_scheduled_processing(job)
    if not complete:
        assert job.description_kind == "snippet"
        with pytest.raises(ValueError, match="Description needed"):
            scoring.score_job(job, "a")


def test_crash_between_job_and_index(monkeypatch):
    def interrupted(*a, **kw):
        raise OSError("write interrupted")
    with monkeypatch.context() as patch:
        patch.setattr(storage, "update_dedup_index", interrupted)
        with pytest.raises(OSError):
            import_candidate("a", CARD, "id")
    job, = storage.load_all_jobs("a")
    assert import_candidate("a", CARD, "id") == {"state": "imported", "job_id": job.id}
    assert len(storage.load_all_jobs("a")) == 1


def _competing_writer(index):
    if index % 2:
        return import_candidate("a", CARD, str(index))["state"]
    return storage.insert_or_existing("a", Job(url=CARD["url"], title="Scheduled")) is None


def test_common_writer_cross_process_and_thread():
    # The forked workers inherit the isolated temporary data directory.
    with multiprocessing.get_context("fork").Pool(3) as pool:
        pool.map(_competing_writer, range(9))
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(_competing_writer, range(10, 20)))
    assert len(storage.load_all_jobs("a")) == 1


def test_forwarded_jd_without_url_deduplicated_by_full_content():
    jd = dict(CARD, reviewed=True, complete=True, description="Full JD for an intern", url="")
    result = import_candidate("a", jd, "first")
    assert import_candidate("a", jd, "next") == {"state": "duplicate", "job_id": result["job_id"]}
    assert import_candidate("a", dict(jd, description="Other role"), "third")["state"] == "imported"
