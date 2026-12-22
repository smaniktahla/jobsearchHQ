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
    monkeypatch.setattr(auth, "load_system_config", lambda: {"sso_allow_open_signup": True})
    monkeypatch.setattr(auth, "_find_legacy_oidc_workspace_by_email", lambda email: None)
    monkeypatch.setattr(beta.local_users, "find_by_sso", lambda *args: None)
    account, error = auth._resolve_social_account("google", "demo", BODY["email"], True, "Demo")
    assert account is None and error == "invite_required"
