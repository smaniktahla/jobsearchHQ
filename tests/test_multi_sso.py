"""Tests for multi-provider SSO (Google, Microsoft, GitHub, Custom OIDC),
verified-email account linking (local + legacy OIDC workspaces), and invite-only policy.
"""
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from starlette.responses import Response

import auth
import invites
import local_users
import main
import storage


@pytest.fixture
def isolated_auth(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auth, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auth, "SYSTEM_CONFIG_PATH", tmp_path / "system_config.json")
    monkeypatch.setattr(local_users, "DATA_DIR", tmp_path)
    monkeypatch.setattr(local_users, "USERS_PATH", tmp_path / "users.json")
    monkeypatch.setattr(invites, "DATA_DIR", tmp_path)
    monkeypatch.setattr(invites, "INVITES_PATH", tmp_path / "invites.json")
    auth._pending_states.clear()
    auth._state_redirects.clear()
    auth._state_meta.clear()
    auth._id_tokens.clear()
    auth.invalidate_discovery_cache()

    admin = local_users.create_user("Admin User", "admin@example.test", "StrongPass123!")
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


def _enable_providers(admin_client: TestClient, *, open_signup: bool = False):
    r = admin_client.put("/api/admin/sso", json={
        "allow_open_signup": open_signup,
        "providers": {
            "google": {"enabled": True, "client_id": "g-cid", "client_secret": "g-sec"},
            "microsoft": {"enabled": True, "client_id": "m-cid", "client_secret": "m-sec", "tenant": "common"},
            "github": {"enabled": True, "client_id": "gh-cid", "client_secret": "gh-sec"},
        },
        "oidc_issuer": "https://idp.example.test/o/app",
        "oidc_client_id": "oidc-cid",
        "oidc_client_secret": "oidc-sec",
        "oidc_redirect_uri": "https://jobs.example.test/auth/callback",
        "oidc_label": "Authentik",
    })
    assert r.status_code == 200
    return r.json()


def test_admin_sso_config_roundtrip_masks_secrets_and_lists_login_options(isolated_auth):
    client = _client_for(isolated_auth)
    saved = _enable_providers(client, open_signup=False)
    assert saved["active_providers"] == ["google", "microsoft", "github", "oidc"]

    got = client.get("/api/admin/sso").json()
    assert got["allow_open_signup"] is False
    assert got["providers"]["google"]["client_secret"] == "••••••••"
    assert got["providers"]["microsoft"]["tenant"] == "common"
    assert got["oidc"]["oidc_label"] == "Authentik"
    assert got["oidc"]["oidc_client_secret"] == "••••••••"

    # Sending back masked secret preserves stored secret
    r2 = client.put("/api/admin/sso", json={
        "allow_open_signup": True,
        "providers": {
            "google": {"enabled": True, "client_id": "g-cid", "client_secret": "••••••••"},
        },
        "oidc_issuer": "https://idp.example.test/o/app",
        "oidc_client_id": "oidc-cid",
        "oidc_client_secret": "••••••••",
        "oidc_redirect_uri": "https://jobs.example.test/auth/callback",
        "oidc_label": "Authentik",
    })
    assert r2.status_code == 200
    sys_cfg = auth.load_system_config()
    assert sys_cfg["sso_providers"]["google"]["client_secret"] == "g-sec"
    assert sys_cfg["oidc_client_secret"] == "oidc-sec"

    opts = TestClient(main.app).get("/api/auth/login-options").json()
    assert opts["sso"] is True
    assert [(p["id"], p["name"], p["url"]) for p in opts["providers"]] == [
        ("google", "Google", "/auth/sso/google"),
        ("microsoft", "Microsoft", "/auth/sso/microsoft"),
        ("github", "GitHub", "/auth/sso/github"),
        ("oidc", "Authentik", "/auth/sso"),
    ]


def test_first_google_and_microsoft_sso_links_to_existing_local_account_by_email(isolated_auth, monkeypatch):
    admin_client = _client_for(isolated_auth)
    _enable_providers(admin_client, open_signup=False)

    alice = local_users.create_user("Alice Example", "alice@example.test", "AlicePass123!")

    async def fake_discovery(issuer):
        return {"authorization_endpoint": f"{issuer}/authorize", "token_endpoint": f"{issuer}/token"}

    monkeypatch.setattr(auth, "get_discovery_for_issuer", fake_discovery)

    anon = TestClient(main.app, follow_redirects=False)

    # 1. Start Google login -> capture state
    r_start = anon.get("/auth/sso/google", headers={"x-forwarded-proto": "https", "x-forwarded-host": "jobs.example.test"})
    assert r_start.status_code == 307
    loc = urlsplit(r_start.headers["location"])
    q = parse_qs(loc.query)
    assert q["redirect_uri"] == ["https://jobs.example.test/auth/callback/google"]
    assert q["prompt"] == ["select_account"]
    state = q["state"][0]

    # 2. Complete Google callback with Alice's verified email
    async def fake_google_identity(provider, code, redirect_uri, pcfg):
        assert provider == "google" and code == "good-code"
        return {"sub": "google-sub-alice", "email": "ALICE@example.test", "email_verified": True, "name": "Alice G"}

    monkeypatch.setattr(auth, "_fetch_social_identity", fake_google_identity)
    r_cb = anon.get(f"/auth/callback/google?code=good-code&state={state}")
    assert r_cb.status_code == 302 and r_cb.headers["location"] == "/"

    # Signed into Alice's exact existing local account ID
    me = anon.get("/api/auth/me").json()
    assert me["id"] == alice["id"]
    assert me["email"] == "alice@example.test"
    assert "google" in local_users.find_by_email("alice@example.test")["sso_providers"]

    # 3. Also link Microsoft on first sign-in -> same Alice account!
    r_ms = anon.get("/auth/sso/microsoft")
    ms_state = parse_qs(urlsplit(r_ms.headers["location"]).query)["state"][0]

    async def fake_ms_identity(provider, code, redirect_uri, pcfg):
        return {"sub": "ms-sub-alice", "email": "alice@example.test", "email_verified": True, "name": "Alice M"}

    monkeypatch.setattr(auth, "_fetch_social_identity", fake_ms_identity)
    r_ms_cb = anon.get(f"/auth/callback/microsoft?code=ms-code&state={ms_state}")
    assert r_ms_cb.status_code == 302 and r_ms_cb.headers["location"] == "/"
    assert set(local_users.find_by_email("alice@example.test")["sso_providers"]) == {"google", "microsoft"}


def test_first_google_sso_links_to_legacy_authentik_oidc_workspace_by_email(isolated_auth, monkeypatch):
    # Simulate an Authentik admin workspace created before multi-SSO existed
    oidc_admin_id = "authentik-sub-999"
    auth.set_admin_user_id(oidc_admin_id)
    cfg = storage.load_config(oidc_admin_id)
    cfg.author_email = "owner@example.test"
    storage.save_config(oidc_admin_id, cfg)

    admin_client = _client_for({"id": oidc_admin_id, "email": "owner@example.test", "name": "Owner"})
    _enable_providers(admin_client, open_signup=False)

    async def fake_discovery(issuer):
        return {"authorization_endpoint": f"{issuer}/authorize"}

    monkeypatch.setattr(auth, "get_discovery_for_issuer", fake_discovery)

    anon = TestClient(main.app, follow_redirects=False)
    r_start = anon.get("/auth/sso/google")
    state = parse_qs(urlsplit(r_start.headers["location"]).query)["state"][0]

    async def fake_identity(provider, code, redirect_uri, pcfg):
        return {"sub": "google-owner-sub", "email": "owner@example.test", "email_verified": True, "name": "Owner"}

    monkeypatch.setattr(auth, "_fetch_social_identity", fake_identity)
    r_cb = anon.get(f"/auth/callback/google?code=ok&state={state}")
    assert r_cb.status_code == 302 and r_cb.headers["location"] == "/"

    me = anon.get("/api/auth/me").json()
    assert me["id"] == oidc_admin_id
    assert me["is_admin"] is True
    assert auth.load_system_config()["sso_identities"]["google:google-owner-sub"] == oidc_admin_id


def test_invite_only_blocks_stranger_consumes_invite_and_allows_open_signup(isolated_auth, monkeypatch):
    admin_client = _client_for(isolated_auth)
    _enable_providers(admin_client, open_signup=False)

    anon = TestClient(main.app, follow_redirects=False)

    # 1. Stranger via GitHub -> blocked with invite_required
    r1 = anon.get("/auth/sso/github")
    s1 = parse_qs(urlsplit(r1.headers["location"]).query)["state"][0]

    async def fake_stranger(provider, code, redirect_uri, pcfg):
        return {"sub": "gh-stranger", "email": "stranger@example.test", "email_verified": True, "name": "Stranger"}

    monkeypatch.setattr(auth, "_fetch_social_identity", fake_stranger)
    cb1 = anon.get(f"/auth/callback/github?code=ok&state={s1}")
    assert cb1.status_code == 302 and cb1.headers["location"] == "/auth/login?error=invite_required"
    assert local_users.find_by_email("stranger@example.test") is None

    # 2. Unverified email -> never links even if email matches admin
    r_unv = anon.get("/auth/sso/github")
    s_unv = parse_qs(urlsplit(r_unv.headers["location"]).query)["state"][0]

    async def fake_unverified(provider, code, redirect_uri, pcfg):
        return {"sub": "gh-evil", "email": "admin@example.test", "email_verified": False, "name": "Evil"}

    monkeypatch.setattr(auth, "_fetch_social_identity", fake_unverified)
    cb_unv = anon.get(f"/auth/callback/github?code=ok&state={s_unv}")
    assert cb_unv.status_code == 302 and cb_unv.headers["location"] == "/auth/login?error=email_unverified"

    # 3. Invited user -> consumes invite, creates passwordless SSO user, signs in
    inv = invites.create_invite("bob@example.test", invited_by="admin@example.test")
    r2 = anon.get(f"/auth/sso/github?invite={inv['token']}")
    s2 = parse_qs(urlsplit(r2.headers["location"]).query)["state"][0]

    async def fake_bob(provider, code, redirect_uri, pcfg):
        return {"sub": "gh-bob-42", "email": "bob@example.test", "email_verified": True, "name": "Bob"}

    monkeypatch.setattr(auth, "_fetch_social_identity", fake_bob)
    cb2 = anon.get(f"/auth/callback/github?code=ok&state={s2}")
    assert cb2.status_code == 302 and cb2.headers["location"] == "/"
    assert invites.get_invite(inv["token"]) is None
    bob = local_users.find_by_email("bob@example.test")
    assert bob is not None and bob["has_password"] is False
    # Passwordless SSO account rejects local password auth cleanly
    assert local_users.authenticate("bob@example.test", "Anything123!") is None

    # 4. Turn open sign-up ON -> new user gets an account automatically
    _enable_providers(admin_client, open_signup=True)
    r3 = anon.get("/auth/sso/github")
    s3 = parse_qs(urlsplit(r3.headers["location"]).query)["state"][0]

    async def fake_carol(provider, code, redirect_uri, pcfg):
        return {"sub": "gh-carol-7", "email": "carol@example.test", "email_verified": True, "name": "Carol"}

    monkeypatch.setattr(auth, "_fetch_social_identity", fake_carol)
    cb3 = anon.get(f"/auth/callback/github?code=ok&state={s3}")
    assert cb3.status_code == 302 and cb3.headers["location"] == "/"
    assert local_users.find_by_email("carol@example.test") is not None


def test_sso_ui_files_wire_multi_provider_buttons():
    root = Path(__file__).resolve().parents[1] / "static"
    login_html = (root / "login.html").read_text()
    assert "SSO_ICONS" in login_html and "invite_required" in login_html
    invite_html = (root / "accept-invite.html").read_text()
    assert "sso-invite-buttons" in invite_html
    index_html = (root / "index.html").read_text()
    assert "sso-open-signup" in index_html and "sso-google-enabled" in index_html
    assert "sso-microsoft-enabled" in index_html and "sso-github-enabled" in index_html
    assert "https://console.cloud.google.com/apis/credentials" in index_html
    assert "https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade" in index_html
    assert "https://github.com/settings/applications/new" in index_html
