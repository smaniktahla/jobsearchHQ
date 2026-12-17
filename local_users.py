"""
Local (username/password) accounts for JobSearchHQ.

This is the default sign-in method: the first-run /setup page creates the admin
here, and OIDC is an optional add-on configured later from Settings.

Accounts live in /app/data/users.json (mode 0600). Passwords are hashed with
scrypt from the standard library — no extra dependencies. Local user IDs look
like "u_<hex>" so they can never collide with an OIDC `sub`, and so the logout
handler can tell the two kinds of session apart.
"""

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

from account_store_lock import locked

DATA_DIR = Path(os.environ.get("JSHQ_DATA_DIR", "/app/data"))
USERS_PATH = DATA_DIR / "users.json"

ID_PREFIX = "u_"
MIN_PASSWORD_LEN = 10

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 14, 8, 1

_lock = threading.RLock()

# Failed-login throttle, in memory: key -> list of failure timestamps.
_failures: dict = {}
_MAX_FAILURES = 5
_FAILURE_WINDOW = 15 * 60


class UserError(ValueError):
    """Raised for validation problems that are safe to show to the user."""


def is_local_id(user_id: str) -> bool:
    return user_id.startswith(ID_PREFIX)


# ── Password hashing ───────────────────────────────────────────────────────────

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, digest_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt_hex),
            n=int(n), r=int(r), p=int(p), dklen=len(digest_hex) // 2,
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except Exception:
        return False


# Verified against when the email is unknown, so a miss costs the same as a hit.
_DUMMY_HASH = hash_password(secrets.token_hex(8))


def validate_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LEN:
        raise UserError(f"Password must be at least {MIN_PASSWORD_LEN} characters")


# ── Storage ────────────────────────────────────────────────────────────────────

def _load() -> dict:
    if USERS_PATH.exists():
        try:
            return json.loads(USERS_PATH.read_text())
        except Exception:
            return {}
    return {}


def _save(users: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = USERS_PATH.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(users, f, indent=2)
    os.replace(tmp, USERS_PATH)


def _public(u: dict) -> dict:
    return {
        "id": u["id"],
        "email": u["email"],
        "name": u["name"],
        "created_at": u["created_at"],
        "has_password": bool(u.get("pw_hash")),
        "sso_providers": sorted({link.split(":", 1)[0] for link in (u.get("sso_links") or []) if ":" in link}),
    }


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


# ── Operations ─────────────────────────────────────────────────────────────────

def create_user(name: str, email: str, password: str) -> dict:
    name = (name or "").strip()
    email = normalize_email(email)
    if not name:
        raise UserError("Name is required")
    if "@" not in email or "|" in email:
        raise UserError("Enter a valid email address")
    validate_password(password)
    with locked(USERS_PATH, _lock):
        users = _load()
        if any(u["email"] == email for u in users.values()):
            raise UserError("An account with that email already exists")
        user = {
            "id": ID_PREFIX + secrets.token_hex(8),
            "email": email,
            "name": name,
            "pw_hash": hash_password(password),
            "created_at": int(time.time()),
        }
        users[user["id"]] = user
        _save(users)
    return _public(user)


def find_by_email(email: str) -> Optional[dict]:
    norm = normalize_email(email)
    if not norm:
        return None
    u = next((u for u in _load().values() if u["email"] == norm), None)
    return _public(u) if u else None


def find_by_sso(provider: str, subject: str) -> Optional[dict]:
    link = f"{provider}:{subject}"
    u = next((u for u in _load().values() if link in (u.get("sso_links") or [])), None)
    return _public(u) if u else None


def link_sso_identity(user_id: str, provider: str, subject: str, name: str = "") -> Optional[dict]:
    link = f"{provider}:{subject}"
    with locked(USERS_PATH, _lock):
        users = _load()
        u = users.get(user_id)
        if not u:
            return None
        links = list(u.get("sso_links") or [])
        if link not in links:
            links.append(link)
            u["sso_links"] = links
        if name and not u.get("name"):
            u["name"] = name.strip()
        _save(users)
        return _public(u)


def create_sso_user(name: str, email: str, provider: str, subject: str) -> dict:
    """Create a passwordless account linked to an external SSO provider (Google/Microsoft/GitHub)."""
    email = normalize_email(email)
    name = (name or "").strip() or (email.split("@")[0] if "@" in email else "User")
    if "@" not in email or "|" in email:
        raise UserError("Enter a valid email address")
    link = f"{provider}:{subject}"
    with locked(USERS_PATH, _lock):
        users = _load()
        existing = next((u for u in users.values() if u["email"] == email), None)
        if existing:
            links = list(existing.get("sso_links") or [])
            if link not in links:
                links.append(link)
                existing["sso_links"] = links
                _save(users)
            return {**_public(existing), "created": False}
        user = {
            "id": ID_PREFIX + secrets.token_hex(8),
            "email": email,
            "name": name,
            "pw_hash": "",
            "sso_links": [link],
            "created_at": int(time.time()),
        }
        users[user["id"]] = user
        _save(users)
    return {**_public(user), "created": True}


def has_password(user_id: str) -> bool:
    u = _load().get(user_id)
    return bool(u and u.get("pw_hash"))


def exists(user_id: str) -> bool:
    return user_id in _load()


def list_users() -> list:
    return sorted((_public(u) for u in _load().values()), key=lambda u: u["created_at"])


def delete_user(user_id: str) -> bool:
    with locked(USERS_PATH, _lock):
        users = _load()
        if user_id not in users:
            return False
        del users[user_id]
        _save(users)
    return True


def _replace_password(user: dict, password: str) -> None:
    user["pw_hash"] = hash_password(password)
    user["session_version"] = user.get("session_version", 0) + 1
    user["password_changed_at"] = int(time.time())
    user.pop("password_reset", None)


def session_version(user_id: str) -> int | None:
    user = _load().get(user_id)
    return user.get("session_version", 0) if user else None


def set_password(user_id: str, password: str, *, current_password: str | None = None) -> dict:
    validate_password(password)
    with locked(USERS_PATH, _lock):
        users = _load()
        user = users.get(user_id)
        if not user:
            raise UserError("User not found")
        if current_password is not None and not verify_password(current_password, user.get("pw_hash", "")):
            raise PermissionError("Current password is incorrect")
        _replace_password(user, password)
        _save(users)
    return _public(user)


def issue_password_reset(user_id: str, ttl: int) -> str | None:
    with locked(USERS_PATH, _lock):
        users = _load()
        user = users.get(user_id)
        if not user or not user.get("pw_hash"):
            return None
        token = secrets.token_urlsafe(32)
        user["password_reset"] = {
            "purpose": "password_reset",
            "digest": hashlib.sha256(token.encode()).hexdigest(),
            "expires_at": int(time.time()) + ttl,
        }
        _save(users)
    return token


def redeem_password_reset(token: str, password: str) -> dict | None:
    validate_password(password)
    digest = hashlib.sha256(token.encode()).hexdigest()
    with locked(USERS_PATH, _lock):
        users = _load()
        now = int(time.time())
        for user in users.values():
            reset = user.get("password_reset", {})
            if (user.get("pw_hash") and reset.get("purpose") == "password_reset"
                    and reset["expires_at"] > now and hmac.compare_digest(reset["digest"], digest)):
                _replace_password(user, password)
                _save(users)
                return _public(user)
    return None


def check_password(user_id: str, password: str) -> bool:
    u = _load().get(user_id)
    return bool(u and u.get("pw_hash") and verify_password(password, u["pw_hash"]))


def throttled(key: str) -> bool:
    now = time.time()
    recent = [t for t in _failures.get(key, []) if now - t < _FAILURE_WINDOW]
    _failures[key] = recent
    return len(recent) >= _MAX_FAILURES


def authenticate(email: str, password: str, client: str = "") -> Optional[dict]:
    """Return the public user dict on success, None on bad credentials.

    Raises UserError when the caller has failed too many times recently.
    """
    email = normalize_email(email)
    key = f"{client}|{email}"
    if throttled(key):
        raise UserError("Too many failed attempts — wait a few minutes and try again")
    user = next((u for u in _load().values() if u["email"] == email), None)
    pw_hash = (user.get("pw_hash") if user else "") or _DUMMY_HASH
    ok = verify_password(password, pw_hash) and bool(user and user.get("pw_hash"))
    if user and ok:
        _failures.pop(key, None)
        return {**_public(user), "session_version": user.get("session_version", 0)}
    _failures.setdefault(key, []).append(time.time())
    return None
