"""Author: Codex. Synthetic-only Job Inbox API. Never expose as a provider MX."""

import hashlib
import hmac
import json
import os
import re
import secrets
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

import inbox_store as store
from auth import get_current_user, require_admin_session
from inbox_parser import safe_url

SESSION = Depends(get_current_user)
ADMIN = Depends(require_admin_session)


def tenant(request: Request, response: Response, user=SESSION):
    if not store.allowed(user.id):
        raise HTTPException(404)
    if request.method != "GET" and (
        request.headers.get("x-job-inbox") != "1"
        or request.headers.get("sec-fetch-site", "same-origin")
        not in ("same-origin", "none")
    ):
        raise HTTPException(403)
    response.headers["Cache-Control"] = "no-store"
    return user.id


router = APIRouter()
api = APIRouter(prefix="/api/job-inbox")
UID = Depends(tenant)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Policy(Strict):
    auto_import: bool


class Sender(Strict):
    email: str = Field(max_length=254)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value):
        if not re.fullmatch(
            r"[a-zA-Z0-9._+-]{1,64}@[a-zA-Z0-9.-]+\.(?:test|invalid)", value.lower()
        ):
            raise ValueError("Synthetic sender required")
        return value.lower()


class Confirmation(Sender):
    token: str = Field(min_length=1, max_length=128)


class Selection(Strict):
    id: str = Field(pattern="^[a-f0-9]{32}$")
    title: str = Field(min_length=1, max_length=200, pattern=r"^[^<>\x00-\x1f]+$")
    company: str = Field(min_length=1, max_length=200, pattern=r"^[^<>\x00-\x1f]+$")


class Choices(Strict):
    candidates: list[Selection] = Field(min_length=1, max_length=20)


class Bulk(Strict):
    ids: list[str] = Field(min_length=1, max_length=100)


def settings(db, uid):
    row = db.execute("SELECT * FROM aliases WHERE uid=?", (uid,)).fetchone()
    senders = db.execute(
        "SELECT email FROM senders WHERE uid=? AND verified=1 ORDER BY email", (uid,)
    )
    return {
        "active": bool(row and row["active"]),
        "address": store.address(row["generation"]) if row else "",
        "auto_import": bool(row and row["auto_import"]),
        "limits": store.limits(),
        "senders": [r[0] for r in senders],
    }


@api.get("/settings")
def read_settings(uid=UID):
    with store.transaction() as db:
        return settings(db, uid)


@api.post("/enable")
def enable(uid=UID):
    with store.transaction() as db:
        db.execute(
            """INSERT INTO aliases(uid,generation,lookup,active) VALUES(?,?,?,1)
            ON CONFLICT(uid) DO UPDATE SET active=1""",
            (uid, *store.new_alias()),
        )
        return settings(db, uid)


@api.post("/settings")
def set_policy(body: Policy, uid=UID):
    with store.transaction() as db:
        db.execute(
            "UPDATE aliases SET auto_import=? WHERE uid=?", (body.auto_import, uid)
        )
        return settings(db, uid)


@api.post("/pause")
def pause(uid=UID):
    with store.transaction() as db:
        db.execute("UPDATE aliases SET active=0 WHERE uid=?", (uid,))
        db.execute(
            "UPDATE messages SET state='queued',lease=NULL,due=0 WHERE uid=? AND state='processing'",
            (uid,),
        )
        return settings(db, uid)


@api.post("/rotate")
def rotate(uid=UID):
    with store.transaction() as db:
        db.execute(
            "UPDATE aliases SET generation=?,lookup=? WHERE uid=?",
            (*store.new_alias(), uid),
        )
        return settings(db, uid)


def proof(uid, email, nonce):
    # Synthetic mailbox substitute. No mail sent. Only the offline fixture harness
    # has access to the relay secret and can derive the confirmation code.
    return hmac.new(
        os.environ["JSHQ_INBOX_SECRET"].encode(),
        json.dumps(["verify", uid, email, nonce]).encode(),
        hashlib.sha256,
    ).hexdigest()[:24]


@api.post("/senders/verify")
def verify(body: Sender, uid=UID):
    with store.transaction() as db:
        if not settings(db, uid)["active"]:
            raise HTTPException(409, "Enable the inbox first.")
        if not store.count(db, uid, "verification", 5, 3600):
            raise HTTPException(429)
        db.execute(
            """INSERT INTO senders(uid,email,token,expires) VALUES(?,?,?,?)
            ON CONFLICT(uid,email) DO UPDATE SET token=excluded.token,expires=excluded.expires
            WHERE verified=0""",
            (uid, body.email, secrets.token_hex(24), store.now() + 900),
        )
    return {"ok": True}


@api.post("/senders/confirm")
def confirm(body: Confirmation, uid=UID):
    with store.transaction() as db:
        row = db.execute(
            "SELECT token FROM senders WHERE uid=? AND email=? AND verified=0 AND expires>?",
            (uid, body.email, store.now()),
        ).fetchone()
        if not row or not hmac.compare_digest(
            proof(uid, body.email, row[0]).encode(), body.token.encode()
        ):
            raise HTTPException(400, "Invalid or expired confirmation code.")
        db.execute(
            "UPDATE senders SET verified=1,token=NULL,expires=NULL WHERE uid=? AND email=?",
            (uid, body.email),
        )
        return settings(db, uid)


@api.post("/senders/remove")
def remove(body: Sender, uid=UID):
    with store.transaction() as db:
        db.execute("DELETE FROM senders WHERE uid=? AND email=?", (uid, body.email))
        db.execute(
            "DELETE FROM messages WHERE uid=? AND sender=? AND state IN ('queued','processing','failed')",
            (uid, body.email),
        )
        return settings(db, uid)


SUMMARY = """SELECT m.id,m.sender,m.created,m.state,m.reason,
    m.prior_imported + count(CASE WHEN c.state='imported' THEN 1 END) imported,
    m.prior_duplicates + count(CASE WHEN c.state='duplicate' THEN 1 END) duplicates,
    count(CASE WHEN c.state='review' THEN 1 END) review
    FROM messages m LEFT JOIN candidates c ON m.uid=c.uid AND m.id=c.mid WHERE m.uid=?"""


@api.get("/messages")
def history(
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    state: str = "",
    uid=UID,
):
    with store.transaction() as db:
        store.purge(db)
        where = " AND m.state=?" if state and state != "all" else ""
        args = (uid, state) if where else (uid,)
        total = db.execute(
            "SELECT count(*) FROM messages m WHERE m.uid=?" + where, args
        ).fetchone()[0]
        rows = db.execute(
            SUMMARY
            + where
            + " GROUP BY m.id ORDER BY m.created DESC,m.rowid DESC LIMIT ? OFFSET ?",
            (*args, limit, offset),
        )
        return {"messages": [dict(r) for r in rows], "total": total}


def detail(db, uid, mid):
    row = db.execute(SUMMARY + " AND m.id=? GROUP BY m.id", (uid, mid)).fetchone()
    if not row:
        raise HTTPException(404)
    items = db.execute("SELECT * FROM candidates WHERE uid=? AND mid=?", (uid, mid))
    return dict(
        row,
        candidates=[
            dict(
                json.loads(c["payload"]),
                id=c["id"],
                state=c["state"],
                job_id=c["job_id"],
            )
            for c in items
        ],
    )


@api.get("/messages/{mid}")
def read_message(mid: str, uid=UID):
    with store.transaction() as db:
        store.purge(db)
        return detail(db, uid, mid)


@api.post("/messages/{mid}/import")
def select(mid: str, body: Choices, uid=UID):
    with store.transaction() as db:
        store.purge(db)
        message = detail(db, uid, mid)
        if (
            message["state"] not in ("review", "imported", "duplicates")
            or not settings(db, uid)["active"]
        ):
            raise HTTPException(409)
        available = {item["id"] for item in message["candidates"]}
        if any(choice.id not in available for choice in body.candidates):
            raise HTTPException(404)
    # Persist each successful import before starting another. A later failure
    # must not roll back usage or completion for previously saved files.
    for choice in body.candidates:
        with store.transaction() as db:
            row = db.execute(
                """SELECT c.* FROM candidates c JOIN aliases a USING(uid)
                WHERE c.uid=? AND c.mid=? AND c.id=? AND a.active=1""",
                (uid, mid, choice.id),
            ).fetchone()
            if not row:
                raise HTTPException(409)
            if row["state"] == "review":
                store.apply(db, row, choice)
                store.finish(db, uid, mid)
    with store.transaction() as db:
        return detail(db, uid, mid)


@api.post("/messages/{mid}/retry")
def retry(mid: str, uid=UID):
    with store.transaction() as db:
        store.purge(db)
        if store.full(db):
            raise HTTPException(503)
        if not store.count(db, uid, "manual_retry", 3):
            raise HTTPException(429)
        if not db.execute(
            """UPDATE messages SET state='queued',attempts=0,due=0,reason='review_required'
            WHERE uid=? AND id=? AND state='failed' AND reason='temporary_failure'""",
            (uid, mid),
        ).rowcount:
            raise HTTPException(409)
    return {"ok": True}


@api.post("/messages/{mid}/junk")
def junk(mid: str, uid=UID):
    with store.transaction() as db:
        if not db.execute(
            "UPDATE messages SET state='junk',sender='',reason='reported' WHERE uid=? AND id=?",
            (uid, mid),
        ).rowcount:
            raise HTTPException(404)
        db.execute("DELETE FROM candidates WHERE uid=? AND mid=?", (uid, mid))
        store.count(db, uid, "reported")
    return {"ok": True}


@api.post("/messages/bulk-delete")
def bulk_delete(body: Bulk, uid=UID):
    with store.transaction() as db:
        db.executemany(
            "DELETE FROM messages WHERE uid=? AND id=?",
            ((uid, mid) for mid in body.ids),
        )
    return {"ok": True}


@api.delete("/messages/{mid}")
def delete(mid: str, uid=UID):
    return bulk_delete(Bulk(ids=[mid]), uid)


router.include_router(api)


class Card(Strict):
    title: str = Field(max_length=200)
    company: str = Field(max_length=200)
    url: str = Field(max_length=2048)
    source: str = Field(max_length=253)
    description: str = Field(max_length=16000)
    complete: bool
    confidence: Literal["high", "review"]
    requisition_id: str = Field(max_length=80, default="")
    source_job_id: str = Field(max_length=128, default="")
    location: str = Field(max_length=256, default="")
    description_kind: Literal["none", "snippet", "full"] = "none"
    method: Literal["mail-v1"] = "mail-v1"
    evidence: str = Field(max_length=64, default="")
    review_reasons: list[Literal["check_details", "check_content"]] = Field(
        default_factory=list, max_length=5
    )

    @field_validator("title", "company", "location", "requisition_id", "source")
    @classmethod
    def check_display(cls, value):
        if re.search(r"[<>\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]|^[=+@-]", value):
            raise ValueError("Unsafe field")
        return value

    @field_validator("url")
    @classmethod
    def check_url(cls, value):
        if value and safe_url(value) != value:
            raise ValueError("Unsafe link")
        return value


class Report(Strict):
    recipient: str = Field(pattern=r"^jobs-[a-f0-9]{48}@inbox\.example\.invalid$")
    sender: str = Field(max_length=254)
    authenticated: bool
    event: str = Field(pattern="^[a-f0-9]{64}$")
    fingerprint: str = Field(pattern="^[a-f0-9]{64}$")
    state: Literal["ok", "blocked", "junk", "review"]
    candidates: list[Card] = Field(max_length=20)


@router.post("/internal/inbound-email/synthetic", include_in_schema=False)
async def ingress(request: Request):
    if not store.enabled():
        raise HTTPException(404)
    if not re.fullmatch("[a-f0-9]{64}", request.headers.get("x-inbox-signature", "")):
        raise HTTPException(401)
    stamp = request.headers.get("x-inbox-time", "")
    if not re.fullmatch("[0-9]{10}", stamp) or abs(store.now() - int(stamp)) > 300:
        raise HTTPException(401)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 524288:
            raise HTTPException(413)
        body.extend(chunk)
    expected = hmac.new(
        os.environ["JSHQ_INBOX_SECRET"].encode(),
        stamp.encode() + b"." + body,
        hashlib.sha256,
    )
    if not hmac.compare_digest(
        expected.hexdigest().encode(),
        request.headers.get("x-inbox-signature", "").encode(),
    ):
        raise HTTPException(401)
    try:
        report = Report.model_validate_json(body)
    except ValidationError:
        raise HTTPException(400, "Invalid report") from None
    from starlette.concurrency import run_in_threadpool

    return Response(status_code=await run_in_threadpool(store.accept, report))


@router.get("/api/admin/job-inbox/metrics")
def metrics(user=ADMIN):
    if not store.enabled():
        raise HTTPException(404)
    with store.transaction() as db:
        rows = db.execute("SELECT kind,sum(n) FROM counters GROUP BY kind")
        return {
            "counts": dict(rows),
            "queue_age": db.execute(
                "SELECT ?-min(created) FROM messages WHERE state IN ('queued','processing')",
                (store.now(),),
            ).fetchone()[0],
        }
