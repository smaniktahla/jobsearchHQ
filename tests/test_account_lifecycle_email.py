"""Account lifecycle security regression tests. Author: Codex."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
import pytest

import account_recovery
import auth
import invites
import local_users
import main
import transactional_email as mail


@pytest.fixture
def accounts(monkeypatch, tmp_path):
    monkeypatch.setenv("JSHQ_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("JSHQ_PUBLIC_APP_URL", "https://jobs.example.test")
    monkeypatch.setenv("JSHQ_TRANSACTIONAL_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("JSHQ_TRANSACTIONAL_FROM", "notifications@example.test")
    for module, field, name in [
        (auth, "SYSTEM_CONFIG_PATH", "system_config.json"),
        (local_users, "USERS_PATH", "users.json"),
        (invites, "INVITES_PATH", "invites.json"),
    ]:
        monkeypatch.setattr(module, "DATA_DIR", tmp_path)
        monkeypatch.setattr(module, field, tmp_path / name)
    admin = local_users.create_user("Admin", "admin@example.test", "StartingPassword")
    auth.set_admin_user_id(admin["id"])
    outbox = []

    def deliver(kind, account, recipient, message):
        outbox.append((kind, account, recipient, message))
        return "submitted"

    monkeypatch.setattr(mail, "deliver", deliver)
    return admin, outbox


def test_request_reset_redeem_and_revoke_sessions(accounts):
    user, outbox = accounts
    client = TestClient(main.app)
    assert client.post("/auth/login/local", json={
        "email": user["email"], "password": "StartingPassword",
    }).status_code == 200
    old_cookies = dict(client.cookies)
    endpoint = "/api/auth/password-reset/"
    known = client.post(endpoint + "request", json={"email": " ADMIN@EXAMPLE.TEST "})
    unknown = client.post(endpoint + "request", json={"email": "unknown@example.test"})
    repeated = client.post(endpoint + "request", json={"email": user["email"]})
    assert known.status_code == unknown.status_code == repeated.status_code == 202
    assert known.json() == unknown.json() == repeated.json()
    assert client.get("/api/auth/me").status_code == 200
    assert len(outbox) == 1 and outbox[0][0] == "password_reset"
    assert "https://jobs.example.test/reset-password#token=" in outbox[0][3].text
    url = next(line.split(": ", 1)[1] for line in outbox[0][3].text.splitlines()
               if line.startswith("Reset my password: "))
    token = parse_qs(urlsplit(url).fragment)["token"][0]
    assert token not in Path(local_users.USERS_PATH).read_text()
    page = client.get(url)
    assert page.status_code == 200 and page.headers["referrer-policy"] == "no-referrer"
    assert page.headers["cache-control"] == "no-store"
    data = {"token": token, "password": "ReplacementPassword", "confirm_password": "ReplacementPassword"}
    mismatch = client.post(endpoint + "confirm", json={**data, "confirm_password": "DifferentPassword"})
    assert mismatch.status_code == 400
    assert client.post(endpoint + "confirm", json=data).status_code == 200
    assert client.post(endpoint + "confirm", json=data).status_code == 400
    client.cookies.update(old_cookies)
    assert client.get("/api/auth/me").status_code == 401
    assert [kind for kind, *_ in outbox] == ["password_reset", "password_changed"]
    assert local_users.check_password(user["id"], "ReplacementPassword")
    assert not local_users.check_password(user["id"], "StartingPassword")


def test_google_only_cannot_gain_password(accounts):
    _, outbox = accounts
    user = local_users.create_sso_user("Google User", "google@example.test", "google", "subject")
    client = TestClient(main.app)
    response = client.post("/api/auth/password-reset/request", json={"email": user["email"]})
    assert response.status_code == 202
    assert [kind for kind, *_ in outbox] == ["google_recovery"]
    assert local_users.issue_password_reset(user["id"], 1800) is None
    assert not local_users.has_password(user["id"])


def test_reset_token_expiration_replacement_and_concurrent_consumption(accounts):
    user, _ = accounts
    expired = local_users.issue_password_reset(user["id"], -1)
    assert local_users.redeem_password_reset(expired, "ReplacementPassword") is None
    replaced = local_users.issue_password_reset(user["id"], 1800)
    token = local_users.issue_password_reset(user["id"], 1800)
    assert local_users.redeem_password_reset(replaced, "ReplacementPassword") is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: local_users.redeem_password_reset(token, "ReplacementPassword"), range(2)))
    assert sum(result is not None for result in results) == 1


def test_invite_origin_delivery_resend_and_welcome(accounts):
    admin, outbox = accounts
    client = TestClient(main.app, base_url="http://untrusted.example.test")
    logged_in = client.post("/auth/login/local", json={"email": admin["email"], "password": "StartingPassword"})
    assert logged_in.status_code == 200
    created = client.post("/api/admin/invites", json={"email": "new@example.test"}).json()
    token = created["token"]
    assert created["link"] == "https://jobs.example.test/accept-invite?token=" + token
    assert created["delivery_status"] == "submitted"
    resent = client.post(f"/api/admin/invites/{token}/resend").json()
    assert resent["expires_at"] == created["expires_at"] and resent["link"] == created["link"]
    public = TestClient(main.app)
    for expected in (200, 404):
        assert public.post(f"/api/invites/{token}/accept", json={
            "name": "New User", "password": "StartingPassword",
        }).status_code == expected
    assert [kind for kind, *_ in outbox] == ["invite", "invite", "welcome"]


def test_address_limit_and_secret_validation_response(accounts):
    _, outbox = accounts
    client = TestClient(main.app)
    sensitive = "a" * 150
    invalid = client.post("/api/auth/password-reset/confirm", json={
        "token": sensitive, "password": "StartingPassword", "confirm_password": "StartingPassword",
    })
    assert invalid.status_code == 400 and sensitive not in invalid.text
    for i in range(14):
        assert client.post("/api/auth/password-reset/request", json={
            "email": f"unknown{i}@example.test",
        }).status_code == 202
    assert client.post("/api/auth/password-reset/request", json={"email": "admin@example.test"}).status_code == 202
    assert not outbox


def test_multipart_delivery_status_and_escaping(monkeypatch, tmp_path):
    original = mail.render("invite", 'https://jobs.example.test/?ref=<unsafe>"')
    assert "&lt;unsafe&gt;&quot;" in original.html
    # The fake relay exercises the actual wrapper, never a production recipient.
    monkeypatch.setenv("JSHQ_DATA_DIR", str(tmp_path / "delivery"))
    monkeypatch.setenv("JSHQ_PUBLIC_APP_URL", "https://jobs.example.test")
    monkeypatch.setenv("JSHQ_TRANSACTIONAL_FROM", "notifications@example.test")
    monkeypatch.setenv("JSHQ_TRANSACTIONAL_REPLY_TO", "support@example.test")
    monkeypatch.setenv("JSHQ_TRANSACTIONAL_SMTP_HOST", "smtp.example.test")
    captured = []

    class Relay:
        def __init__(self, host, port, timeout):
            assert host == "smtp.example.test" and port == 587 and timeout <= 10

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def starttls(self, *, context):
            assert context.check_hostname

        def send_message(self, message, **kwargs):
            captured.append(message)

    monkeypatch.setattr(mail.smtplib, "SMTP", Relay)
    assert mail.deliver("invite", "reference", "test@example.test", original) == "submitted"
    assert captured[0]["From"] == "Job Search HQ <notifications@example.test>"
    assert captured[0]["Reply-To"] == "support@example.test"
    assert [part.get_content_type() for part in captured[0].iter_parts()] == ["text/plain", "text/html"]
    monkeypatch.setattr(Relay, "send_message", lambda *args, **kwargs: (_ for _ in ()).throw(
        mail.smtplib.SMTPDataError(554, b"provider details")
    ))
    assert mail.deliver("invite", "reference", "test@example.test", original) == "failed"
    with mail.database() as db:
        assert db.execute(
            "SELECT status, error FROM delivery ORDER BY rowid"
        ).fetchall() == [("submitted", None), ("failed", "SMTPDataError")]
