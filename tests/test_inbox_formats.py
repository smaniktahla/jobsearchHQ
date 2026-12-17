"""Synthetic format contracts. Author: Codex. No personal messages or live providers."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

import ai_router
import quotas
import scoring
import storage
from inbox_api import Card
from inbox_import import import_candidate
from inbox_parser import parse
from models import IntakeSource

ROOT = Path(__file__).parent / "fixtures/job_inbox/synthetic"
EXPECTED = json.loads((ROOT / "expected.json").read_text(encoding="utf-8"))


def fixture(name):
    return parse((ROOT / (name + ".eml")).read_bytes())


def test_fixture_inventory():
    assert set(EXPECTED) == {f.stem for f in ROOT.glob("*.eml")}


@pytest.mark.parametrize("name", EXPECTED)
def test_format_contract(name, monkeypatch):
    router = Mock(side_effect=AssertionError("Inbox extraction or import attempted AI"))
    monkeypatch.setattr(ai_router, "chat", router)
    actual = fixture(name)
    expected = EXPECTED[name]
    assert actual["state"] == expected["state"]
    assert len(actual["candidates"]) == len(expected["candidates"])
    for index, (card, want) in enumerate(
        zip(actual["candidates"], expected["candidates"])
    ):
        assert {k: card[k] for k in want} == want
        assert card["complete"] is (want["description_kind"] == "full")
        # Exercise the actual relay schema, then simulate selecting each valid item.
        item = Card.model_validate(card).model_dump()
        item["reviewed"] = actual["state"] == "review"
        result = import_candidate("fixture", item, str(index))
        if not (want["title"] and want["company"]):
            assert result["state"] == "review"
            continue
        assert result["state"] == "imported"
        job = storage.load_job("fixture", result["job_id"])
        assert job.intake_source == IntakeSource.EMAIL_FORWARD
        assert (job.title, job.company, job.source) == (
            want["title"],
            want["company"],
            want["source"],
        )
        assert job.inbox_url == want["url"]
        assert job.description_kind == want["description_kind"]
        assert job.score is None
        assert job.raw_jd == (card["description"] if card["complete"] else "")
        if not card["complete"]:
            with pytest.raises(ValueError, match="Description needed"):
                scoring.score_job(job, "fixture")
    router.assert_not_called()


def test_forwarded_delivery_and_mirrored_urls():
    for name, state in [
        ("linkedin_daily", "imported"),
        ("outlook_forward", "duplicate"),
        ("indeed_text", "imported"),
        ("indeed_html", "duplicate"),
    ]:
        for n, card in enumerate(fixture(name)["candidates"]):
            result = import_candidate(
                "fixture", dict(card, reviewed=True), f"{name}-{n}"
            )
            assert result["state"] == state
    assert len(storage.load_all_jobs("fixture")) == 4


def test_quota_on_explicit_scoring_only(monkeypatch):
    uid = "test-free"
    quotas.set_user_limits(
        uid, daily_score_limit=1, daily_resume_limit=1, daily_cover_letter_limit=1
    )
    before = quotas.get_usage(uid)
    router = Mock(side_effect=RuntimeError("Provider unavailable"))
    monkeypatch.setattr(ai_router, "chat", router)
    for name in ("recruiter_truncated", "long_excerpt", "recruiter_full"):
        (card,) = fixture(name)["candidates"]
        saved = import_candidate(uid, dict(card, reviewed=True), name)
        job = storage.load_job(uid, saved["job_id"])
        assert not storage.load_config(uid).allows_scheduled_processing(job)
        if name != "recruiter_full":
            with pytest.raises(ValueError, match="Description needed"):
                scoring.score_job(job, uid)
    router.assert_not_called()
    assert quotas.get_usage(uid) == before
    with pytest.raises(RuntimeError, match="Provider unavailable"):
        scoring.score_job(job, uid)
    assert quotas.get_usage(uid) == before
    router.side_effect = None
    router.return_value = json.dumps(
        dict(
            skills_match=3,
            scope_impact=2,
            pay_alignment=1,
            recommended_lane="w2_sniper",
            recommended_resume="base",
        )
    )
    scoring.score_job(job, uid)
    assert router.call_args.args[2] == "fast"
    with pytest.raises(quotas.QuotaExceededError):
        scoring.score_job(job, uid)
    assert router.call_count == 2
    assert quotas.get_usage(uid) == {**before, "scores": {"limit": 1, "used": 1}}
    assert quotas.get_usage("second-user")["scores"]["used"] == 0


@pytest.mark.parametrize(
    "name,variant",
    [
        (
            "glassdoor_digest",
            "https://www.glassdoor.com/job-listing/other-name.htm?jl=201",
        ),
        (
            "ziprecruiter_alert",
            "https://www.ziprecruiter.com/c/Example/Job/Other/-in-Boston?jid=abc123",
        ),
        ("indeed_text", "https://indeed.com/viewjob?jk=aaaa0001&lang=en"),
    ],
)
def test_board_ids_across_deliveries(name, variant):
    card = fixture(name)["candidates"][0]
    initial = import_candidate("fixture", dict(card, reviewed=True), "first")
    assert initial["state"] == "imported"
    second = import_candidate(
        "fixture", dict(card, url=variant, title="Alternate", reviewed=True), "second"
    )
    assert second == dict(state="duplicate", job_id=initial["job_id"])
    raw = f"Subject: Alert\n\nAnalyst at North\n{card['url']}\nAlternate at North\n{variant}".encode()
    assert len(parse(raw)["candidates"]) == 1


def test_bare_mentions_are_not_description_sections():
    raw = b"Subject: Position\n\nTitle: Buyer\nCompany: Demo\nJob description: Discuss responsibilities and requirements at interview."
    (item,) = parse(raw)["candidates"]
    assert not item["complete"] and item["description_kind"] == "snippet"


def test_explicit_snippet_cannot_be_promoted_by_conflicting_flag():
    card, = fixture("recruiter_truncated")["candidates"]
    result = import_candidate("fixture", dict(card, reviewed=True, complete=True), "conflict")
    job = storage.load_job("fixture", result["job_id"])
    assert job.description_kind == "snippet" and not job.raw_jd
