"""JobPilot queue contract: a job is ready to apply only with real document files, a usable apply URL,
and nothing that says it was already actioned. Auto-approve uses the same rules."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import archiving
import auto_approve
import docx_builder
import job_liveness
from models import CoverLetter, Job, JobStatus, MarketLane, ReviewStatus, ScoreBreakdown


def breakdown(total):
    sm, si, pa = min(total, 4), min(max(total - 4, 0), 3), min(max(total - 7, 0), 2)
    return ScoreBreakdown(skills_match=sm, scope_impact=si, pay_alignment=pa, total=total,
                          recommended_lane=MarketLane.CONTRACT, recommended_resume="base")


@pytest.fixture
def ready(tmp_path):
    """A job that satisfies every rule; each test breaks exactly one."""
    def make(total=9, review=ReviewStatus.APPROVED, **kw):
        resume = tmp_path / "resume.docx"; resume.write_text("resume")
        letter = tmp_path / "letter.docx"; letter.write_text("letter")
        j = Job(title="Director", company="Acme", raw_jd="x" * 300,
                url=kw.pop("url", "https://jobs.example.com/123"), **kw)
        j.set_model_score(breakdown(total))
        j.status = JobStatus.SCORED
        j.review_status = review
        j.tailored_resume_docx = str(resume)
        j.cover_letters = [CoverLetter(job_id=j.id, variant="direct", content="Dear team", docx_path=str(letter))]
        return j
    return make


def test_baseline_is_ready(ready):
    assert ready().ready_to_apply


def test_cover_letter_text_without_a_file_is_not_ready(ready):
    j = ready(); j.cover_letters[0].docx_path = ""
    assert not j.has_cover_letter_files and not j.ready_to_apply


def test_missing_or_empty_files_are_not_ready(ready, tmp_path):
    j = ready(); j.cover_letters[0].docx_path = str(tmp_path / "gone.docx")
    assert not j.ready_to_apply
    empty = tmp_path / "empty.docx"; empty.write_text("")
    j = ready(); j.tailored_resume_docx = str(empty)
    assert not j.ready_to_apply


def test_every_cover_letter_needs_a_file(ready):
    j = ready()
    j.cover_letters.append(CoverLetter(job_id=j.id, variant="brief", content="Hi"))
    assert not j.ready_to_apply


@pytest.mark.parametrize("url", ["", "nan", "  ", "mailto:jobs@example.com", "javascript:void(0)", "https://"])
def test_unusable_apply_url_is_not_ready(ready, url):
    assert not ready(url=url).ready_to_apply


def test_ats_url_counts_as_the_apply_url(ready):
    j = ready(url=""); j.ats_url = "https://acme.wd1.myworkdayjobs.com/job/1"
    assert j.apply_url == j.ats_url and j.ready_to_apply


def test_applied_at_or_closed_posting_is_not_ready(ready):
    j = ready(); j.applied_at = datetime.now(timezone.utc).isoformat()
    assert not j.ready_to_apply
    assert not ready(posting_status="Closed").ready_to_apply


def test_auto_approve_matches_ready_to_apply(ready):
    assert auto_approve.is_eligible(ready(review=ReviewStatus.PENDING), 9)
    j = ready(review=ReviewStatus.PENDING); j.cover_letters[0].docx_path = ""
    assert not auto_approve.is_eligible(j, 9)
    assert not auto_approve.is_eligible(ready(review=ReviewStatus.PENDING, url="nan"), 9)
    assert not auto_approve.is_eligible(ready(review=ReviewStatus.REJECTED), 9)
    assert not auto_approve.is_eligible(ready(total=8, review=ReviewStatus.PENDING), 9)


def test_render_cover_letter_files_fills_only_missing(ready, tmp_path, monkeypatch):
    calls = []
    def fake_render(**kw):
        out = tmp_path / f"{kw['variant']}.docx"; out.write_text(kw["content"]); calls.append(kw["variant"])
        return str(out)
    monkeypatch.setattr(docx_builder, "generate_cover_letter_docx", fake_render)
    j = ready()
    j.cover_letters.append(CoverLetter(job_id=j.id, variant="brief", content="Hi"))
    cfg = SimpleNamespace(author_name="A", author_location="L", author_phone="P",
                          smtp_user="", follow_up_email="a@example.com")
    assert docx_builder.render_cover_letter_files(j, "u1", cfg) == 1
    assert calls == ["brief"] and j.ready_to_apply


def test_approved_low_score_job_is_not_archived(ready):
    cutoff = datetime.now(timezone.utc) - timedelta(days=3)
    old = (cutoff - timedelta(days=30)).isoformat()
    pending = ready(total=6, review=ReviewStatus.PENDING); pending.updated_at = old
    approved = ready(total=6); approved.updated_at = old
    assert archiving.below_tracking_threshold(pending, cutoff, 8)
    assert not archiving.below_tracking_threshold(approved, cutoff, 8)


def test_approved_low_score_job_still_gets_liveness_checks(ready):
    now = datetime.now(timezone.utc)
    assert not job_liveness._due(ready(total=6, review=ReviewStatus.PENDING), now, 8)
    assert job_liveness._due(ready(total=6), now, 8)
