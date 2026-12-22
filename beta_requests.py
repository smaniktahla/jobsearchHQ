"""Author: Codex. Verified beta applications. The website has no review privileges."""

import hmac
import logging
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from hashlib import sha256

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Request,
    Response,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

import auth
import beta_insights
import invites
import local_users
import transactional_email as mail
from auth import beta_review_enabled as enabled
from auth import require_admin_session

log = logging.getLogger(__name__)
router = APIRouter()
ADMIN = Depends(require_admin_session)
NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def digest(value):
    return sha256(value.encode()).hexdigest()


@contextmanager
def ledger():
    with mail.database() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS beta_requests(
          id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
          feedback TEXT NOT NULL, token_hash TEXT UNIQUE, expires INTEGER,
          state TEXT NOT NULL, verified_at INTEGER, reviewer TEXT, reviewed_at INTEGER)""")
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "DELETE FROM beta_requests WHERE state='pending' AND expires<=?",
            (int(time.time()),),
        )
        yield db


class Application(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100)
    email: str = Field(
        max_length=254, pattern=r"^[a-zA-Z0-9._+'-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
    )
    feedback: str = Field(default="", max_length=600)


async def intake(request: Request):
    expected = os.getenv("JSHQ_BETA_INTAKE_SECRET", "")
    if not enabled() or not hmac.compare_digest(
        request.headers.get("authorization", "").encode(),
        ("Bearer " + expected).encode(),
    ):
        raise HTTPException(403)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 16384:
            raise HTTPException(413)
        body.extend(chunk)
    try:
        return Application.model_validate_json(body)
    except ValidationError:
        raise HTTPException(400, "Invalid application") from None


INTAKE = Depends(intake)


@router.post("/internal/beta-requests", include_in_schema=False, status_code=202)
def apply(data: Application = INTAKE):
    if not mail.configured():
        raise HTTPException(503)
    origin = mail.public_origin()
    email = data.email.lower()
    reference = digest(email)
    if not mail.allow_attempt(
        [
            ("beta:global", 120, 3600),
            ("beta:" + reference, 3, 3600),
            ("beta:cooldown:" + reference, 1, 60),
        ]
    ):
        return {"ok": True}
    if local_users.find_by_email(email):
        return {"ok": True}
    token = secrets.token_urlsafe(32)
    with ledger() as db:
        saved = db.execute(
            """INSERT INTO beta_requests(id,email,name,feedback,token_hash,expires,state)
          VALUES (?,?,?,?,?,?,'pending') ON CONFLICT(email) DO UPDATE SET
          name=excluded.name,feedback=excluded.feedback,token_hash=excluded.token_hash,
          expires=excluded.expires WHERE beta_requests.state='pending'""",
            (
                secrets.token_hex(16),
                email,
                data.name,
                data.feedback,
                digest(token),
                int(time.time()) + 1800,
            ),
        )
        if not saved.rowcount:
            return {"ok": True}
    link = origin + "/confirm-beta#" + token
    status = mail.deliver(
        "beta_verify", reference, email, mail.render("beta_verify", link)
    )
    if status != "submitted":
        raise HTTPException(503)
    return {"ok": True}


@router.get("/confirm-beta")
def confirmation_page():
    return FileResponse("static/confirm-beta.html", headers=NO_STORE)


class Confirmation(BaseModel):
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


def notify_admin():
    # Only a server-side admin identity can supply the recipient.
    try:
        admin = auth.get_admin_user_id()
        if not admin:
            return
        addresses = {u["email"] for u in local_users.list_users() if u["id"] == admin}
        if not addresses:
            addresses = {
                email
                for email, uid in (
                    auth.load_system_config().get("oidc_email_map") or {}
                ).items()
                if uid == admin
            }
        if len(addresses) != 1:
            log.warning("Beta alert needs a unique admin address")
            return
        link = mail.public_origin() + "/#settings/admin"
        result = mail.deliver(
            "beta_review",
            digest(admin),
            addresses.pop(),
            mail.render("beta_review", link),
        )
        if result != "submitted":
            log.warning("Beta admin alert was not submitted")
    except (OSError, sqlite3.Error, ValueError, KeyError, RuntimeError):
        log.warning("Beta admin alert unavailable")


@router.post("/api/beta/confirm")
def confirm(data: Confirmation, tasks: BackgroundTasks):
    if not enabled():
        raise HTTPException(404)
    now = int(time.time())
    with ledger() as db:
        updated = db.execute(
            """UPDATE beta_requests SET state='verified',verified_at=?,
          expires=NULL,token_hash=NULL WHERE token_hash=? AND expires>? AND state='pending'""",
            (now, digest(data.token), now),
        )
        if not updated.rowcount:
            raise HTTPException(400, "This verification link is invalid or expired.")
    tasks.add_task(notify_admin)
    return {"ok": True}


@router.get("/api/admin/beta-insights")
def insights(response: Response, include_all: bool = False, user=ADMIN):
    if not enabled():
        raise HTTPException(404)
    response.headers.update(NO_STORE)
    with ledger() as db:
        stats = beta_insights.queue_stats(db)
    return {"requests": stats, "accounts": beta_insights.summary(include_all)}


@router.get("/api/admin/beta-insights/preview/{stage}")
def outreach_preview(stage: str, response: Response, user=ADMIN):
    if not enabled() or stage not in beta_insights.OUTREACH:
        raise HTTPException(404)
    response.headers.update(NO_STORE)
    return beta_insights.preview(stage)


@router.get("/api/admin/beta-requests")
def queue(response: Response, user=ADMIN):
    response.headers.update(NO_STORE)
    if not enabled():
        return {"enabled": False, "items": []}
    with ledger() as db:
        rows = db.execute("""SELECT id,email,name,feedback,state,verified_at FROM beta_requests
          WHERE verified_at IS NOT NULL AND state IN ('verified','waitlisted')
          ORDER BY verified_at""")
        return {
            "enabled": True,
            "items": [
                dict(
                    zip(("id", "email", "name", "feedback", "state", "verified_at"), r)
                )
                for r in rows
            ],
        }


def decide(request_id, action, admin_id):
    if not enabled():
        raise HTTPException(404)
    state = {
        "approve": "approved",
        "waitlist": "waitlisted",
        "decline": "declined",
    }.get(action)
    if not state:
        raise HTTPException(400)
    invite = None
    with ledger() as db:
        row = db.execute(
            """SELECT email FROM beta_requests WHERE id=? AND verified_at IS NOT NULL
            AND state IN ('verified','waitlisted')""",
            (request_id,),
        ).fetchone()
        if not row:
            raise HTTPException(409, "No verified request awaiting review")
        if action == "approve":
            if local_users.find_by_email(row[0]):
                raise HTTPException(409, "Account already exists")
            try:
                invite = invites.create_invite(row[0], invited_by=admin_id)
            except invites.InviteError as exc:
                raise HTTPException(409, str(exc)) from exc
        db.execute(
            "UPDATE beta_requests SET state=?,reviewer=?,reviewed_at=? WHERE id=?",
            (state, admin_id, int(time.time()), request_id),
        )
    return invite
