"""Local account password recovery. Author: Codex."""

import hashlib
import logging
import os
import re
import sqlite3

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, ValidationError

import local_users
import transactional_email as mail
from auth import _is_https, clear_session_cookie

router = APIRouter()
logger = logging.getLogger("uvicorn.error")
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
GENERIC = "If an eligible account exists for that email address, we’ll send password reset instructions shortly."
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")


class RecoveryRequest(BaseModel):
    email: str = Field(max_length=254)


class PasswordReset(BaseModel):
    token: str = Field(max_length=128)
    password: str = Field(max_length=1024)
    confirm_password: str = Field(max_length=1024)


def read_input(model):
    async def parse(request: Request):
        if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            raise HTTPException(415, "Use JSON for account recovery", headers=HEADERS)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 16_384:
                raise HTTPException(413, "Recovery request is too large", headers=HEADERS)
            body.extend(chunk)
        try:
            return model.model_validate_json(body)
        except ValidationError as exc:
            # Validation errors can contain submitted passwords and reset tokens.
            raise HTTPException(400, "Check your recovery details and try again", headers=HEADERS) from exc
    return parse


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


def reset_minutes():
    return min(120, max(5, int(os.getenv("JSHQ_PASSWORD_RESET_MINUTES", "30"))))


def send_recovery(email):
    try:
        account = local_users.find_by_email(email)
        if not account:
            return
        if not account["has_password"]:
            if "google" in account["sso_providers"]:
                mail.deliver("google_recovery", account["id"], email,
                             mail.render("google_recovery", "https://accounts.google.com/signin/recovery"))
            return
        origin = mail.public_origin()
        minutes = reset_minutes()
        token = local_users.issue_password_reset(account["id"], minutes * 60)
        if token:
            # Fragments stay in the browser and are not sent in GET requests or access logs.
            link = f"{origin}/reset-password#token={token}"
            mail.deliver("password_reset", account["id"], email,
                         mail.render("password_reset", link, minutes=minutes))
    except (OSError, ValueError, sqlite3.Error):
        logger.warning("JSHQ recovery could not be processed")


def password_changed(account):
    logger.info("JSHQ local password changed: account=%s", account["id"])
    if mail.configured():
        mail.deliver("password_changed", account["id"], account["email"],
                     mail.render("password_changed", "https://ninjamonkey.dev/#contact"))


@router.get("/static/forgot-password.html", include_in_schema=False)
@router.get("/forgot-password", include_in_schema=False)
def forgot_password():
    return FileResponse("static/forgot-password.html", headers=HEADERS)


@router.get("/static/reset-password.html", include_in_schema=False)
@router.get("/reset-password", include_in_schema=False)
def reset_password():
    return FileResponse("static/reset-password.html", headers=HEADERS)


@router.post("/api/auth/password-reset/request")
def request_reset(request: Request, tasks: BackgroundTasks,
                  data: RecoveryRequest = Depends(read_input(RecoveryRequest))):
    email = local_users.normalize_email(data.email)
    client = request.client.host if request.client else "unknown"
    if mail.configured() and "@" in email and not any(c.isspace() for c in email):
        try:
            allowed = mail.allow_attempt([
                ("reset:global", 120, 3600),
                ("reset:ip:" + fingerprint(client), 12, 900),
                ("reset:email:" + fingerprint(email), 1, 900),
            ])
            if allowed:
                tasks.add_task(send_recovery, email)
        except (OSError, sqlite3.Error):
            logger.warning("JSHQ recovery request could not be scheduled")
    return JSONResponse({"message": GENERIC}, status_code=202, headers=HEADERS)


@router.post("/api/auth/password-reset/confirm")
def confirm_reset(request: Request, tasks: BackgroundTasks,
                  data: PasswordReset = Depends(read_input(PasswordReset))):
    if data.password != data.confirm_password:
        return JSONResponse({"detail": "Passwords do not match."}, status_code=400, headers=HEADERS)
    invalid = JSONResponse({"detail": "This reset link is invalid or has expired."}, status_code=400, headers=HEADERS)
    if not TOKEN_PATTERN.fullmatch(data.token):
        return invalid
    try:
        client = request.client.host if request.client else "unknown"
        if not mail.allow_attempt([("redeem:ip:" + fingerprint(client), 30, 900)]):
            return JSONResponse({"detail": "Too many attempts. Try again later."}, status_code=429, headers=HEADERS)
        account = local_users.redeem_password_reset(data.token, data.password)
    except local_users.UserError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400, headers=HEADERS)
    except (OSError, sqlite3.Error):
        return JSONResponse({"detail": "Account recovery is temporarily unavailable."}, status_code=503, headers=HEADERS)
    if not account:
        return invalid
    tasks.add_task(password_changed, account)
    response = JSONResponse({"redirect": "/auth/login"}, headers=HEADERS)
    clear_session_cookie(response, secure=_is_https(request))
    return response
