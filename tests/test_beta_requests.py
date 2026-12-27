"""Author: Codex. Synthetic applicants and intercepted mail only."""

import re
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import auth
import beta_requests as beta
import invites
import main
from models import User

SECRET = "synthetic-key-" * 4
APPLY = "/internal/beta-requests"
REVIEW = "/api/admin/beta-requests"
CONFIRM = "/api/beta/confirm"
HEADERS = {"Authorization": "Bearer " + SECRET}
ADMIN = {"X-Beta-Review": "1"}
BODY = {"name": "Demo", "email": "demo@example.test", "feedback": "Try search"}


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("JSHQ_BETA_INTAKE_SECRET", SECRET)
    monkeypatch.setenv("JSHQ_PUBLIC_APP_URL", "https://example.test")
    monkeypatch.setattr(beta.mail, "configured", lambda: True)
    monkeypatch.setattr(beta.local_users, "find_by_email", lambda _: None)
    monkeypatch.setattr(auth, "get_admin_user_id", lambda: "admin")
    monkeypatch.setattr(auth, "is_setup_complete", lambda: True)
    monkeypatch.setattr(invites, "DATA_DIR", tmp_path)
    monkeypatch.setattr(invites, "INVITES_PATH", tmp_path / "invites.json")
    monkeypatch.setattr(main, "is_social_provider_configured", lambda _: False)
    delivery = Mock(return_value="submitted")
    monkeypatch.setattr(beta.mail, "deliver", delivery)
    client = TestClient(main.app)
    client.delivery = delivery
    yield client
    main.app.dependency_overrides.pop(auth.get_current_user, None)


def login(uid):
    main.app.dependency_overrides[auth.get_current_user] = lambda: User(id=uid)


def submit(c):
    assert c.post(APPLY, headers=HEADERS, json=BODY).status_code == 202
    msg = c.delivery.call_args.args[3]
    token = re.search(r"confirm-beta#([a-zA-Z0-9_-]{43})", msg.text)[1]
    assert token in msg.html
    return token


def test_admin_only_and_single_use(app):
    c = app
    assert c.post(APPLY, json=BODY).status_code == 403
    token = submit(c)
    assert c.get("/confirm-beta").is_success
    assert c.get(REVIEW).status_code == 401
    login("admin")
    assert not c.get(REVIEW).json()["items"]
    with beta.ledger() as db:
        rid, stored = db.execute("SELECT id,token_hash FROM beta_requests").fetchone()
    assert token != stored
    path = REVIEW + "/" + rid
    assert c.post(path + "/approve", headers=ADMIN).status_code == 409
    assert c.post(CONFIRM, json={"token": token}).is_success
    assert c.post(CONFIRM, json={"token": token}).status_code == 400
    assert not invites.list_invites()
    login("ordinary")
    assert c.get(REVIEW).status_code == 403
    for action in ("approve", "waitlist", "decline"):
        assert c.post(path + "/" + action, headers=ADMIN).status_code == 403
    assert (
        c.post("/api/admin/invites", json={"email": BODY["email"]}).status_code == 403
    )
    assert c.delivery.call_count == 1
    login("admin")
    assert c.post(path + "/approve").status_code == 403
    assert c.post(path + "/waitlist", headers=ADMIN).is_success
    assert c.get(REVIEW).json()["items"][0]["state"] == "waitlisted"
    assert not invites.list_invites()
    assert c.post(
        path + "/approve", headers=ADMIN, json={"email": "other@example.test"}
    ).is_success
    assert c.delivery.call_args.args[:3] == (
        "invite",
        beta.digest(BODY["email"]),
        BODY["email"],
    )
    assert c.post(path + "/approve", headers=ADMIN).status_code == 409
    assert not c.get(REVIEW).json()["items"]
    assert c.delivery.call_count == 2


def test_expiry(app):
    token = submit(app)
    with beta.ledger() as db:
        db.execute("UPDATE beta_requests SET expires=0")
    assert app.post(CONFIRM, json={"token": token}).status_code == 400
    login("admin")
    assert not app.get(REVIEW).json()["items"]


def test_declined(app):
    token = submit(app)
    assert app.post(CONFIRM, json={"token": token}).is_success
    login("admin")
    item = app.get(REVIEW).json()["items"][0]
    path = REVIEW + "/" + item["id"]
    assert app.post(path + "/decline", headers=ADMIN).is_success
    assert app.post(path + "/approve", headers=ADMIN).status_code == 409
    assert not invites.list_invites()


def test_social_signup_cannot_bypass_review(app, monkeypatch):
    monkeypatch.setattr(
        auth, "load_system_config", lambda: {"sso_allow_open_signup": True}
    )
    monkeypatch.setattr(
        auth, "_find_legacy_oidc_workspace_by_email", lambda email: None
    )
    monkeypatch.setattr(beta.local_users, "find_by_sso", lambda *args: None)
    account, error = auth._resolve_social_account(
        "google", "demo", BODY["email"], True, "Demo"
    )
    assert account is None and error == "invite_required"


def test_notification_after_verification_once(app, monkeypatch):
    monkeypatch.setattr(beta.local_users, "list_users", list)
    monkeypatch.setattr(
        auth,
        "load_system_config",
        lambda: {
            "oidc_email_map": {
                "owner@example.test": "admin",
                "other@example.test": "other",
            }
        },
    )
    token = submit(app)
    assert app.delivery.call_count == 1
    assert app.post(CONFIRM, json={"token": token}).is_success
    assert app.post(CONFIRM, json={"token": token}).status_code == 400
    assert app.delivery.call_count == 2
    kind, _, recipient, msg = app.delivery.call_args.args
    assert (kind, recipient) == ("beta_review", "owner@example.test")
    for part in (msg.text, msg.html):
        assert "https://example.test/#settings/admin" in part
        assert not any(x in part for x in (BODY["email"], BODY["feedback"], token))


def test_notification_failure_does_not_lose_request(app, monkeypatch):
    monkeypatch.setattr(
        beta.local_users,
        "list_users",
        lambda: [{"id": "admin", "email": "owner@example.test"}],
    )
    token = submit(app)
    app.delivery.side_effect = OSError()
    assert app.post(CONFIRM, json={"token": token}).is_success
    login("admin")
    assert app.get(REVIEW).json()["items"][0]["state"] == "verified"


def test_insights(app, monkeypatch, tmp_path):
    import time

    import beta_insights as bi

    path = "/api/admin/beta-insights"
    assert app.get(path).status_code == 401
    login("ordinary")
    assert app.get(path).status_code == 403
    login("admin")
    day = int(time.time()) // bi.DAY
    monkeypatch.setattr(
        beta.local_users,
        "list_users",
        lambda: [
            {"id": "admin", "email": "admin@example.test", "created_at": 0},
            {
                "id": "u_test",
                "email": "member@example.test",
                "name": "Member",
                "created_at": (day - 32) * bi.DAY,
            },
            {
                "id": "u_new",
                "email": "new@example.test",
                "name": "New",
                "created_at": day * bi.DAY,
            },
        ],
    )
    base = tmp_path / "users" / "u_test"
    for name, content in [
        ("config.json", '{"onboarding_completed":true}'),
        ("resumes/base.txt", "private"),
        ("jobs/1.json", '{"score":{},"applied_at":"yesterday"}'),
        ("jobs_archive/2.json", "{}"),
    ]:
        f = base / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content)
    bi.record("u_test")
    bi.record("u_test")
    bi.record("u_test", feedback=True)
    with beta.mail.database() as db:
        db.execute("UPDATE beta_start SET day=?", (day - 40,))
        db.execute(
            "INSERT INTO beta_days VALUES(?,?,1,0)", (bi._key("u_test"), day - 25)
        )
        db.execute(
            "INSERT INTO beta_days VALUES(?,?,1,1)", (bi._key("u_test"), day - 61)
        )
    token = submit(app)
    app.post(CONFIRM, json={"token": token})
    res = app.get(path + "?include_all=true")
    assert res.headers["cache-control"] == "no-store"
    assert res.json()["requests"]["counts"] == {"verified": 1}
    a = res.json()["accounts"]
    assert (a["registered"], a["active7"], a["active30"], a["feedback"]) == (2, 1, 1, 1)
    assert (a["jobs"], a["scored"], a["applied"], a["resume"], a["setup"]) == (
        2,
        1,
        1,
        1,
        1,
    )
    assert a["retention"]["7"] == {"eligible": 1, "returned": 1}
    assert a["retention"]["30"] == {"eligible": 1, "returned": 0}
    assert not any(x in res.text for x in ("u_test", "private", BODY["email"]))
    assert not (tmp_path / "users" / "u_new").exists()
    monkeypatch.delenv("JSHQ_BETA_INTAKE_SECRET")
    assert app.get(path).status_code == 404


def test_visit_recorded_once_per_day(app, monkeypatch):
    monkeypatch.setattr(
        auth,
        "get_session_from_cookie",
        lambda _: {"user_id": "u_member", "email": "test@example.test", "name": "Test"},
    )
    monkeypatch.setattr(auth, "session_is_valid", lambda _: True)
    monkeypatch.setattr(main, "session_is_valid", lambda _: True)
    for _ in range(2):
        assert app.get("/api/auth/me").is_success
    with beta.mail.database() as db:
        assert db.execute("SELECT opened,tickets FROM beta_days").fetchall() == [(1, 0)]


def test_reporting_activity_and_units(app, monkeypatch, tmp_path):
    from starlette.responses import Response

    import beta_insights as bi
    import quotas

    monkeypatch.setattr(auth, "get_session_secret", lambda: "test-session-key")
    monkeypatch.setattr(
        auth,
        "load_system_config",
        lambda: {"oidc_email_map": {"owner@example.test": "admin"}},
    )
    users = [
        {"id": f"u_{n}", "name": "Demo", "email": email, "created_at": 1}
        for n, email in enumerate(
            [
                "person@example.test",
                "owner+testing@example.test",
                "unlimited@example.test",
                "demo@demo.example",
            ]
        )
    ]
    monkeypatch.setattr(beta.local_users, "list_users", lambda: users)
    for i in (0, 1, 3):
        quotas.set_user_limits(
            f"u_{i}",
            daily_score_limit=2,
            daily_resume_limit=1,
            daily_cover_letter_limit=1,
        )
    with quotas.use_quota("u_0", "scores"):
        pass
    with pytest.raises(RuntimeError), quotas.use_quota("u_0", "scores"):
        raise RuntimeError("failed")
    a = bi.summary()
    assert a["registered"] == 1 and a["excluded"] == 3 and a["units_scores"] == 1
    assert a["active7"] == 0 and a["members"][0]["seen"] is None
    assert len(bi.summary(True)["members"]) == 4
    auth.set_session_cookie(Response(), "u_0", "person@example.test", "Demo", version=1)
    (tmp_path / "users/u_0/daily_usage.json").unlink()
    a = bi.summary()
    assert a["members"][0]["login"] and a["active7"] == 1
    assert a["scores"] == 0 and a["units_scores"] == 1
    bi.forget("u_0")
    assert bi.summary()["units_scores"] == 0


def test_stage_and_branded_preview(app):
    from collections import Counter

    import beta_insights as bi

    path = "/api/admin/beta-insights/preview/"
    assert app.get(path + "setup").status_code == 401
    login("ordinary")
    assert app.get(path + "setup").status_code == 403
    login("admin")
    row = Counter()
    for key, stage in [
        (None, "setup"),
        ("resume", "ready"),
        ("jobs", "imported"),
        ("model_scores", "scored"),
        ("tailored", "documents"),
        ("applied", "applied"),
    ]:
        if key:
            row[key] += 1
        assert bi.segment(row) == stage
        res = app.get(path + stage)
        assert res.is_success and res.headers["cache-control"] == "no-store"
        assert "Job Search HQ logo" in res.json()["html"]
        assert "unsubscribe" in res.json()["text"]
    assert app.get(path + "internal").status_code == 404
    assert app.post(path + "scored").status_code == 405
    app.delivery.assert_not_called()
