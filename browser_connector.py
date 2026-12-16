"""
Pre-configured Chrome/Edge Manifest V3 connector extension builder.

Generates a small downloadable `.zip` (`jshq-connector/`) tailored to the
logged-in user's JSHQ server URL and a narrowly scoped, revocable connector
token. Once loaded in Chrome or Edge, clicking "Connect Glassdoor" reads the
browser's Glassdoor session cookies (including HttpOnly cookies) via
`chrome.cookies.getAll()` and posts them straight to JSHQ behind the scenes —
no DevTools, no copying or pasting cookies.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import secrets
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import storage

GLASSDOOR_COOKIE_DOMAINS = (
    "glassdoor.com",
    "glassdoor.co.uk",
    "glassdoor.ca",
    "glassdoor.de",
    "glassdoor.fr",
    "glassdoor.com.au",
    "glassdoor.co.in",
    "glassdoor.ie",
    "glassdoor.nl",
    "glassdoor.sg",
    "glassdoor.es",
    "glassdoor.it",
    "glassdoor.ch",
    "glassdoor.at",
    "glassdoor.be",
    "glassdoor.com.br",
    "glassdoor.com.mx",
    "glassdoor.co.nz",
)

# Minimal 1x1 blue PNG fallback if static/logo.png is unavailable (e.g. isolated tests).
_FALLBACK_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\x38\x7c\xf2"
    b"\x0f\x00\x02\x51\x01\x41\x6c\x87\x4c\xa5\x00\x00\x00\x00IEND\xaeB`\x82"
)


def hash_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def mint_token() -> tuple[str, str]:
    """Return (raw_token, sha256_hex_hash)."""
    raw = secrets.token_urlsafe(32)
    return raw, hash_token(raw)


def find_user_by_connector_token(raw_token: str) -> str | None:
    """Resolve a scoped X-Connector-Token to its user_id, or None if invalid/revoked."""
    candidate = (raw_token or "").strip()
    if len(candidate) < 16:
        return None
    want_hash = hash_token(candidate)
    users_dir = storage.DATA_DIR / "users"
    if not users_dir.exists():
        return None
    for user_dir in users_dir.iterdir():
        if not user_dir.is_dir():
            continue
        try:
            cfg = storage.load_config(user_dir.name)
        except Exception:
            continue
        stored = (cfg.glassdoor_connector_token_hash or "").strip()
        if stored and hmac.compare_digest(stored, want_hash):
            return user_dir.name
    return None


def normalize_server_origin(origin: str) -> str:
    parsed = urlparse((origin or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Invalid JSHQ server URL")
    netloc = parsed.hostname
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return f"{parsed.scheme}://{netloc}"


def _build_manifest(server_origin: str) -> dict:
    host_perms = [f"{server_origin}/*"] + [f"https://*.{d}/*" for d in GLASSDOOR_COOKIE_DOMAINS]
    return {
        "manifest_version": 3,
        "name": "Job Search HQ Connector",
        "version": "1.0.0",
        "description": "Connect your signed-in Glassdoor account to Job Search HQ in one click.",
        "permissions": ["cookies", "tabs"],
        "host_permissions": host_perms,
        "icons": {
            "16": "icon.png",
            "48": "icon.png",
            "128": "icon.png",
        },
        "action": {
            "default_title": "Job Search HQ Connector",
            "default_popup": "popup.html",
            "default_icon": "icon.png",
        },
    }


_POPUP_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Job Search HQ Connector</title>
<style>
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 16px;
    width: 320px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: #0f172a;
    color: #f8fafc;
    font-size: 13px;
    line-height: 1.45;
  }
  .head { display: flex; align-items: center; gap: 10px; margin-bottom: 12px; }
  .head img { width: 28px; height: 28px; border-radius: 6px; }
  .title { font-weight: 700; font-size: 14px; }
  .sub { font-size: 11px; color: #94a3b8; word-break: break-all; }
  .card {
    background: #1e293b;
    border: 1px solid #334155;
    border-radius: 8px;
    padding: 12px;
    margin-bottom: 12px;
  }
  .status { font-weight: 600; margin-bottom: 4px; }
  .ok { color: #4ade80; }
  .warn { color: #fbbf24; }
  .err { color: #f87171; }
  .muted { color: #94a3b8; font-size: 12px; }
  button {
    width: 100%;
    padding: 10px 12px;
    border-radius: 7px;
    border: 0;
    font-weight: 600;
    font-size: 13px;
    cursor: pointer;
    margin-bottom: 8px;
  }
  button.primary { background: #3b82f6; color: #fff; }
  button.primary:hover { background: #2563eb; }
  button.primary:disabled { opacity: 0.55; cursor: wait; }
  button.secondary { background: #334155; color: #e2e8f0; }
  button.secondary:hover { background: #475569; }
  .foot { font-size: 11px; color: #94a3b8; text-align: center; margin-top: 4px; }
</style>
</head>
<body>
  <div class="head">
    <img src="icon.png" alt="">
    <div>
      <div class="title">Job Search HQ Connector</div>
      <div class="sub" id="server-label">Loading…</div>
    </div>
  </div>

  <div class="card">
    <div class="status" id="status-title">Checking connection…</div>
    <div class="muted" id="status-detail"></div>
  </div>

  <button class="primary" id="btn-connect" disabled>Connect Glassdoor</button>
  <button class="secondary" id="btn-signin">Open Glassdoor Sign-In</button>
  <button class="secondary" id="btn-jshq">Open Job Search HQ</button>

  <div class="foot">Your Glassdoor password is never shared with Job Search HQ.</div>
  <script src="popup.js"></script>
</body>
</html>
"""

_POPUP_JS = """const GLASSDOOR_DOMAINS = %s;

let cfg = null;

function setStatus(title, detail, cls) {
  const t = document.getElementById("status-title");
  const d = document.getElementById("status-detail");
  t.textContent = title;
  t.className = "status " + (cls || "");
  d.textContent = detail || "";
}

async function getAllGlassdoorCookies() {
  const lists = await Promise.all(
    GLASSDOOR_DOMAINS.map((domain) =>
      chrome.cookies.getAll({ domain }).catch(() => [])
    )
  );
  const byKey = new Map();
  for (const list of lists) {
    for (const c of list) {
      if (!c.name) continue;
      // Prefer www.glassdoor.com / top-level domain cookies if duplicates exist
      const key = c.name;
      if (!byKey.has(key) || (c.domain || "").endsWith("glassdoor.com")) {
        byKey.set(key, { name: c.name, value: c.value, domain: c.domain });
      }
    }
  }
  return Array.from(byKey.values());
}

async function loadConfig() {
  const res = await fetch(chrome.runtime.getURL("config.json"));
  return res.json();
}

async function checkServerStatus() {
  try {
    const res = await fetch(cfg.server_url + "/api/connector/status", {
      headers: { "X-Connector-Token": cfg.token },
    });
    if (!res.ok) {
      return { ok: false, status: res.status };
    }
    return { ok: true, data: await res.json() };
  } catch (e) {
    return { ok: false, error: e.message || String(e) };
  }
}

async function refreshUI() {
  const btn = document.getElementById("btn-connect");
  const [cookies, srv] = await Promise.all([
    getAllGlassdoorCookies(),
    checkServerStatus(),
  ]);

  if (!srv.ok) {
    btn.disabled = true;
    if (srv.status === 401) {
      setStatus(
        "Connector needs to be re-downloaded",
        "Your connection link was reset in JSHQ Settings. Download a fresh connector zip from Settings.",
        "err"
      );
    } else {
      setStatus(
        "Cannot reach Job Search HQ",
        "Make sure JSHQ is reachable at " + cfg.server_url,
        "err"
      );
    }
    return;
  }

  if (!cookies.length) {
    btn.disabled = true;
    setStatus(
      "Step 1: Sign in to Glassdoor",
      "Click 'Open Glassdoor Sign-In' below, log into your Glassdoor account, then reopen this button.",
      "warn"
    );
    return;
  }

  btn.disabled = false;
  if (srv.data && srv.data.configured) {
    const when = srv.data.updated_at
      ? "Last connected " + new Date(srv.data.updated_at).toLocaleString() + "."
      : "Connected.";
    setStatus("Connected to Job Search HQ", when + " Click below anytime to refresh.", "ok");
    btn.textContent = "Refresh Glassdoor Connection";
  } else {
    setStatus(
      "Ready to connect",
      "Glassdoor browser session detected. Click 'Connect Glassdoor' below.",
      "ok"
    );
    btn.textContent = "Connect Glassdoor";
  }
}

async function connectGlassdoor() {
  const btn = document.getElementById("btn-connect");
  btn.disabled = true;
  setStatus("Connecting…", "Sending your Glassdoor session to Job Search HQ and testing it…", "");

  try {
    const cookies = await getAllGlassdoorCookies();
    if (!cookies.length) {
      setStatus(
        "Not signed in to Glassdoor yet",
        "Open Glassdoor Sign-In first, sign in, then try again.",
        "warn"
      );
      btn.disabled = false;
      return;
    }

    const res = await fetch(cfg.server_url + "/api/connector/glassdoor-session", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Connector-Token": cfg.token,
      },
      body: JSON.stringify({ cookies }),
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(body.detail || ("Server returned HTTP " + res.status));
    }

    const note = body.test_message
      ? body.test_message
      : "Glassdoor is now connected to your Job Search HQ account.";
    setStatus("✓ Connected to Job Search HQ!", note, "ok");
    btn.textContent = "Refresh Glassdoor Connection";
    btn.disabled = false;
  } catch (e) {
    setStatus("Could not connect", e.message || String(e), "err");
    btn.disabled = false;
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  try {
    cfg = await loadConfig();
    document.getElementById("server-label").textContent =
      (cfg.account ? cfg.account + " · " : "") + cfg.server_url.replace(/^https?:\\/\\//, "");
  } catch (e) {
    setStatus("Missing config.json", "Re-download the connector from JSHQ Settings.", "err");
    return;
  }

  document.getElementById("btn-connect").addEventListener("click", connectGlassdoor);
  document.getElementById("btn-signin").addEventListener("click", () => {
    chrome.tabs.create({ url: "https://www.glassdoor.com/profile/login_input.htm" });
  });
  document.getElementById("btn-jshq").addEventListener("click", () => {
    chrome.tabs.create({ url: cfg.server_url + "/#settings/automation" });
  });

  await refreshUI();
});
""" % json.dumps(list(GLASSDOOR_COOKIE_DOMAINS))

_README_TXT = """Job Search HQ Connector
=======================

How to install (one time only, works in Chrome and Edge):
1. Unzip this folder if you haven't already.
2. Open Chrome or Edge and go to:  chrome://extensions   (or edge://extensions)
3. Turn ON "Developer mode" (switch in the top-right corner).
4. Click "Load unpacked" (top-left) and select this "jshq-connector" folder.
5. Sign in to glassdoor.com in your browser, then click the puzzle-piece icon
   in the top-right toolbar -> Job Search HQ Connector -> "Connect Glassdoor".

Keep this folder on your computer (don't delete it after loading).
If you ever reset the connector in JSHQ Settings, download a fresh zip.
"""


def build_extension_zip(
    server_origin: str,
    connector_token: str,
    account_label: str = "",
    logo_path: Path | None = None,
) -> bytes:
    """Build an in-memory `.zip` archive containing the pre-configured MV3 extension."""
    origin = normalize_server_origin(server_origin)
    manifest = _build_manifest(origin)
    config_payload = {
        "server_url": origin,
        "token": connector_token,
        "account": account_label,
    }

    icon_bytes = _FALLBACK_PNG
    candidate_logo = logo_path or (Path(__file__).resolve().parent / "static" / "logo.png")
    if candidate_logo.exists():
        try:
            icon_bytes = candidate_logo.read_bytes()
        except Exception:
            pass

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("jshq-connector/manifest.json", json.dumps(manifest, indent=2))
        zf.writestr("jshq-connector/config.json", json.dumps(config_payload, indent=2))
        zf.writestr("jshq-connector/popup.html", _POPUP_HTML)
        zf.writestr("jshq-connector/popup.js", _POPUP_JS)
        zf.writestr("jshq-connector/icon.png", icon_bytes)
        zf.writestr("jshq-connector/README.txt", _README_TXT)
    return buf.getvalue()
