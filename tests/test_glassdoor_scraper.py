"""Tests for Glassdoor GraphQL URL scraping, liveness checks, and per-user session cookies."""
from http.cookies import SimpleCookie
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.responses import Response

import auth
import glassdoor_scraper
import intake
import jd_cleanup
import job_liveness
import main
import storage


@pytest.mark.parametrize("url,expected", [
    ("https://www.glassdoor.com/job-listing/j?jl=1010355127203", "1010355127203"),
    ("https://www.glassdoor.com/job-listing/data-architect-acme-JV_IC1138213.htm?jl=1010355127203", "1010355127203"),
    ("https://www.glassdoor.com/Job/washington-data-jobs-SRCH.htm?jl=1010355127203", "1010355127203"),
    ("https://www.glassdoor.com/partner/jobListing.htm?ao=123&jobListingId=1010355127203", "1010355127203"),
    ("https://www.glassdoor.co.uk/job-listing/lead-engineer-JV_IC2671300_JL1010355127203.htm", "1010355127203"),
    ("https://www.glassdoor.ca/job-listing/j?jl=9876543210", "9876543210"),
    ("https://careers.example.test/jobs?jl=1010355127203", ""),
    ("https://www.glassdoor.com/job-listing/j?jl=notanumber", ""),
    ("https://www.glassdoor.com/Overview/Working-at-Acme.htm", ""),
])
def test_extract_listing_id(url, expected):
    assert glassdoor_scraper.extract_listing_id(url) == expected


def test_parse_session_input_formats():
    # Raw Cookie value
    c, csrf = glassdoor_scraper.parse_session_input("gdId=abc123; JSESSIONID=xyz789; cass=tok")
    assert c == "gdId=abc123; JSESSIONID=xyz789; cass=tok"
    assert csrf == ""

    # Prefixed Cookie + CSRF header lines
    c, csrf = glassdoor_scraper.parse_session_input(
        "Cookie: gdId=abc; cass=tok1\ngd-csrf-token: my-csrf-token"
    )
    assert c == "gdId=abc; cass=tok1"
    assert csrf == "my-csrf-token"

    # Chrome DevTools Copy as cURL
    curl = (
        "curl 'https://www.glassdoor.com/graph' \\\n"
        "  -H 'gd-csrf-token: token-from-curl' \\\n"
        "  -b 'gdId=id1; JSESSIONID=sid2; cass=c3' \\\n"
        "  --data-raw '[]'"
    )
    c, csrf = glassdoor_scraper.parse_session_input(curl)
    assert c == "gdId=id1; JSESSIONID=sid2; cass=c3"
    assert csrf == "token-from-curl"

    # JSON array from cookie exporter
    c, csrf = glassdoor_scraper.parse_session_input(
        '[{"name":"gdId","value":"v1"},{"name":"cass","value":"v2"}]'
    )
    assert c == "gdId=v1; cass=v2"
    assert csrf == ""

    # Summary hides values
    summary = glassdoor_scraper.cookie_summary("Cookie: gdId=secret-val; cass=secret-2\ngd-csrf-token: tok")
    assert summary["configured"] is True
    assert summary["cookie_count"] == 2
    assert summary["cookie_names"] == ["gdId", "cass"]
    assert summary["has_csrf_token"] is True
    assert "secret-val" not in str(summary)


class _FakeResponse:
    def __init__(self, status_code: int, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def _sample_jobview_payload(listing_id: str = "1010355127203", expired: bool = False):
    return [{
        "data": {
            f"j{listing_id}": {
                "header": {
                    "employerNameFromSearch": "Synthetic Corp",
                    "locationName": "Reston, VA",
                    "locationType": "C",
                    "payCurrency": "USD",
                    "payPeriod": "ANNUAL",
                    "payPeriodAdjustedPay": {"p10": 150000.0, "p50": 175000.0, "p90": 200000.0},
                    "remoteWorkTypes": ["WORK_FROM_HOME"],
                    "expired": expired,
                },
                "job": {
                    "jobTitleText": "Principal Data Architect",
                    "listingId": int(listing_id),
                    "description": (
                        "<div><h3>Responsibilities</h3>"
                        "<p>Design and govern cloud data platforms and enterprise analytics architecture across teams.</p>"
                        "<h3>Qualifications</h3>"
                        "<p>10+ years of experience with SQL, data modeling, and modern data platforms.</p></div>"
                    ),
                },
                "map": {"country": "United States"},
            }
        }
    }]


def test_glassdoor_url_scrape_uses_user_cookie_when_configured(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    cfg = storage.load_config("gd-user")
    cfg.glassdoor_cookie = "Cookie: gdId=user-gd-id; cass=user-cass\ngd-csrf-token: user-csrf"
    storage.save_config("gd-user", cfg)

    seen_sessions = []

    class FakeSession:
        def __init__(self, **kwargs):
            self.headers = {}
            self.cookies = {}
            self.warmed = False
            seen_sessions.append(self)

        def get(self, url, **kwargs):
            self.warmed = True
            return _FakeResponse(200, [])

        def post(self, url, **kwargs):
            return _FakeResponse(200, _sample_jobview_payload())

    # Provide a simple .set() on cookies dict via subclass
    class CookieJar(dict):
        def set(self, name, val, domain=None):
            self[name] = val

    def make_session(csrf_token="", cookie_header="", host="www.glassdoor.com"):
        s = FakeSession()
        s.cookies = CookieJar()
        if csrf_token:
            s.headers["gd-csrf-token"] = csrf_token
        if cookie_header:
            glassdoor_scraper._apply_cookies(s, cookie_header, host)
        return s

    monkeypatch.setattr(glassdoor_scraper, "_new_session", make_session)

    parsed = intake.process_intake(
        "url_scrape",
        "https://www.glassdoor.com/job-listing/data-architect-synthetic-JV_IC1138213.htm?jl=1010355127203",
        user_id="gd-user",
    )
    assert len(seen_sessions) == 1
    assert seen_sessions[0].cookies["gdId"] == "user-gd-id"
    assert seen_sessions[0].headers["gd-csrf-token"] == "user-csrf"
    assert parsed["title"] == "Principal Data Architect"
    assert parsed["company"] == "Synthetic Corp"
    assert parsed["pay_range"] == "$150,000 - $200,000/year"
    assert parsed["url"] == "https://www.glassdoor.com/job-listing/j?jl=1010355127203"
    assert "Responsibilities" in parsed["raw_jd"]
    assert not jd_cleanup.is_junk_jd(parsed["raw_jd"])


def test_glassdoor_expired_cookie_falls_back_to_public_graphql(monkeypatch):
    calls = []

    class CookieJar(dict):
        def set(self, name, val, domain=None):
            self[name] = val

    class FakeSession:
        def __init__(self, has_cookie: bool):
            self.has_cookie = has_cookie
            self.cookies = CookieJar()
            self.headers = {}

        def get(self, url, **kwargs):
            calls.append(("get", self.has_cookie))
            return _FakeResponse(200, [])

        def post(self, url, **kwargs):
            calls.append(("post", self.has_cookie))
            if self.has_cookie:
                return _FakeResponse(403, {})
            return _FakeResponse(200, _sample_jobview_payload())

    monkeypatch.setattr(
        glassdoor_scraper,
        "_new_session",
        lambda csrf_token="", cookie_header="", host="www.glassdoor.com": FakeSession(bool(cookie_header)),
    )

    res = glassdoor_scraper.fetch_job(
        "https://www.glassdoor.com/job-listing/j?jl=1010355127203",
        cookie_input="gdId=stale-cookie",
    )
    assert res.title == "Principal Data Architect"
    assert res.used_cookie is False
    assert res.extraction_method == "glassdoor_graphql"
    assert "403" in res.auth_warning
    assert ("post", True) in calls and ("post", False) in calls


def test_job_liveness_handles_glassdoor_open_expired_and_missing(monkeypatch):
    monkeypatch.setattr(job_liveness, "_throttle", lambda host: None)

    def _mock_payload(payload):
        class FakeSession:
            def get(self, url, **kwargs):
                return _FakeResponse(200, [])

            def post(self, url, **kwargs):
                return _FakeResponse(200, payload)

        monkeypatch.setattr(glassdoor_scraper, "_new_session", lambda **kw: FakeSession())

    _mock_payload(_sample_jobview_payload(expired=False))
    assert job_liveness.check_url("https://www.glassdoor.com/job-listing/j?jl=1010355127203") == (
        "open", "Glassdoor listing active"
    )

    _mock_payload(_sample_jobview_payload(expired=True))
    assert job_liveness.check_url("https://www.glassdoor.com/job-listing/j?jl=1010355127203") == (
        "closed", "Glassdoor listing expired"
    )

    _mock_payload([{"data": {"j1010355127203": {"header": None, "job": None}}}])
    assert job_liveness.check_url("https://www.glassdoor.com/job-listing/j?jl=1010355127203") == (
        "closed", "Glassdoor listing not found"
    )


def test_glassdoor_cookie_endpoints_mask_and_preserve_on_config_put(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auth, "is_setup_complete", lambda: True)
    monkeypatch.setattr(auth, "get_session_secret", lambda: "synthetic-session-secret")
    monkeypatch.setattr(main.scheduler, "update_schedule", lambda *args: None)

    response = Response()
    auth.set_session_cookie(response, "gd-api-user", "test@example.test", "Test")
    client = TestClient(main.app)
    client.cookies.set(
        auth.COOKIE_NAME, SimpleCookie(response.headers["set-cookie"])[auth.COOKIE_NAME].value
    )

    # Initially unconfigured
    r = client.get("/api/config/glassdoor-status")
    assert r.status_code == 200
    assert r.json()["configured"] is False

    # Reject empty/invalid cookie
    assert client.post("/api/config/glassdoor-cookie", json={"cookie": "not-a-cookie"}).status_code == 400

    # Save via Copy-as-cURL
    r = client.post("/api/config/glassdoor-cookie", json={
        "cookie": "curl 'https://www.glassdoor.com/graph' -H 'gd-csrf-token: tok123' -b 'gdId=secret1; cass=secret2'"
    })
    assert r.status_code == 200
    body = r.json()
    assert body["configured"] is True
    assert body["cookie_count"] == 2
    assert body["has_csrf_token"] is True
    assert "secret1" not in r.text

    # GET /api/config masks raw glassdoor_cookie
    cfg_resp = client.get("/api/config").json()
    assert cfg_resp["glassdoor_cookie"] == ""

    # PUT /api/config preserves saved glassdoor_cookie
    assert client.put("/api/config", json={"follow_up_days": 10}).status_code == 200
    assert "secret1" in storage.load_config("gd-api-user").glassdoor_cookie

    # Test endpoint uses saved cookie
    monkeypatch.setattr(
        glassdoor_scraper,
        "test_session",
        lambda cookie_input="": {"success": True, "authenticated": bool(cookie_input), "message": "ok"},
    )
    t = client.post("/api/config/test-glassdoor", json={"cookie": ""})
    assert t.status_code == 200 and t.json()["authenticated"] is True

    # Clear removes it
    d = client.delete("/api/config/glassdoor-cookie")
    assert d.status_code == 200 and d.json()["configured"] is False
    assert storage.load_config("gd-api-user").glassdoor_cookie == ""


def test_settings_ui_contains_glassdoor_session_controls():
    html = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text()
    assert 'id="glassdoor-session-card"' in html
    assert "downloadGlassdoorConnector()" in html
    assert "copyExtensionsUrl('chrome://extensions')" in html
    assert "testGlassdoorSession()" in html
    assert "clearGlassdoorCookie(true)" in html
    assert "saveGlassdoorCookie()" in html


def test_glassdoor_connector_zip_and_scoped_sync_flow(monkeypatch, tmp_path):
    import io
    import json
    import zipfile

    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auth, "is_setup_complete", lambda: True)
    monkeypatch.setattr(auth, "get_session_secret", lambda: "synthetic-session-secret")
    monkeypatch.setattr(main.scheduler, "update_schedule", lambda *args: None)
    monkeypatch.setattr(
        glassdoor_scraper,
        "test_session",
        lambda cookie_input="": {"success": True, "authenticated": True, "message": "ok"},
    )

    response = Response()
    auth.set_session_cookie(response, "conn-user", "user@example.test", "Test User")
    client = TestClient(main.app)
    client.cookies.set(
        auth.COOKIE_NAME, SimpleCookie(response.headers["set-cookie"])[auth.COOKIE_NAME].value
    )

    # 1. Download pre-configured connector zip (respecting X-Forwarded-Proto/Host)
    dl = client.get(
        "/api/config/glassdoor-connector.zip",
        headers={"x-forwarded-proto": "https", "x-forwarded-host": "jobs.example.test"},
    )
    assert dl.status_code == 200
    assert dl.headers["content-type"] == "application/zip"

    with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
        names = set(zf.namelist())
        assert {
            "jshq-connector/manifest.json",
            "jshq-connector/config.json",
            "jshq-connector/popup.html",
            "jshq-connector/popup.js",
            "jshq-connector/icon.png",
            "jshq-connector/README.txt",
        }.issubset(names)
        manifest = json.loads(zf.read("jshq-connector/manifest.json"))
        cfg_json = json.loads(zf.read("jshq-connector/config.json"))

    assert manifest["manifest_version"] == 3
    assert "cookies" in manifest["permissions"]
    assert "https://jobs.example.test/*" in manifest["host_permissions"]
    assert "https://*.glassdoor.com/*" in manifest["host_permissions"]
    assert cfg_json["server_url"] == "https://jobs.example.test"
    token = cfg_json["token"]
    assert len(token) >= 32

    # Stored config holds only SHA-256 hash, never raw token, and GET /api/config masks it
    stored_cfg = storage.load_config("conn-user")
    assert stored_cfg.glassdoor_connector_token_hash and token not in stored_cfg.glassdoor_connector_token_hash
    assert client.get("/api/config").json()["glassdoor_connector_token_hash"] == ""

    # 2. Extension checks status using X-Connector-Token (no browser session cookie needed)
    anon = TestClient(main.app)
    assert anon.get("/api/connector/status", headers={"X-Connector-Token": "wrong-token"}).status_code == 401

    st = anon.get("/api/connector/status", headers={"X-Connector-Token": token})
    assert st.status_code == 200
    assert st.json()["ok"] is True and st.json()["configured"] is False

    # 3. Extension posts captured Glassdoor cookies behind the scenes
    sync = anon.post(
        "/api/connector/glassdoor-session",
        headers={"X-Connector-Token": token},
        json={"cookies": [
            {"name": "gdId", "value": "synthetic-gd-id"},
            {"name": "JSESSIONID", "value": "synthetic-http-only-session"},
            {"name": "cass", "value": "synthetic-cass"},
        ]},
    )
    assert sync.status_code == 200
    body = sync.json()
    assert body["configured"] is True
    assert body["cookie_count"] == 3
    assert body["verified"] is True
    assert "synthetic-http-only-session" not in sync.text

    # Stored on the user's account and preserved on PUT /api/config
    assert "JSESSIONID=synthetic-http-only-session" in storage.load_config("conn-user").glassdoor_cookie
    assert client.put("/api/config", json={"follow_up_days": 12}).status_code == 200
    assert storage.load_config("conn-user").glassdoor_connector_token_hash == stored_cfg.glassdoor_connector_token_hash

    # 4. Disconnecting with revoke_connector=true clears cookie and invalidates old extension token
    disc = client.delete("/api/config/glassdoor-cookie?revoke_connector=true")
    assert disc.status_code == 200
    assert disc.json()["configured"] is False
    assert disc.json()["connector_configured"] is False
    assert anon.get("/api/connector/status", headers={"X-Connector-Token": token}).status_code == 401

