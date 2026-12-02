from models import Job, ReviewStatus


def test_set_review_records_source_once_and_clears_on_leave():
    j = Job(title="t", company="c")
    assert j.set_review(ReviewStatus.APPROVED, "digest-link")
    assert (j.approved_by, bool(j.approved_at)) == ("digest-link", True)
    n = len(j.agent_log)
    assert not j.set_review(ReviewStatus.APPROVED, "human-session")   # no change, no new event
    assert j.approved_by == "digest-link" and len(j.agent_log) == n
    assert j.set_review(ReviewStatus.REJECTED, "human-session")
    assert j.approved_by is None and j.approved_at == ""
