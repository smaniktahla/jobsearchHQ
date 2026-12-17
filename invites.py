"""
Email invites for JobSearchHQ.

An admin invites someone by email; we hand them a one-time link instead of a
password we picked for them. They land on /accept-invite, set their own name
and password, and that becomes a normal local account (see local_users.py).

Invites live in /app/data/invites.json (mode 0600), keyed by token.
"""

import json
import os
import secrets
import threading
import time
from pathlib import Path

from account_store_lock import locked
import local_users

DATA_DIR = Path(os.environ.get("JSHQ_DATA_DIR", "/app/data"))
INVITES_PATH = DATA_DIR / "invites.json"

TOKEN_BYTES = 32
INVITE_TTL_SECONDS = 7 * 24 * 60 * 60

_lock = threading.RLock()


class InviteError(ValueError):
    """Raised for validation problems that are safe to show to the user."""


def _load() -> dict:
    if INVITES_PATH.exists():
        try:
            return json.loads(INVITES_PATH.read_text())
        except Exception:
            return {}
    return {}


def _save(invites: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = INVITES_PATH.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(invites, f, indent=2)
    os.replace(tmp, INVITES_PATH)


def _norm_email(email: str) -> str:
    return (email or "").strip().lower()


def _public(token: str, inv: dict) -> dict:
    return {
        "token": token,
        "email": inv["email"],
        "invited_by": inv["invited_by"],
        "created_at": inv["created_at"],
        "expires_at": inv["expires_at"],
    }


def create_invite(email: str, invited_by: str) -> dict:
    email = _norm_email(email)
    if "@" not in email or "|" in email:
        raise InviteError("Enter a valid email address")
    with locked(INVITES_PATH, _lock):
        invites = _load()
        for inv in invites.values():
            if inv["email"] == email and inv["expires_at"] > int(time.time()):
                raise InviteError("There's already a pending invite for that email")
        now = int(time.time())
        token = secrets.token_urlsafe(TOKEN_BYTES)
        invite = {
            "email": email,
            "invited_by": invited_by,
            "created_at": now,
            "expires_at": now + INVITE_TTL_SECONDS,
        }
        invites[token] = invite
        _save(invites)
    return _public(token, invite)


def list_invites() -> list:
    now = int(time.time())
    with locked(INVITES_PATH, _lock):
        invites = _load()
        live = {t: inv for t, inv in invites.items() if inv["expires_at"] > now}
        if len(live) != len(invites):
            _save(live)
    return sorted((_public(t, inv) for t, inv in live.items()), key=lambda i: i["created_at"])


def get_invite(token: str) -> dict | None:
    inv = _load().get(token)
    if not inv:
        return None
    if inv["expires_at"] <= int(time.time()):
        revoke_invite(token)
        return None
    return _public(token, inv)


def revoke_invite(token: str) -> bool:
    with locked(INVITES_PATH, _lock):
        invites = _load()
        if token not in invites:
            return False
        del invites[token]
        _save(invites)
    return True


def consume_invite_for_email(email: str, token: str = "") -> dict | None:
    """If an unexpired invite matches `email` (and `token` if supplied), revoke and return it."""
    norm = _norm_email(email)
    if not norm:
        return None
    now = int(time.time())
    with locked(INVITES_PATH, _lock):
        invites = _load()
        match_token = None
        if token:
            inv = invites.get(token)
            if inv and inv["expires_at"] > now and inv["email"] == norm:
                match_token = token
        if not match_token:
            for t, inv in invites.items():
                if inv["expires_at"] > now and inv["email"] == norm:
                    match_token = t
                    break
        if not match_token:
            return None
        inv = invites.pop(match_token)
        _save(invites)
        return _public(match_token, inv)


def accept_local(token: str, name: str, password: str) -> dict | None:
    """Serialize local acceptance, SSO consumption, and revocation."""
    with locked(INVITES_PATH, _lock):
        records = _load()
        invite = records.get(token)
        if not invite or invite["expires_at"] <= int(time.time()):
            return None
        account = local_users.create_user(name, invite["email"], password)
        del records[token]
        _save(records)
    return account
