"""Tests for admin-configured new-user AI defaults and per-user daily AI usage quotas."""
import json
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from starlette.responses import Response

import ai_router
import auth
import invites
import local_users
import main
import quotas
import scoring
import storage
from models import Job, ScoreBreakdown


@pytest.fixture
def isolated_env(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auth, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auth, "SYSTEM_CONFIG_PATH", tmp_path / "system_config.json")
    monkeypatch.setattr(local_users, "DATA_DIR", tmp_path)
    monkeypatch.setattr(local_users, "USERS_PATH", tmp_path / "users.json")
    monkeypatch.setattr(invites, "DATA_DIR", tmp_path)
    monkeypatch.setattr(invites, "INVITES_PATH", tmp_path / "invites.json")
    monkeypatch.setattr(main.scheduler, "update_schedule", lambda *a: None)
    monkeypatch.setattr(main.transactional_email, "welcome", lambda *a, **kw: None)
    auth._pending_states.clear()
    auth._state_redirects.clear()
    auth._state_meta.clear()

    admin = local_users.create_user("Admin", "admin@example.test", "StrongPass123!")
    auth.set_admin_user_id(admin["id"])
    return admin


def _client_for(user: dict) -> TestClient:
    resp = Response()
    auth.set_session_cookie(resp, user["id"], user["email"], user["name"])
    client = TestClient(main.app, follow_redirects=False)
    client.cookies.set(
        auth.COOKIE_NAME, SimpleCookie(resp.headers["set-cookie"])[auth.COOKIE_NAME].value
    )
    return client


def _configure_defaults(admin_client: TestClient, *, scores=2, resumes=1, letters=1):
    r = admin_client.put("/api/admin/new-user-defaults", json={
        "ai_enabled": True,
        "fast_provider": "ollama",
        "strong_provider": "ollama",
        "ollama_url": "http://local-ai.example.test:11434",
        "ollama_model": "local-test-model:latest",
        "daily_score_limit": scores,
        "daily_resume_limit": resumes,
        "daily_cover_letter_limit": letters,
    })
    assert r.status_code == 200
    return r.json()


def test_invited_password_user_gets_local_ai_defaults_and_cannot_raise_own_caps(isolated_env):
    admin_client = _client_for(isolated_env)
    saved = _configure_defaults(admin_client, scores=15, resumes=3, letters=4)
    assert saved["ollama_model"] == "local-test-model:latest"

    # Admin must provide an Ollama URL when ai_enabled=True with ollama
    bad = admin_client.put("/api/admin/new-user-defaults", json={
        "ai_enabled": True, "fast_provider": "ollama", "strong_provider": "ollama", "ollama_url": "",
    })
    assert bad.status_code == 400

    inv = invites.create_invite("tester@example.test", invited_by=isolated_env["id"])
    anon = TestClient(main.app, follow_redirects=False)
    acc = anon.post(f"/api/invites/{inv['token']}/accept", json={
        "name": "Tester", "password": "TesterPassword123!",
    })
    assert acc.status_code == 200

    tester = local_users.find_by_email("tester@example.test")
    cfg = storage.load_config(tester["id"])
    assert cfg.fast_provider == "ollama"
    assert cfg.strong_provider == "ollama"
    assert cfg.ollama_url == "http://local-ai.example.test:11434"
    assert cfg.ollama_model == "local-test-model:latest"
    assert (cfg.daily_score_limit, cfg.daily_resume_limit, cfg.daily_cover_letter_limit) == (15, 3, 4)

    # Regular user cannot overwrite their own daily limits via PUT /api/config
    user_client = _client_for(tester)
    form = user_client.get("/api/config").json()
    form["daily_score_limit"] = 0
    form["daily_resume_limit"] = 999
    form["daily_cover_letter_limit"] = 0
    assert user_client.put("/api/config", json=form).status_code == 200
    reloaded = storage.load_config(tester["id"])
    assert (reloaded.daily_score_limit, reloaded.daily_resume_limit, reloaded.daily_cover_letter_limit) == (15, 3, 4)


def test_invited_sso_user_gets_local_ai_defaults_and_caps(isolated_env, monkeypatch):
    admin_client = _client_for(isolated_env)
    _configure_defaults(admin_client, scores=10, resumes=2, letters=2)
    admin_client.put("/api/admin/sso", json={
        "allow_open_signup": False,
        "providers": {"github": {"enabled": True, "client_id": "cid", "client_secret": "sec"}},
    })

    inv = invites.create_invite("sso-guest@example.test", invited_by=isolated_env["id"])
    anon = TestClient(main.app, follow_redirects=False)
    r_start = anon.get(f"/auth/sso/github?invite={inv['token']}")
    state = parse_qs(urlsplit(r_start.headers["location"]).query)["state"][0]

    async def fake_identity(provider, code, redirect_uri, pcfg):
        return {"sub": "gh-guest-1", "email": "sso-guest@example.test", "email_verified": True, "name": "Guest"}

    monkeypatch.setattr(auth, "_fetch_social_identity", fake_identity)
    cb = anon.get(f"/auth/callback/github?code=ok&state={state}")
    assert cb.status_code == 302 and cb.headers["location"] == "/"

    guest = local_users.find_by_email("sso-guest@example.test")
    cfg = storage.load_config(guest["id"])
    assert cfg.fast_provider == "ollama" and cfg.strong_provider == "ollama"
    assert cfg.ollama_url == "http://local-ai.example.test:11434"
    assert (cfg.daily_score_limit, cfg.daily_resume_limit, cfg.daily_cover_letter_limit) == (10, 2, 2)


def test_daily_caps_enforce_refund_on_error_and_admin_can_adjust(isolated_env, monkeypatch):
    admin_client = _client_for(isolated_env)
    _configure_defaults(admin_client, scores=2, resumes=1, letters=1)

    guest = local_users.create_user("Guest", "guest@example.test", "GuestPassword123!")
    quotas.provision_new_user(guest["id"], name="Guest", email="guest@example.test")
    storage.save_resume_text(guest["id"], "base", "JANE SAMPLE\nSUMMARY\nData leader.\n")
    storage.save_resume_text(guest["id"], "full_history", "JANE SAMPLE\nData leader with 10 years experience.\n")

    job = Job(title="Data Architect", company="Synthetic Corp", raw_jd="Responsibilities: own cloud data architecture. " * 20)
    storage.save_job(guest["id"], job)

    guest_client = _client_for(guest)

    valid_score_json = json.dumps({
        "skills_match": 3, "scope_impact": 2, "pay_alignment": 1,
        "skills_rationale": "good", "scope_rationale": "good", "pay_rationale": "ok",
        "raw_analysis": "solid fit", "recommended_resume": "base", "recommended_lane": "w2_sniper",
        "keyword_gaps": [], "red_flags": [], "bullshit_flag": False, "bullshit_reason": "",
    })

    # 1. Failed LLM call does NOT consume daily score quota
    monkeypatch.setattr(ai_router, "chat", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("upstream timeout")))
    assert guest_client.post(f"/api/jobs/{job.id}/score").status_code == 500
    assert guest_client.get("/api/config/usage").json()["scores"]["used"] == 0

    # 2. Scoring succeeds twice (cap = 2), 3rd hits HTTP 429
    monkeypatch.setattr(ai_router, "chat", lambda *a, **kw: valid_score_json)
    assert guest_client.post(f"/api/jobs/{job.id}/score").status_code == 200
    assert guest_client.post(f"/api/jobs/{job.id}/score").status_code == 200
    r3 = guest_client.post(f"/api/jobs/{job.id}/score")
    assert r3.status_code == 429
    assert "Daily job scoring limit reached (2/2" in r3.json()["detail"]

    # 3. Tailored resume succeeds once (cap = 1), 2nd hits HTTP 429
    monkeypatch.setattr(ai_router, "chat", lambda *a, **kw: "JANE SAMPLE\nSUMMARY\nTailored summary.\n")
    monkeypatch.setattr(main.docx_builder, "generate_resume_docx", lambda *a, **kw: str(storage.get_user_dir(guest["id"]) / "r.docx"))
    assert guest_client.post(f"/api/jobs/{job.id}/tailored-resume").status_code == 200
    r_res2 = guest_client.post(f"/api/jobs/{job.id}/tailored-resume")
    assert r_res2.status_code == 429
    assert "tailored resume limit reached (1/1" in r_res2.json()["detail"]

    # 4. Cover letters succeed once (cap = 1), 2nd hits HTTP 429
    monkeypatch.setattr(main.docx_builder, "generate_cover_letter_docx", lambda *a, **kw: str(storage.get_user_dir(guest["id"]) / "c.docx"))
    assert guest_client.post(f"/api/jobs/{job.id}/cover-letters").status_code == 200
    r_cl2 = guest_client.post(f"/api/jobs/{job.id}/cover-letters")
    assert r_cl2.status_code == 429
    assert "cover letter limit reached (1/1" in r_cl2.json()["detail"]

    # 5. Admin raises guest's score limit -> scoring works again immediately
    upd = admin_client.put(f"/api/admin/users/{guest['id']}/limits", json={
        "daily_score_limit": 5, "daily_resume_limit": 0, "daily_cover_letter_limit": 0,
    })
    assert upd.status_code == 200
    monkeypatch.setattr(ai_router, "chat", lambda *a, **kw: valid_score_json)
    assert guest_client.post(f"/api/jobs/{job.id}/score").status_code == 200

    # 6. Date rollover resets daily usage counters
    monkeypatch.setattr(quotas, "_today_str", lambda cfg=None: "2099-01-01")
    u_next = guest_client.get("/api/config/usage").json()
    assert u_next["scores"]["used"] == 0 and u_next["resumes"]["used"] == 0


def test_admin_ui_contains_new_user_defaults_controls():
    html = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text()
    assert 'id="new-user-defaults-card"' in html
    assert "saveNewUserDefaults()" in html
    assert "editUserLimits(" in html
    assert 'id="acct-usage-card"' in html
