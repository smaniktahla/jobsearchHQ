"""Contract tests for JSHQ <-> JobPilot application-result, capabilities, and liveness/ATS evidence."""
import pytest
from fastapi.testclient import TestClient

import auth
import job_liveness
import main
import storage
from models import (
    AgentEventType,
    CoverLetter,
    Job,
    JobStatus,
    MarketLane,
    ReviewStatus,
    ScoreBreakdown,
)

ADMIN = "contract-test-admin"
MANAGEMENT_KEY = "synthetic-management-key"
EXECUTOR_KEY = "synthetic-executor-key"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auth, "SYSTEM_CONFIG_PATH", tmp_path / "system_config.json")
    auth.save_system_config({
        "admin_user_id": ADMIN,
        "agent_api_key": MANAGEMENT_KEY,
        "executor_api_key": EXECUTOR_KEY,
    })

    def make_ready_job(job_id="job-contract-1", **kw):
        resume = tmp_path / f"resume-{job_id}.docx"
        resume.write_bytes(b"synthetic resume")
        letter = tmp_path / f"letter-{job_id}.docx"
        letter.write_bytes(b"synthetic cover letter")
        job = Job(
            id=job_id,
            title=kw.pop("title", "Principal Platform Engineer"),
            company=kw.pop("company", "Forterra"),
            raw_jd="x" * 300,
            url=kw.pop("url", "https://boards.example.test/jobs/forterra-1"),
            **kw,
        )
        job.set_model_score(
            ScoreBreakdown(
                skills_match=4,
                scope_impact=3,
                pay_alignment=2,
                total=9,
                recommended_lane=MarketLane.W2_SNIPER,
                recommended_resume="director",
            )
        )
        job.status = JobStatus.SCORED
        job.review_status = ReviewStatus.APPROVED
        job.tailored_resume_docx = str(resume)
        job.cover_letters = [
            CoverLetter(job_id=job.id, variant="direct", content="Dear team", docx_path=str(letter)),
        ]
        storage.save_job(ADMIN, job)
        return job

    return TestClient(main.app), make_ready_job


def _exec_headers(extra=None):
    h = {"X-API-Key": EXECUTOR_KEY}
    if extra:
        h.update(extra)
    return h


# ── 1. Capabilities discovery & auth scopes ──────────────────────────────────

def test_capabilities_endpoint_auth_and_payload(env):
    client, _ = env
    assert client.get("/api/agent/capabilities").status_code == 401
    assert client.get("/api/agent/capabilities", headers={"X-API-Key": "wrong"}).status_code == 401

    for key in (EXECUTOR_KEY, MANAGEMENT_KEY):
        resp = client.get("/api/agent/capabilities", headers={"X-API-Key": key})
        assert resp.status_code == 200
        data = resp.json()
        assert data["idempotent_application_result"] is True
        assert data["supports_unconfirmed"] is True
        assert data["supports_liveness_evidence"] is True
        assert data["contract_version"] == main.AGENT_CONTRACT_VERSION
        for outcome in ("attempted", "staged", "submitted", "applied", "confirmed", "unconfirmed", "failed", "blocked"):
            assert outcome in data["outcomes"]
        assert resp.headers["X-JSHQ-Contract-Version"] == main.AGENT_CONTRACT_VERSION
        assert "supports_unconfirmed" in resp.headers["X-JSHQ-Capabilities"]
        assert resp.headers["Cache-Control"] == "no-store"


# ── 2. Server-side idempotency (run_id default, body key, header key) ────────

def test_idempotency_defaults_to_job_and_run_id_without_duplicates(env):
    client, make_job = env
    job = make_job("job-idem-1")
    body = {"status": "applied", "run_id": "run-001", "notes": "Submitted via JobPilot"}

    first = client.post(f"/api/agent/jobs/{job.id}/application-result", headers=_exec_headers(), json=body)
    assert first.status_code == 200
    assert first.json()["idempotent_replay"] is False
    assert first.json()["idempotency_key"] == f"{job.id}:run-001"
    assert first.headers["X-Idempotent-Replay"] == "false"

    after_first = storage.load_job(ADMIN, job.id)
    assert after_first.status == JobStatus.APPLIED
    assert len(after_first.submissions) == 1
    assert len(after_first.status_history) == 1
    assert len(after_first.agent_log) == 1

    # Replay exact same (job_id, run_id)
    replay = client.post(f"/api/agent/jobs/{job.id}/application-result", headers=_exec_headers(), json=body)
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["idempotency_key"] == f"{job.id}:run-001"
    assert replay.headers["X-Idempotent-Replay"] == "true"

    after_replay = storage.load_job(ADMIN, job.id)
    assert after_replay.status == JobStatus.APPLIED
    assert len(after_replay.submissions) == 1
    assert len(after_replay.status_history) == 1
    assert len(after_replay.agent_log) == 1
    assert after_replay.notes.count("Submitted via JobPilot") == 1


def test_idempotency_via_http_header(env):
    client, make_job = env
    job = make_job("job-idem-hdr")
    hdrs = _exec_headers({"Idempotency-Key": "hdr-key-42"})
    body = {"status": "applied", "run_id": "run-hdr", "notes": "Header idempotent"}

    r1 = client.post(f"/api/agent/jobs/{job.id}/application-result", headers=hdrs, json=body)
    r2 = client.post(f"/api/agent/jobs/{job.id}/application-result", headers=hdrs, json=body)
    assert r1.status_code == 200 and r1.json()["idempotent_replay"] is False
    assert r2.status_code == 200 and r2.json()["idempotent_replay"] is True
    assert r2.json()["idempotency_key"] == "hdr-key-42"

    saved = storage.load_job(ADMIN, job.id)
    assert len(saved.submissions) == 1
    assert len(saved.status_history) == 1
    assert len(saved.agent_log) == 1


# ── 3. First-class outcomes & unconfirmed -> confirmed upgrade ───────────────

@pytest.mark.parametrize("outcome", ["staged", "failed", "blocked"])
def test_non_submitting_outcomes_never_mark_applied(env, outcome):
    client, make_job = env
    job = make_job(f"job-{outcome}")
    r = client.post(
        f"/api/agent/jobs/{job.id}/application-result",
        headers=_exec_headers(),
        json={"outcome": outcome, "run_id": f"run-{outcome}", "notes": f"Run {outcome}"},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "scored"
    assert data["applied_at"] == ""
    assert data["submission_unconfirmed"] is False
    assert data["application_outcome"] == outcome
    assert data["ready_to_apply"] is True

    saved = storage.load_job(ADMIN, job.id)
    assert saved.status == JobStatus.SCORED
    expected_event = AgentEventType.ERROR if outcome in ("failed", "blocked") else AgentEventType.SUBMIT
    assert saved.agent_log[-1].event_type == expected_event


def test_attempted_and_unconfirmed_hold_job_out_of_ready_queue_until_resolved(env):
    client, make_job = env
    job = make_job("job-lifecycle")

    # 1. attempted holds out of ready-queue without marking applied
    r_att = client.post(
        f"/api/agent/jobs/{job.id}/application-result",
        headers=_exec_headers(),
        json={"outcome": "attempted", "run_id": "run-lc", "notes": "Clicking submit"},
    )
    assert r_att.status_code == 200
    assert r_att.json()["status"] == "scored"
    assert r_att.json()["submission_attempted"] is True
    assert r_att.json()["ready_to_apply"] is False

    # 2. unconfirmed (even sent via status='unconfirmed') stays non-applied and held
    r_unc = client.post(
        f"/api/agent/jobs/{job.id}/application-result",
        headers=_exec_headers(),
        json={"status": "unconfirmed", "run_id": "run-lc", "notes": "No confirmation page seen"},
    )
    assert r_unc.status_code == 200
    assert r_unc.json()["idempotent_replay"] is False
    assert r_unc.json()["status"] == "scored"
    assert r_unc.json()["applied_at"] == ""
    assert r_unc.json()["submission_unconfirmed"] is True
    assert r_unc.json()["application_outcome"] == "unconfirmed"
    assert r_unc.json()["ready_to_apply"] is False

    # Excluded from ready-queue and eligibility
    queue_ids = [j["id"] for j in client.get("/api/agent/ready-queue", headers=_exec_headers()).json()["jobs"]]
    assert job.id not in queue_ids
    elig = client.get(f"/api/agent/jobs/{job.id}/eligibility", headers=_exec_headers()).json()
    assert elig["eligible"] is False

    # Replay of unconfirmed for same run_id is an idempotent no-op
    r_unc_dup = client.post(
        f"/api/agent/jobs/{job.id}/application-result",
        headers=_exec_headers(),
        json={"outcome": "unconfirmed", "run_id": "run-lc", "notes": "No confirmation page seen"},
    )
    assert r_unc_dup.status_code == 200
    assert r_unc_dup.json()["idempotent_replay"] is True

    # 3. Upgrade same run_id to submitted/confirmed -> marks APPLIED, clears unconfirmed hold
    r_conf = client.post(
        f"/api/agent/jobs/{job.id}/application-result",
        headers=_exec_headers(),
        json={"outcome": "submitted", "run_id": "run-lc", "notes": "Email receipt verified"},
    )
    assert r_conf.status_code == 200
    assert r_conf.json()["idempotent_replay"] is False
    assert r_conf.json()["status"] == "applied"
    assert r_conf.json()["applied_at"] != ""
    assert r_conf.json()["submission_unconfirmed"] is False
    assert r_conf.json()["application_outcome"] == "confirmed"


# ── 4. Safe terminal-state monotonicity ──────────────────────────────────────

@pytest.mark.parametrize("bad_outcome", ["unconfirmed", "attempted", "staged", "failed", "blocked", "not_submitted"])
def test_confirmed_applied_job_cannot_be_downgraded_by_conflicting_run(env, bad_outcome):
    client, make_job = env
    job = make_job(f"job-mono-{bad_outcome}")
    r_ok = client.post(
        f"/api/agent/jobs/{job.id}/application-result",
        headers=_exec_headers(),
        json={"outcome": "confirmed", "run_id": "run-good", "notes": "Confirmed submission"},
    )
    assert r_ok.status_code == 200
    before = storage.load_job(ADMIN, job.id)
    assert before.status == JobStatus.APPLIED

    # Conflicting / stale run attempts downgrade -> HTTP 409 Conflict
    r_bad = client.post(
        f"/api/agent/jobs/{job.id}/application-result",
        headers=_exec_headers(),
        json={"outcome": bad_outcome, "run_id": "run-stale", "notes": "Stale report"},
    )
    assert r_bad.status_code == 409
    detail = r_bad.json()["detail"]
    assert detail["code"] == "terminal_state_conflict"
    assert detail["current_status"] == "applied"
    assert detail["attempted_outcome"] == bad_outcome

    after = storage.load_job(ADMIN, job.id)
    assert after.status == JobStatus.APPLIED
    assert after.applied_at == before.applied_at
    assert after.submission_unconfirmed is False
    assert len(after.submissions) == len(before.submissions)
    assert len(after.status_history) == len(before.status_history)


def test_stale_replay_of_prior_unconfirmed_key_preserves_confirmed_state(env):
    client, make_job = env
    job = make_job("job-stale-replay")
    unc_body = {
        "outcome": "unconfirmed",
        "run_id": "run-1",
        "idempotency_key": f"{job.id}:run-1:unconfirmed",
        "notes": "Uncertain initially",
    }
    conf_body = {
        "outcome": "confirmed",
        "run_id": "run-1",
        "idempotency_key": f"{job.id}:run-1:confirmed",
        "notes": "Confirmed later",
    }
    assert client.post(f"/api/agent/jobs/{job.id}/application-result", headers=_exec_headers(), json=unc_body).status_code == 200
    assert client.post(f"/api/agent/jobs/{job.id}/application-result", headers=_exec_headers(), json=conf_body).status_code == 200

    # Delayed network retry of the earlier unconfirmed key -> idempotent 200, keeps APPLIED
    delayed = client.post(f"/api/agent/jobs/{job.id}/application-result", headers=_exec_headers(), json=unc_body)
    assert delayed.status_code == 200
    assert delayed.json()["idempotent_replay"] is True
    assert delayed.json()["status"] == "applied"
    assert delayed.json()["submission_unconfirmed"] is False


# ── 5. Structured liveness & ATS resolution evidence writeback ───────────────

def test_evidence_closed_posting_excludes_job_from_ready_queue_and_persists_ats(env):
    client, make_job = env
    job = make_job("job-forterra")
    assert job.id in [j["id"] for j in client.get("/api/agent/ready-queue", headers=_exec_headers()).json()["jobs"]]

    # First record resolved ATS URL + vendor + req ID (posting still open)
    r_ats = client.post(
        f"/api/agent/jobs/{job.id}/evidence",
        headers=_exec_headers(),
        json={
            "kind": "ats_resolution",
            "posting_status": "open",
            "ats_url": "https://ats.rippling.com/forterra/jobs/c24c9196-8e09-4e99-a8d8-0dd123456789",
            "ats_vendor": "rippling",
            "requisition_id": "c24c9196-8e09-4e99-a8d8-0dd123456789",
            "checked_at": "2026-12-10T12:00:00Z",
            "source": "jobpilot-resolver",
            "reason": "Resolved ATS portal",
            "http_status": 200,
        },
    )
    assert r_ats.status_code == 200
    d_ats = r_ats.json()
    assert d_ats["posting_status"] == "open"
    assert d_ats["ats_vendor"] == "rippling"
    assert d_ats["requisition_id"] == "c24c9196-8e09-4e99-a8d8-0dd123456789"
    assert d_ats["ready_to_apply"] is True

    # Package endpoint exposes enriched live metadata
    pkg = client.get(f"/api/agent/jobs/{job.id}/package", headers=_exec_headers()).json()["job"]
    assert pkg["ats_vendor"] == "rippling"
    assert pkg["requisition_id"] == "c24c9196-8e09-4e99-a8d8-0dd123456789"
    assert pkg["review_status"] == "approved"
    assert pkg["posting_status"] == "open"
    assert pkg["ready_to_apply"] is True

    # Now report closed posting via liveness evidence
    r_closed = client.post(
        f"/api/agent/jobs/{job.id}/evidence",
        headers=_exec_headers(),
        json={
            "kind": "liveness",
            "posting_status": "closed",
            "ats_url": "https://ats.rippling.com/forterra/jobs/c24c9196-8e09-4e99-a8d8-0dd123456789",
            "ats_vendor": "rippling",
            "checked_at": "2026-12-10T13:00:00Z",
            "source": "jobpilot-liveness",
            "reason": "HTTP 404 from Rippling public posting endpoint",
            "http_status": 404,
        },
    )
    assert r_closed.status_code == 200
    d_closed = r_closed.json()
    assert d_closed["posting_status"] == "closed"
    assert d_closed["posting_closed_at"] == "2026-12-10T13:00:00Z"
    assert d_closed["posting_source"] == "jobpilot-liveness"
    assert d_closed["ready_to_apply"] is False

    # Immediately excluded from ready-queue and eligibility
    queue_ids = [j["id"] for j in client.get("/api/agent/ready-queue", headers=_exec_headers()).json()["jobs"]]
    assert job.id not in queue_ids
    assert client.get(f"/api/agent/jobs/{job.id}/eligibility", headers=_exec_headers()).json()["eligible"] is False

    # Unknown probe never un-closes a closed posting
    r_unk = client.post(
        f"/api/agent/jobs/{job.id}/evidence",
        headers=_exec_headers(),
        json={"kind": "liveness", "posting_status": "unknown", "source": "jobpilot-liveness", "reason": "timeout"},
    )
    assert r_unk.status_code == 200
    assert r_unk.json()["posting_status"] == "closed"
    assert r_unk.json()["ready_to_apply"] is False

    # Full audit trail preserved in agent_log
    saved = storage.load_job(ADMIN, job.id)
    assert len([e for e in saved.agent_log if e.event_type == AgentEventType.EVIDENCE]) == 3


def test_evidence_expired_posting_excludes_from_ready_queue_and_liveness_due(env):
    client, make_job = env
    job = make_job("job-expired")
    resp = client.post(
        f"/api/agent/jobs/{job.id}/evidence",
        headers=_exec_headers(),
        json={
            "posting_status": "expired",
            "checked_at": "2026-12-10T14:00:00+00:00",
            "source": "jobpilot-liveness",
            "reason": "Posting expired",
            "http_status": 410,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["posting_status"] == "expired"
    assert resp.json()["ready_to_apply"] is False
    saved = storage.load_job(ADMIN, job.id)
    assert not job_liveness._due(saved, job_liveness.datetime.now(job_liveness.timezone.utc), 8)


def test_evidence_validation_rejects_bad_inputs_and_unauthorized_calls(env):
    client, make_job = env
    job = make_job("job-ev-val")

    assert client.post(f"/api/agent/jobs/{job.id}/evidence", json={"posting_status": "closed"}).status_code == 401
    assert client.post(f"/api/agent/jobs/{job.id}/evidence", headers=_exec_headers(), json={}).status_code == 400
    assert client.post(
        f"/api/agent/jobs/{job.id}/evidence",
        headers=_exec_headers(),
        json={"ats_url": "javascript:alert(1)"},
    ).status_code == 400
    assert client.post(
        f"/api/agent/jobs/{job.id}/evidence",
        headers=_exec_headers(),
        json={"ats_url": "https://user:pass@example.com/job/1"},
    ).status_code == 400
    assert client.post(
        f"/api/agent/jobs/{job.id}/evidence",
        headers=_exec_headers(),
        json={"posting_status": "closed", "checked_at": "2026-12-10T12:00:00"},
    ).status_code == 422
