import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Optional

import uvicorn
from fastapi import BackgroundTasks, Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from auth import (
    get_current_user,
    get_admin_user_id,
    get_agent_api_key,
    agent_scope,
    get_executor_api_key,
    require_admin_session,
    invalidate_discovery_cache,
    is_admin,
    is_oidc_configured,
    configured_login_providers,
    SOCIAL_PROVIDERS,
    is_social_provider_configured,
    get_social_provider_config,
    is_setup_complete,
    load_system_config,
    login_handler,
    local_login_handler,
    sso_login_handler,
    callback_handler,
    social_login_handler,
    social_callback_handler,
    logout_handler,
    edit_system_config,
    sign_digest_action,
    verify_digest_action,
    bootstrap_admin,
    require_admin,
    session_is_valid,
    setup_token_required,
    set_session_cookie,
    _is_https,
    _request_host,
)
import local_users
import invites
import account_recovery
import beta_requests
import transactional_email
from pydantic import BaseModel
from models import (
    ReviewStatus, AgentEvent, AgentEventType, AppConfig, ApplicationResult, SubmissionRecord,
    EmailCompose, EmailRecord, IntakeSource, Job, JobCreate, LanePayTarget, PostingEvidence,
    JobStatus, JobUpdate, MarketLane, ProfileUpdate, User,
)
import docx_builder
import docx_utils
import email_service
import jobspy_search
import linkedin_intake
import scoring
import storage
import archiving
import company_research
import people_search
import company_site_search
import glassdoor_scraper
import browser_connector
import ai_router
import lanes
import writing_samples
import activity
import scheduler
import auto_approve
import rejection_intake
import backfill
import quotas
import research_batch
from intake import process_intake
import jd_cleanup
import job_liveness
import resume_extraction
import inbox_api
import inbox_store

from network.api import router as network_router
from feedback import router as feedback_router

app = FastAPI(title="Job Search HQ", version="2.2")
app.include_router(account_recovery.router)
app.include_router(beta_requests.router)


class _RedactInviteAccess(logging.Filter):
    """Keep invite URLs and token-bearing routes out of routine access logs."""

    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, path, protocol, status = record.args
            route = path.partition("?")[0]
            if route.startswith(("/api/invites/", "/api/admin/invites/")):
                record.args = (client, method, "/api/invites/[redacted]", protocol, status)
            elif route in {"/accept-invite", "/reset-password", "/static/reset-password.html"}:
                record.args = (client, method, route, protocol, status)
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactInviteAccess())

app.add_middleware(GZipMiddleware, minimum_size=1024)
app.include_router(network_router)
app.include_router(feedback_router)
app.include_router(inbox_api.router)


# ── Lifecycle ──────────────────────────────────────────────────────────────────

@app.on_event("startup")
def on_startup():
    storage.ensure_dirs()
    docx_builder.ensure_dirs()
    scheduler.start_scheduler()
    if inbox_store.enabled():
        scheduler.get_scheduler().add_job(inbox_store.work_once, "interval", seconds=3, id="job_inbox", replace_existing=True, max_instances=1)


@app.on_event("shutdown")
def on_shutdown():
    scheduler.shutdown_scheduler()


# ── Helpers ───────────────────────────────────────────────────────────────────

def enrich_job(job: Job) -> dict:
    d = job.model_dump()
    d["follow_up_due"] = job.follow_up_due
    d["effective_total"] = job.effective_total
    d["score_is_user"] = job.score_is_user
    d["days_since_applied"] = job.days_since_applied
    d["ready_to_apply"] = job.ready_to_apply
    # Computed here because slim list responses drop cover_letters / tailored_resume.
    d["has_resume"] = job.has_resume_file
    d["has_cover_letters"] = job.has_cover_letter_files
    d["submission_unconfirmed"] = job.submission_unconfirmed
    d["intake_label"] = _intake_label(job)
    return d


# Heavy per-job fields the list views never render (raw_jd alone is ~75% of the
# full /api/jobs payload — 47 of 64 MB at ~5.9k jobs). Detail view fetches them per job.
_SLIM_DROP = ("raw_jd", "tailored_resume", "cover_letters", "status_history", "notes", "score_history")


def slim_job(d: dict) -> dict:
    for k in _SLIM_DROP:
        d.pop(k, None)
    if isinstance(d.get("score"), dict):
        d["score"].pop("raw_analysis", None)
    return d


def require_search_active(user_id: str):
    """Raise 423 if the user has paused job search (ingest/parse/score are all blocked)."""
    if storage.load_config(user_id).job_search_paused:
        raise HTTPException(423, "Job search is paused. Resume it in Settings to continue.")


# ── Auth & Setup routes (no auth required) ────────────────────────────────────

@app.get("/auth/login")
async def route_login(request: Request):
    return await login_handler(request)


@app.post("/auth/login/local")
async def route_login_local(request: Request):
    return await local_login_handler(request)


@app.get("/auth/sso")
async def route_sso(request: Request):
    return await sso_login_handler(request)


@app.get("/auth/sso/{provider}")
async def route_sso_provider(provider: str, request: Request):
    if provider == "oidc":
        return await sso_login_handler(request)
    return await social_login_handler(request, provider)


@app.get("/auth/callback")
async def route_callback(request: Request):
    return await callback_handler(request)


@app.get("/auth/callback/{provider}")
async def route_callback_provider(provider: str, request: Request):
    if provider == "oidc":
        return await callback_handler(request)
    return await social_callback_handler(request, provider)


@app.get("/auth/logout")
async def route_logout(request: Request):
    return await logout_handler(request)


@app.get("/api/auth/me")
async def auth_me(request: Request):
    """Returns current user info, 401 if not logged in, 503 if setup needed."""
    if not is_setup_complete():
        raise HTTPException(503, detail="setup_required")
    from auth import get_session_from_cookie
    session = get_session_from_cookie(request)
    if not session or not session_is_valid(session):
        raise HTTPException(401, detail="not_authenticated")
    user_id = session["user_id"]
    return {
        "local": local_users.is_local_id(user_id),
        "id": user_id,
        "email": session["email"],
        "name": session["name"],
        "is_admin": is_admin(user_id),
    }


@app.get("/setup")
async def serve_setup():
    # First-run only: once an admin exists there is nothing left to set up here.
    if is_setup_complete():
        return RedirectResponse("/auth/login")
    return FileResponse("static/setup.html")


@app.get("/api/setup/status")
async def setup_status():
    return {
        "needs_admin": not is_setup_complete(),
        "setup_token_required": setup_token_required(),
    }


@app.get("/api/auth/login-options")
async def login_options():
    providers = configured_login_providers()
    return {"sso": bool(providers), "providers": providers}


class AdminSetup(BaseModel):
    name: str
    email: str
    password: str
    setup_token: str = ""


@app.post("/api/setup/admin")
async def create_first_admin(data: AdminSetup, request: Request, tasks: BackgroundTasks):
    """Create the first admin account and sign them in. Refuses once an admin exists."""
    user = bootstrap_admin(data.name, data.email, data.password, data.setup_token)
    tasks.add_task(transactional_email.welcome, user)
    response = JSONResponse({"ok": True})
    set_session_cookie(response, user["id"], user["email"], user["name"], secure=_is_https(request))
    return response


# ── Admin: users & SSO (admin session required) ──────────────────────────────

class NewUser(BaseModel):
    name: str
    email: str
    password: str


class PasswordChange(BaseModel):
    current_password: str = ""
    new_password: str


class NewInvite(BaseModel):
    email: str


class InviteAccept(BaseModel):
    name: str
    password: str


class OidcConfig(BaseModel):
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    oidc_redirect_uri: str = ""


class NewUserDefaultsConfig(BaseModel):
    ai_enabled: bool = False
    fast_provider: str = "ollama"
    strong_provider: str = "ollama"
    ollama_url: str = ""
    ollama_model: str = ""
    daily_score_limit: int = 0
    daily_resume_limit: int = 0
    daily_cover_letter_limit: int = 0


class UserLimitsConfig(BaseModel):
    daily_score_limit: int = 0
    daily_resume_limit: int = 0
    daily_cover_letter_limit: int = 0


@app.get("/api/admin/users")
def admin_list_users(user: User = Depends(get_current_user)):
    require_admin(user)
    users = local_users.list_users()
    for u in users:
        u["usage"] = quotas.get_usage(u["id"])
    return users


@app.post("/api/admin/users")
def admin_create_user(data: NewUser, tasks: BackgroundTasks, user: User = Depends(get_current_user)):
    require_admin(user)
    try:
        account = local_users.create_user(data.name, data.email, data.password)
    except local_users.UserError as exc:
        raise HTTPException(400, str(exc)) from exc
    quotas.provision_new_user(account["id"], name=account["name"], email=account["email"])
    account["usage"] = quotas.get_usage(account["id"])
    tasks.add_task(transactional_email.welcome, account)
    return account


@app.put("/api/admin/users/{user_id}/limits")
def admin_set_user_limits(user_id: str, data: UserLimitsConfig, user: User = Depends(get_current_user)):
    require_admin(user)
    if not local_users.exists(user_id) and user_id != get_admin_user_id():
        raise HTTPException(404, "User not found")
    usage = quotas.set_user_limits(
        user_id,
        daily_score_limit=data.daily_score_limit,
        daily_resume_limit=data.daily_resume_limit,
        daily_cover_letter_limit=data.daily_cover_letter_limit,
    )
    return {"ok": True, "usage": usage}


@app.post("/api/admin/users/{user_id}/apply-defaults")
def admin_apply_defaults_to_user(user_id: str, user: User = Depends(get_current_user)):
    require_admin(user)
    if not local_users.exists(user_id):
        raise HTTPException(404, "User not found")
    usage = quotas.apply_defaults_to_user(user_id, include_ai=True, include_limits=True)
    return {"ok": True, "usage": usage}


@app.get("/api/admin/new-user-defaults")
def admin_get_new_user_defaults(user: User = Depends(get_current_user)):
    require_admin(user)
    return quotas.get_new_user_defaults()


@app.put("/api/admin/new-user-defaults")
def admin_save_new_user_defaults(data: NewUserDefaultsConfig, user: User = Depends(get_current_user)):
    require_admin(user)
    try:
        saved = quotas.save_new_user_defaults(data.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, **saved}


@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(user_id: str, user: User = Depends(get_current_user)):
    require_admin(user)
    if user_id == user.id:
        raise HTTPException(400, "You can't delete your own account")
    if not local_users.delete_user(user_id):
        raise HTTPException(404, "User not found")
    inbox_store.forget(user_id)
    return {"ok": True}


@app.post("/api/admin/users/{user_id}/password")
def admin_reset_password(user_id: str, data: PasswordChange, tasks: BackgroundTasks, user: User = Depends(get_current_user)):
    require_admin(user)
    try:
        account = local_users.set_password(user_id, data.new_password)
    except local_users.UserError as exc:
        raise HTTPException(400, str(exc)) from exc
    tasks.add_task(account_recovery.password_changed, account)
    return {"ok": True}


# ── Admin: invites ─────────────────────────────────────────────────────────────

def _invite_link(token: str) -> str:
    try:
        return f"{transactional_email.public_origin()}/accept-invite?token={token}"
    except ValueError as exc:
        raise HTTPException(503, "Configure the public application URL before sharing invitations") from exc


def _send_invitation(invite: dict, link: str) -> dict:
    reference = sha256(invite["email"].encode()).hexdigest()
    try:
        allowed = transactional_email.allow_attempt([
            ("invite:global", 120, 3600), ("invite:recipient:" + reference, 3, 3600),
        ])
        status = transactional_email.deliver(
            "invite", reference, invite["email"],
            transactional_email.render(
                "invite", link, google=is_social_provider_configured("google"), expires_at=invite["expires_at"],
            ),
        ) if allowed else "rate_limited"
    except (OSError, sqlite3.Error):
        status = "unavailable"
    return {**invite, "link": link, "emailed": status == "submitted", "delivery_status": status}


@app.post("/api/admin/beta-requests/{request_id}/{action}")
def review_beta_request(request_id: str, action: str, request: Request,
                        admin: User = Depends(require_admin_session)):
    if request.headers.get("x-beta-review") != "1" or request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
        raise HTTPException(403)
    if action == "approve":
        _invite_link("")
    invite = beta_requests.decide(request_id, action, admin.id)
    if not invite:
        return {"ok": True}
    delivery = _send_invitation(invite, _invite_link(invite["token"]))
    return {"ok": True, "delivery_status": delivery["delivery_status"]}


@app.get("/api/admin/invites")
def admin_list_invites(user: User = Depends(get_current_user)):
    require_admin(user)
    return invites.list_invites()


@app.post("/api/admin/invites")
def admin_create_invite(data: NewInvite, user: User = Depends(get_current_user)):
    require_admin(user)
    _invite_link("")
    if local_users.find_by_email(data.email):
        raise HTTPException(400, "An account with that email already exists")
    try:
        invite = invites.create_invite(data.email, invited_by=user.id)
    except invites.InviteError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _send_invitation(invite, _invite_link(invite["token"]))


@app.post("/api/admin/invites/{token}/resend")
def admin_resend_invite(token: str, user: User = Depends(get_current_user)):
    require_admin(user)
    invite = invites.get_invite(token)
    if not invite or local_users.find_by_email(invite["email"]):
        raise HTTPException(404, "No pending invitation")
    return _send_invitation(invite, _invite_link(token))


@app.delete("/api/admin/invites/{token}")
def admin_revoke_invite(token: str, user: User = Depends(get_current_user)):
    require_admin(user)
    if not invites.revoke_invite(token):
        raise HTTPException(404, "Invite not found")
    return {"ok": True}


@app.get("/api/invites/{token}")
async def get_invite(token: str):
    """Public: lets the accept-invite page show who the invite is for."""
    invite = invites.get_invite(token)
    if not invite:
        raise HTTPException(404, "This invite is invalid or has expired")
    return {"email": invite["email"]}


@app.post("/api/invites/{token}/accept")
def accept_invite(token: str, data: InviteAccept, request: Request, tasks: BackgroundTasks):
    """Public: the invited person sets their own name/password and is signed in."""
    try:
        new_user = invites.accept_local(token, data.name, data.password)
    except local_users.UserError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not new_user:
        raise HTTPException(404, "This invite is invalid or has expired")
    quotas.provision_new_user(new_user["id"], name=new_user["name"], email=new_user["email"])
    tasks.add_task(transactional_email.welcome, new_user)
    response = JSONResponse({"ok": True})
    set_session_cookie(
        response, new_user["id"], new_user["email"], new_user["name"], secure=_is_https(request),
    )
    return response


@app.get("/accept-invite")
async def serve_accept_invite(token: str = ""):
    if not token or not invites.get_invite(token):
        return RedirectResponse("/auth/login")
    return FileResponse("static/accept-invite.html", headers=account_recovery.HEADERS)


@app.post("/api/auth/password")
def change_own_password(data: PasswordChange, tasks: BackgroundTasks, user: User = Depends(get_current_user)):
    if not local_users.is_local_id(user.id) or not local_users.has_password(user.id):
        raise HTTPException(400, "Your sign-in is managed by your SSO provider")
    try:
        account = local_users.set_password(user.id, data.new_password, current_password=data.current_password)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except local_users.UserError as exc:
        raise HTTPException(400, str(exc)) from exc
    tasks.add_task(account_recovery.password_changed, account)
    return {"ok": True}


class SocialProviderConfig(BaseModel):
    enabled: bool = False
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    tenant: str = ""


class MultiSsoConfig(BaseModel):
    allow_open_signup: bool = False
    providers: dict[str, SocialProviderConfig] = {}
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    oidc_redirect_uri: str = ""
    oidc_label: str = ""


@app.get("/api/admin/sso")
def admin_get_sso(user: User = Depends(get_current_user)):
    require_admin(user)
    cfg = load_system_config()
    providers_out = {}
    for pid in SOCIAL_PROVIDERS:
        p = get_social_provider_config(pid, cfg)
        providers_out[pid] = {
            "enabled": bool(p.get("enabled")),
            "client_id": p.get("client_id", ""),
            "client_secret": "••••••••" if p.get("client_secret") else "",
            "redirect_uri": p.get("redirect_uri", ""),
            "tenant": p.get("tenant", "common") if pid == "microsoft" else "",
            "configured": is_social_provider_configured(pid, cfg),
        }
    return {
        "allow_open_signup": bool(cfg.get("sso_allow_open_signup", False)) and not beta_requests.enabled(),
        "beta_review": beta_requests.enabled(),
        "providers": providers_out,
        "oidc": {
            "oidc_issuer": cfg.get("oidc_issuer", ""),
            "oidc_client_id": cfg.get("oidc_client_id", ""),
            "oidc_client_secret": "••••••••" if cfg.get("oidc_client_secret") else "",
            "oidc_redirect_uri": cfg.get("oidc_redirect_uri", ""),
            "oidc_label": cfg.get("oidc_label", ""),
            "enabled": is_oidc_configured(),
        },
        "active_providers": [p["id"] for p in configured_login_providers(cfg)],
    }


@app.put("/api/admin/sso")
def admin_save_sso(data: MultiSsoConfig, user: User = Depends(get_current_user)):
    """Save multi-provider SSO settings (Google, Microsoft, GitHub, and Custom OIDC)."""
    require_admin(user)
    with edit_system_config() as cfg:
        if not beta_requests.enabled():
            cfg["sso_allow_open_signup"] = bool(data.allow_open_signup)
        stored_providers = dict(cfg.get("sso_providers") or {})
        for pid in SOCIAL_PROVIDERS:
            if pid not in data.providers:
                continue
            incoming = data.providers[pid]
            prev = dict(stored_providers.get(pid) or {})
            secret = prev.get("client_secret", "")
            if incoming.client_secret and not incoming.client_secret.startswith("•"):
                secret = incoming.client_secret.strip()
            elif not incoming.client_secret and not incoming.client_id:
                secret = ""
            entry = {
                "enabled": bool(incoming.enabled),
                "client_id": incoming.client_id.strip(),
                "client_secret": secret,
                "redirect_uri": incoming.redirect_uri.strip(),
            }
            if pid == "microsoft":
                entry["tenant"] = (incoming.tenant or "common").strip() or "common"
            stored_providers[pid] = entry
        cfg["sso_providers"] = stored_providers

        # Custom OIDC (Authentik / Keycloak / Auth0)
        if not any([data.oidc_issuer, data.oidc_client_id, data.oidc_client_secret]):
            for k in ("oidc_issuer", "oidc_client_id", "oidc_client_secret", "oidc_redirect_uri", "oidc_label"):
                cfg.pop(k, None)
        else:
            cfg["oidc_issuer"] = data.oidc_issuer.strip().rstrip("/")
            cfg["oidc_client_id"] = data.oidc_client_id.strip()
            cfg["oidc_redirect_uri"] = data.oidc_redirect_uri.strip()
            cfg["oidc_label"] = data.oidc_label.strip()
            if data.oidc_client_secret and not data.oidc_client_secret.startswith("•"):
                cfg["oidc_client_secret"] = data.oidc_client_secret.strip()
    invalidate_discovery_cache()
    active = configured_login_providers()
    return {"ok": True, "enabled": bool(active), "active_providers": [p["id"] for p in active]}


@app.get("/api/admin/oidc")
def admin_get_oidc(user: User = Depends(get_current_user)):
    require_admin(user)
    cfg = load_system_config()
    return {
        "oidc_issuer": cfg.get("oidc_issuer", ""),
        "oidc_client_id": cfg.get("oidc_client_id", ""),
        "oidc_client_secret": "••••••••" if cfg.get("oidc_client_secret") else "",
        "oidc_redirect_uri": cfg.get("oidc_redirect_uri", ""),
        "enabled": is_oidc_configured(),
    }


@app.put("/api/admin/oidc")
def admin_save_oidc(data: OidcConfig, user: User = Depends(get_current_user)):
    """Enable, change or (with every field blank) remove optional SSO."""
    require_admin(user)
    with edit_system_config() as cfg:
        if not any([data.oidc_issuer, data.oidc_client_id, data.oidc_client_secret, data.oidc_redirect_uri]):
            for k in ("oidc_issuer", "oidc_client_id", "oidc_client_secret", "oidc_redirect_uri"):
                cfg.pop(k, None)
        else:
            cfg["oidc_issuer"] = data.oidc_issuer.strip().rstrip("/")
            cfg["oidc_client_id"] = data.oidc_client_id.strip()
            cfg["oidc_redirect_uri"] = data.oidc_redirect_uri.strip()
            # Keep the stored secret when the masked placeholder is sent back
            if data.oidc_client_secret and not data.oidc_client_secret.startswith("•"):
                cfg["oidc_client_secret"] = data.oidc_client_secret.strip()
    invalidate_discovery_cache()
    return {"ok": True, "enabled": is_oidc_configured()}


# ── Agent endpoints (API key auth — for job-agent automation) ─────────────────

@app.get("/api/agent/ready-queue")
def agent_ready_queue(admin_id: str = agent_scope("executor_read")):
    """
    Returns ready-to-apply jobs for the admin user.
    Requires X-API-Key header. Key is auto-generated and stored in system_config.json.
    """
    if storage.load_config(admin_id).job_search_paused:
        # Paused means paused: the executor gets no work until the search is resumed.
        return {"count": 0, "paused": True, "jobs": []}
    jobs = storage.load_all_jobs(admin_id)
    queue = [enrich_job(j) for j in jobs if j.ready_to_apply]
    queue.sort(key=lambda j: j.get("effective_total") or 0, reverse=True)
    return {"count": len(queue), "paused": False, "jobs": queue}


@app.get("/api/agent/jobs")
def agent_list_jobs(
    status: str | None = None,
    company: str | None = None,
    q: str | None = None,
    lane: str | None = None,
    admin_id: str = agent_scope("executor_read"),
):
    """
    Agent-accessible full job list — X-API-Key auth.

    Unlike /api/agent/ready-queue (which only returns pending, unapplied
    jobs), this returns the entire tracker so agents can look up applied,
    rejected, or otherwise historical jobs by status, company, or free-text
    query against title/company. Mirrors the filtering on /api/jobs.
    """
    jobs = storage.load_all_jobs(admin_id)
    if status:
        jobs = [j for j in jobs if j.status == status]
    if lane:
        jobs = [j for j in jobs if j.market_lane == lane]
    if company:
        needle = company.lower()
        jobs = [j for j in jobs if needle in j.company.lower()]
    if q:
        needle = q.lower()
        jobs = [j for j in jobs if needle in j.title.lower() or needle in j.company.lower()]
    jobs.sort(key=lambda j: j.updated_at, reverse=True)
    return {"count": len(jobs), "jobs": [enrich_job(j) for j in jobs]}


@app.get("/api/agent/profile")
def agent_get_profile(admin_id: str = agent_scope("executor_read")):
    """Agent-accessible profile endpoint — uses X-API-Key auth."""
    config = storage.load_config(admin_id)
    return {
        "name": config.author_name,
        "email": config.author_email or config.smtp_user or config.follow_up_email,
        "phone": config.author_phone,
        "location": config.author_location,
        "address": config.author_address,
        "city": config.author_city,
        "state": config.author_state,
        "zip": config.author_zip,
        "linkedin": config.author_linkedin,
        "website": config.author_website,
        "github": config.author_github,
        "portfolio": config.author_portfolio,
        "work_experience": [w.model_dump() for w in config.work_experience],
        "education": config.education.model_dump(),
        "certifications": config.certifications,
        "languages": [l.model_dump() for l in config.languages],
    }


@app.put("/api/agent/profile")
def agent_update_profile(data: ProfileUpdate, admin_id: str = agent_scope("management")):
    """Agent-accessible profile update — uses X-API-Key auth."""
    config = storage.load_config(admin_id)
    if data.name: config.author_name = data.name
    if data.email: config.author_email = data.email
    if data.phone: config.author_phone = data.phone
    if data.location: config.author_location = data.location
    if data.address is not None: config.author_address = data.address
    if data.city is not None: config.author_city = data.city
    if data.state is not None: config.author_state = data.state
    if data.zip is not None: config.author_zip = data.zip
    if data.linkedin is not None: config.author_linkedin = data.linkedin
    if data.website is not None: config.author_website = data.website
    if data.github is not None: config.author_github = data.github
    if data.portfolio is not None: config.author_portfolio = data.portfolio
    if data.work_experience is not None: config.work_experience = data.work_experience
    if data.education is not None: config.education = data.education
    if data.certifications is not None: config.certifications = data.certifications
    if data.languages is not None: config.languages = data.languages
    storage.save_config(admin_id, config)
    return agent_get_profile(admin_id)


@app.get("/api/agent/writing-samples")
def agent_get_writing_samples(admin_id: str = agent_scope("executor_read")):
    """The user's writing samples (voice/style reference for cover letters and resumes). Empty when the feature is turned off."""
    enabled = writing_samples.is_enabled(admin_id)
    samples = [{**m, "text": writing_samples.get_text(admin_id, m["id"]) or ""} for m in writing_samples.list_samples(admin_id)] if enabled else []
    return {"enabled": enabled, "samples": samples, "prompt_text": writing_samples.prompt_text(admin_id)}


@app.get("/api/agent/key", dependencies=[Depends(require_admin_session)])
def get_agent_key():
    """Return the management API key to an admin session."""
    return {"agent_api_key": get_agent_api_key()}


@app.get("/api/agent/keys/executor", dependencies=[Depends(require_admin_session)])
def view_executor_key():
    """Return the executor key, creating it on first use."""
    return JSONResponse(
        {"executor_api_key": get_executor_api_key()},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/agent/keys/executor", dependencies=[Depends(require_admin_session)])
def rotate_executor_key():
    """Replace the executor key and immediately invalidate the old key."""
    return JSONResponse(
        {"executor_api_key": get_executor_api_key(rotate=True)},
        headers={"Cache-Control": "no-store"},
    )


# ── Job CRUD ──────────────────────────────────────────────────────────────────

def list_jobs(
    status: str | None = None,
    lane: str | None = None,
    min_score: int | None = None,
    has_docs: bool | None = None,
    ready_to_apply: bool | None = None,
    slim: bool = False,
    resume_lane: str | None = None,
    user: User = Depends(get_current_user),
):
    jobs = storage.load_all_jobs(user.id, copy=False)
    if status:
        jobs = [j for j in jobs if j.status == status]
    if lane:
        jobs = [j for j in jobs if j.market_lane == lane]
    if min_score is not None:
        jobs = [j for j in jobs if j.effective_total is not None and j.effective_total >= min_score]
    if has_docs is not None:
        jobs = [j for j in jobs if bool(j.tailored_resume_docx) == has_docs]
    if ready_to_apply is not None:
        jobs = [j for j in jobs if j.ready_to_apply == ready_to_apply]
    # Each row carries its effective resume lane (manual override > scorer > default).
    loaded = lanes.loaded_keys(user.id)
    out = []
    for j in jobs:
        d = enrich_job(j)
        d["resume_lane"] = lanes.resolve(j, user.id, loaded)[0]
        if resume_lane and d["resume_lane"] != resume_lane:
            continue
        out.append(slim_job(d) if slim else d)
    return out


# Rendered-response cache for the list views. Keyed on the filters + a fingerprint
# of the jobs dir + today's date (days_since_applied/follow_up_due are date-derived),
# so it can never serve data older than the newest file write or the current day.
_list_cache: dict[tuple, tuple[str, bytes]] = {}


@app.get("/api/jobs")
def list_jobs_cached(
    request: Request,
    status: str | None = None,
    lane: str | None = None,
    min_score: int | None = None,
    has_docs: bool | None = None,
    ready_to_apply: bool | None = None,
    slim: bool = False,
    resume_lane: str | None = None,
    user: User = Depends(get_current_user),
):
    # loaded resume keys are part of the key: uploading/deleting a resume changes every row's lane
    key = (user.id, status, lane, min_score, has_docs, ready_to_apply, slim, resume_lane,
           tuple(lanes.loaded_keys(user.id)))
    sig = (storage.jobs_signature(user.id), datetime.now().date().isoformat())
    hit = _list_cache.get(key)
    if hit and hit[0] == repr(sig):
        etag, body = f'W/"{hash((key, repr(sig))) & 0xffffffffffff:x}"', hit[1]
    else:
        data = list_jobs(status, lane, min_score, has_docs, ready_to_apply, slim, resume_lane, user)
        body = json.dumps(data, default=str).encode()
        etag = f'W/"{hash((key, repr(sig))) & 0xffffffffffff:x}"'
        _list_cache[key] = (repr(sig), body)
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)


# ── Apply Queue (must be before /{job_id} to avoid route collision) ───────────

@app.get("/api/jobs/archived")
def list_archived_jobs(user: User = Depends(get_current_user)):
    jobs = storage.load_archived_jobs(user.id)
    return [enrich_job(j) for j in jobs]


@app.get("/api/jobs/apply-queue")
def get_apply_queue(user: User = Depends(get_current_user)):
    """Pre-filtered list of jobs that are ready_to_apply, sorted by score desc."""
    jobs = storage.load_all_jobs(user.id)
    queue = [enrich_job(j) for j in jobs if j.ready_to_apply]
    queue.sort(key=lambda j: j.get("effective_total") or 0, reverse=True)
    return {"count": len(queue), "jobs": queue}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str, user: User = Depends(get_current_user)):
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    d = enrich_job(job)
    d.update(_lane_info(job, user.id))
    return d


def _lane_info(job: Job, user_id: str, config=None) -> dict:
    """Effective resume lane for a job, plus what the scorer alone would pick (without a manual override)."""
    config = config or storage.load_config(user_id)
    key, source = lanes.resolve(job, user_id)
    auto, _ = lanes.resolve(job, user_id, use_override=False)
    return {
        "resume_lane": key, "resume_lane_label": lanes.label(config, key) if key else "",
        "resume_lane_source": source, "resume_lane_auto": auto,
    }


@app.get("/api/resume-lanes")
def get_resume_lanes(user: User = Depends(get_current_user)):
    """Each resume lane with its description and how many active jobs resolve to it."""
    config = storage.load_config(user.id)
    loaded = lanes.loaded_keys(user.id)
    counts = {k: 0 for k in lanes.LANE_KEYS}
    unassigned = 0
    for j in storage.load_all_jobs(user.id, copy=False):
        k, _ = lanes.resolve(j, user.id, loaded)
        if k: counts[k] += 1
        else: unassigned += 1
    return {
        "lanes": [{
            "key": k, "label": lanes.label(config, k), "description": lanes.description(config, k),
            "default_description": lanes.DEFAULT_DESCRIPTIONS[k], "loaded": k in loaded,
            "has_original": bool(storage.load_resume_original(user.id, k)), "jobs": counts[k],
            "pay": lanes.pay_target(config, k).model_dump(),
        } for k in lanes.LANE_KEYS],
        "unassigned": unassigned,
    }


@app.put("/api/resume-lanes")
async def put_resume_lanes(request: Request, user: User = Depends(get_current_user)):
    """Save lane descriptions and pay targets:
    {"descriptions": {"director": "...", ...}, "pay": {"director": {"w2_salary_min": 0, ...}, ...}}.
    Blank description resets to the default; all-zero pay fields clear that lane's override."""
    body = await request.json()
    config = storage.load_config(user.id)
    descriptions = dict(config.resume_lane_descriptions or {})
    for k, text in (body.get("descriptions") or {}).items():
        if k not in lanes.LANE_KEYS:
            raise HTTPException(400, f"Unknown lane '{k}'")
        text = str(text or "").strip()[:500]
        if text and text != lanes.DEFAULT_DESCRIPTIONS[k]:
            descriptions[k] = text
        else:
            descriptions.pop(k, None)
    config.resume_lane_descriptions = descriptions

    lane_pay = dict(config.resume_lane_pay or {})
    for k, p in (body.get("pay") or {}).items():
        if k not in lanes.LANE_KEYS:
            raise HTTPException(400, f"Unknown lane '{k}'")
        p = p or {}
        pt = LanePayTarget(
            w2_salary_min=max(0, int(p.get("w2_salary_min") or 0)),
            w2_salary_max=max(0, int(p.get("w2_salary_max") or 0)),
            contract_hourly_min=max(0, int(p.get("contract_hourly_min") or 0)),
            contract_hourly_max=max(0, int(p.get("contract_hourly_max") or 0)),
        )
        if pt.w2_salary_max or pt.contract_hourly_max:
            lane_pay[k] = pt
        else:
            lane_pay.pop(k, None)
    config.resume_lane_pay = lane_pay

    storage.save_config(user.id, config)
    return {"ok": True}


@app.post("/api/jobs")
def create_job(data: JobCreate, user: User = Depends(get_current_user)):
    job = Job(
        raw_jd=data.raw_jd, title=data.title, company=data.company,
        url=data.url, source=data.source, pay_range=data.pay_range,
        notes=data.notes, intake_source=IntakeSource.MANUAL_PASTE,
    )
    return _save_intake_job(user.id, job)


def _save_intake_job(user_id: str, job: Job) -> dict:
    existing = storage.insert_or_existing(user_id, job)
    if not existing:
        return enrich_job(job)
    d = enrich_job(existing)
    d["duplicate"] = True
    return d


def _build_intake_job(source: str, parsed: dict, *, title: str = "", company: str = "", url: str = "") -> Job:
    return Job(
        raw_jd=parsed["raw_jd"], title=title or parsed.get("title", ""),
        company=company or parsed.get("company", ""), url=url or parsed.get("url", ""),
        source=parsed.get("source", source), pay_range=parsed.get("pay_range", ""),
        intake_source=IntakeSource._value2member_map_.get(source, IntakeSource.MANUAL_PASTE),
    )


def _extract_intake_metadata(job: Job, user_id: str, *, initialize_config: bool = True) -> None:
    try:
        meta = scoring.extract_job_metadata(job.raw_jd, user_id, initialize_config=initialize_config)
        if meta:
            if not job.title and meta.get("title"):
                job.title = meta["title"]
            if not job.company and meta.get("company"):
                job.company = meta["company"]
            if not job.pay_range and meta.get("pay_range"):
                job.pay_range = meta["pay_range"]
            if meta.get("is_contract"):
                job.market_lane = MarketLane.CONTRACT
    except Exception:
        pass


@app.post("/api/intake")
def intake_job(
    source: str = "manual_paste",
    raw_input: str = "",
    user: User = Depends(get_current_user),
):
    if not raw_input.strip():
        raise HTTPException(400, "No input provided")
    job = _build_intake_job(source, process_intake(source, raw_input, user_id=user.id))
    _extract_intake_metadata(job, user.id)
    return _save_intake_job(user.id, job)


class AgentIntake(BaseModel):
    source: str = "manual_paste"
    url: str | None = None
    raw_input: str | None = None
    title: str = ""
    company: str = ""
    apply_url: str | None = None
    requisition_id: str | None = None
    origin: str = ""


_agent_intake_lock = threading.Lock()


def _agent_intake_duplicate(user_id: str, index: list[dict], job: Job) -> dict | None:
    match = storage.find_in_dedup_index(
        index, job.title, job.company, job.url,
        intake_fingerprint=job.intake_fingerprint, require_complete_title=True,
        ats_url=job.ats_url, requisition_id=job.requisition_id,
    )
    existing = storage.load_job(user_id, match["id"]) if match else None
    if existing:
        return {
            "created": False, "id": existing.id, "reason": "duplicate",
            "status": existing.status, "review_status": existing.review_status,
        }
    return None


@app.post("/api/agent/intake")
def agent_intake(data: AgentIntake, admin_id: str = agent_scope("management")):
    url = storage.sanitize_unicode(data.url or "").strip()
    raw_input = storage.sanitize_unicode(data.raw_input or "").strip()
    if not url and not raw_input:
        raise HTTPException(400, "No URL or job description provided")
    title = storage.sanitize_unicode(data.title).strip()
    company = storage.sanitize_unicode(data.company).strip()
    requisition_id = (data.requisition_id or "").strip()
    identity = json.dumps([data.source, url, title, company, requisition_id, raw_input])
    fingerprint = sha256(identity.encode("utf-8")).hexdigest()

    with _agent_intake_lock:
        index = storage.load_intake_dedup_index(admin_id)
        candidate = Job(title=title, company=company, url=url, intake_fingerprint=fingerprint,
                        requisition_id=requisition_id, ats_url=(data.apply_url or "").strip())
        duplicate = _agent_intake_duplicate(admin_id, index, candidate)
        if duplicate:
            return duplicate

        # The URL handler expects a URL. A supplied JD should be parsed as text.
        handler = "manual_paste" if data.source == "url_scrape" and raw_input else data.source
        parsed = process_intake(handler, raw_input or (url if handler == "url_scrape" else ""), user_id=admin_id)
        job = _build_intake_job(data.source, parsed, title=title, company=company, url=url)
        job.source = data.source
        job.ats_url = (data.apply_url or "").strip()
        job.requisition_id = requisition_id
        job.intake_fingerprint = fingerprint

        duplicate = _agent_intake_duplicate(admin_id, index, job)
        if duplicate:
            return duplicate
        if job.raw_jd:
            _extract_intake_metadata(job, admin_id, initialize_config=False)
        job.agent_log.append(AgentEvent(
            event_type=AgentEventType.INTAKE, success=True,
            notes=f"intake via agent api ({data.origin})",
        ))
        existing = storage.insert_or_existing(admin_id, job)
        if existing:
            return {"created": False, "id": existing.id, "reason": "duplicate",
                    "status": existing.status, "review_status": existing.review_status}
        return {"created": True, "id": job.id}


@app.post("/api/intake/linkedin-bulk")
def intake_linkedin_bulk(
    capture: linkedin_intake.LinkedInCapture,
    user: User = Depends(get_current_user),
):
    try:
        return linkedin_intake.process_linkedin_capture(capture, user.id)
    except Exception as e:
        raise HTTPException(500, f"LinkedIn intake failed: {str(e)}")


@app.post("/api/search")
def search_jobs(
    req: jobspy_search.JobSearchRequest,
    user: User = Depends(get_current_user),
):
    require_search_active(user.id)
    try:
        result = jobspy_search.run_search(req, user.id)
        return result.model_dump()
    except Exception as e:
        raise HTTPException(500, f"Search failed: {str(e)}")


@app.post("/api/search/start")
def search_start(req: jobspy_search.JobSearchRequest, user: User = Depends(get_current_user)):
    """Start a board search in the background (poll /api/search/status/{id}; stop with /api/search/cancel)."""
    require_search_active(user.id)
    import search_tasks
    try:
        return {"task_id": search_tasks.start(req, user.id, jobspy_search.run_search)}
    except search_tasks.TooManySearches as e:
        raise HTTPException(429, str(e))


@app.get("/api/search/status/{task_id}")
def search_status(task_id: str, user: User = Depends(get_current_user)):
    import search_tasks
    st = search_tasks.status(task_id, user.id)
    if st is None:
        raise HTTPException(404, "Unknown or expired search")
    return st


@app.post("/api/search/cancel")
def search_cancel(body: dict | None = None, user: User = Depends(get_current_user)):
    import search_tasks
    ids = (body or {}).get("task_ids") or None
    return {"cancelled": search_tasks.cancel(user.id, ids)}


# ── Batch scoring (before /{job_id} routes) ───────────────────────────────────

# ── Background scoring state ───────────────────────────────────────────────────

_score_task: dict = {
    "running": False,
    "user_id": None,
    "total": 0,
    "done": 0,
    "scored": 0,
    "errors": 0,
    "current": "",
    "error_msgs": [],
    "started_at": None,
    "finished_at": None,
}


@ai_router.batch_mode()
def _run_score_all(user_id: str):
    import logging
    log = logging.getLogger(__name__)
    jobs = storage.load_all_jobs(user_id)
    to_score = [
        j for j in jobs
        if not j.inbox_import_key and j.raw_jd.strip() and len(j.raw_jd) >= 200
        and (j.status == JobStatus.NEW or (j.score is not None and j.score.total == 0))
    ]
    _score_task.update(running=True, user_id=user_id, total=len(to_score),
                       done=0, scored=0, errors=0, current="", error_msgs=[],
                       started_at=datetime.now(timezone.utc).isoformat(), finished_at=None)
    for job in to_score:
        if not _score_task["running"]:
            break
        _score_task["current"] = f"{job.company}: {job.title}"
        try:
            score_result = scoring.score_job(job, user_id)
            job.set_model_score(score_result)
            job.update_status(JobStatus.SCORED)
            if score_result.recommended_lane:
                job.market_lane = score_result.recommended_lane
            storage.save_job(user_id, job)
            _score_task["scored"] += 1
        except quotas.QuotaExceededError as e:
            log.info(f"score_all: stopped on daily quota for {user_id}: {e}")
            _score_task["errors"] += 1
            _score_task["error_msgs"].append(str(e))
            break
        except Exception as e:
            log.error(f"score_all: failed {job.id} ({job.company}): {e}")
            _score_task["errors"] += 1
            _score_task["error_msgs"].append(f"{job.company}: {e}")
        _score_task["done"] += 1
    _score_task.update(running=False, current="", finished_at=datetime.now(timezone.utc).isoformat())


@app.post("/api/jobs/score-all")
async def score_all_jobs(user: User = Depends(get_current_user)):
    """Kick off background scoring of all new/unscored jobs."""
    require_search_active(user.id)
    if _score_task["running"]:
        raise HTTPException(409, "Scoring already in progress")
    asyncio.get_event_loop().run_in_executor(None, _run_score_all, user.id)
    return {"started": True}


@app.post("/api/jobs/score-all/cancel")
async def cancel_score_all(user: User = Depends(get_current_user)):
    _score_task["running"] = False
    return {"cancelled": True}


@app.get("/api/jobs/score-all/status")
async def score_all_status(user: User = Depends(get_current_user)):
    return dict(_score_task)


_cleanup_task: dict = {
    "running": False,
    "user_id": None,
    "total": 0,
    "done": 0,
    "fixed": 0,
    "unresolved": 0,
    "current": "",
    "errors": 0,
    "error_msgs": [],
    "started_at": None,
    "finished_at": None,
}


def _run_cleanup_jds(user_id: str):
    import logging
    log = logging.getLogger(__name__)
    candidates = jd_cleanup.find_junk_jobs(user_id)
    _cleanup_task.update(running=True, user_id=user_id, total=len(candidates),
                         done=0, fixed=0, unresolved=0, current="", errors=0,
                         error_msgs=[], started_at=datetime.now(timezone.utc).isoformat(), finished_at=None)
    for job in candidates:
        if not _cleanup_task["running"]:
            break
        _cleanup_task["current"] = f"{job.company}: {job.title}"
        try:
            if jd_cleanup.rescrape_job(job, user_id=user_id):
                storage.save_job(user_id, job)
                _cleanup_task["fixed"] += 1
            else:
                _cleanup_task["unresolved"] += 1
        except Exception as e:
            log.warning(f"cleanup_jds: failed {job.id} ({job.company}): {e}")
            _cleanup_task["unresolved"] += 1
            _cleanup_task["errors"] += 1
            _cleanup_task["error_msgs"].append(f"{job.company}: {e}")
        _cleanup_task["done"] += 1
    _cleanup_task.update(running=False, current="", finished_at=datetime.now(timezone.utc).isoformat())


@app.post("/api/jobs/cleanup-junk-jds")
async def cleanup_junk_jds(user: User = Depends(get_current_user)):
    """Kick off background re-scrape of jobs with broken raw_jd (login walls, dead postings, stubs)."""
    if _cleanup_task["running"]:
        raise HTTPException(409, "Cleanup already in progress")
    asyncio.get_event_loop().run_in_executor(None, _run_cleanup_jds, user.id)
    return {"started": True}


@app.post("/api/jobs/cleanup-junk-jds/cancel")
async def cancel_cleanup_junk_jds(user: User = Depends(get_current_user)):
    _cleanup_task["running"] = False
    return {"cancelled": True}


@app.get("/api/jobs/cleanup-junk-jds/status")
async def cleanup_junk_jds_status(user: User = Depends(get_current_user)):
    return dict(_cleanup_task)


@app.post("/api/jobs/apply-deal-breakers")
async def apply_deal_breakers(user: User = Depends(get_current_user)):
    """Re-apply deal breaker overrides to all scored jobs without re-calling the LLM."""
    config = storage.load_config(user.id)
    jobs = storage.load_all_jobs(user.id)
    fixed = []
    for job in jobs:
        if not job.score:
            continue
        old_total = job.score.total
        old_lane = job.score.recommended_lane
        scoring._apply_deal_breaker_override(job.score, job.raw_jd, config.deal_breakers)
        if job.score.total != old_total or job.score.recommended_lane != old_lane:
            job.score.total = job.score.skills_match + job.score.scope_impact + job.score.pay_alignment
            if job.score.recommended_lane.value == "ignore":
                job.market_lane = MarketLane.IGNORE
            storage.save_job(user.id, job)
            fixed.append({"id": job.id, "company": job.company, "title": job.title,
                          "old_score": old_total, "new_score": job.score.total})
    return {"fixed": len(fixed), "jobs": fixed}


@app.post("/api/jobs/score-batch")
async def score_batch(request: Request, user: User = Depends(get_current_user)):
    require_search_active(user.id)
    body = await request.json()
    job_ids = body if isinstance(body, list) else body.get("job_ids", [])
    op_id = activity.start("batch-score", detail=f"{len(job_ids)} job(s) selected")
    results = []
    for jid in job_ids:
        job = storage.load_job(user.id, jid)
        if not job or not job.raw_jd.strip() or len(job.raw_jd) < 200:
            results.append({"id": jid, "status": "skipped", "reason": "no description"})
            continue
        try:
            score_result = scoring.score_job(job, user.id)
            job.set_model_score(score_result)
            job.update_status(JobStatus.SCORED)
            if score_result.recommended_lane:
                job.market_lane = score_result.recommended_lane
            storage.save_job(user.id, job)
            results.append({"id": jid, "status": "scored", "total": score_result.total})
        except quotas.QuotaExceededError as e:
            results.append({"id": jid, "status": "error", "error": str(e)})
            break
        except Exception as e:
            results.append({"id": jid, "status": "error", "error": str(e)})
    scored_n = sum(1 for r in results if r["status"] == "scored")
    activity.finish(op_id, status="done", detail=f"{scored_n}/{len(job_ids)} scored")
    return {"results": results}


# ── Batch apply (before /{job_id} routes) ─────────────────────────────────────

@app.post("/api/jobs/apply-batch")
async def apply_batch(
    request: Request,
    user: User = Depends(get_current_user),
):
    """Mark multiple jobs as applied in one call."""
    body = await request.json()
    job_ids = body.get("job_ids", [])
    applied_at = body.get("applied_at", "")

    if not isinstance(job_ids, list):
        raise HTTPException(400, "job_ids must be a list")

    results = []
    for jid in job_ids:
        job = storage.load_job(user.id, jid)
        if not job:
            results.append({"id": jid, "status": "not_found"})
            continue
        job.update_status(JobStatus.APPLIED, applied_date=applied_at)
        storage.save_job(user.id, job)
        results.append({"id": jid, "status": "applied", "company": job.company, "title": job.title})
    return {"results": results}


@app.post("/api/jobs/send-scored-digest")
def send_scored_digest(admin_id: str = agent_scope("management")):
    """Email a digest of pending-review jobs scored at or above the threshold."""
    config = storage.load_config(admin_id)
    if not config.smtp_user or not config.smtp_password:
        raise HTTPException(400, "SMTP not configured")

    jobs = storage.load_all_jobs(admin_id)
    threshold = config.auto_generate_threshold or 7
    eligible = [
        j for j in jobs
        if j.effective_total is not None and j.effective_total >= threshold
        and j.review_status == ReviewStatus.PENDING
        and j.status not in (JobStatus.APPLIED, JobStatus.REJECTED, JobStatus.PASSED)
    ]
    eligible.sort(key=lambda j: j.effective_total, reverse=True)

    if not eligible:
        return {"sent": False, "reason": "No pending high-score jobs", "count": 0}

    JSHQ_URL = "http://jobsearch.lightbulbfan.duckdns.org"

    # ── Plain-text fallback ───────────────────────────────────────────────────
    lines = [f"Job Search HQ: {len(eligible)} job(s) scored >={threshold} awaiting review", ""]
    for j in eligible:
        score_str = f"{j.effective_total}/10" if j.effective_total is not None else "?"
        pay = j.pay_range if j.pay_range and "nan" not in j.pay_range.lower() else ""
        lines.append(f"[{score_str}] {j.title} @ {j.company}")
        if pay:
            lines.append(f"  Pay: {pay}")
        if j.score and j.score.raw_analysis:
            lines.append(f"  Why: {j.score.raw_analysis[:200]}")
        lines.append(f"  Open: {JSHQ_URL}")
        lines.append("")
    lines.append(f"Review all: {JSHQ_URL}")
    plain_body = "\n".join(lines)

    # ── HTML body ─────────────────────────────────────────────────────────────
    def score_color(total):
        if total >= 9: return "#34d399"   # green
        if total >= 8: return "#4f8ff7"   # accent blue
        if total >= 7: return "#fbbf24"   # yellow
        return "#8b8fa3"

    cards_html = []
    for j in eligible:
        total = j.effective_total if j.effective_total is not None else 0
        pay = j.pay_range if j.pay_range and "nan" not in j.pay_range.lower() else ""
        analysis = (j.score.raw_analysis[:280] + "...") if j.score and j.score.raw_analysis else ""
        sc = score_color(total)
        approve_token = sign_digest_action(admin_id, j.id, "approve")
        reject_token = sign_digest_action(admin_id, j.id, "reject")
        approve_url = f"{JSHQ_URL}/api/digest-action?token={approve_token}"
        reject_url = f"{JSHQ_URL}/api/digest-action?token={reject_token}"
        cards_html.append(f"""
        <div style="background:#1a1d27;border:1px solid #2e3347;border-radius:8px;padding:16px 20px;margin-bottom:12px;">
          <div style="display:flex;align-items:center;gap:12px;margin-bottom:8px;">
            <span style="background:{sc};color:#0f1117;font-weight:700;font-size:15px;border-radius:6px;padding:2px 10px;white-space:nowrap;">{total}/10</span>
            <span style="color:#e1e4ed;font-size:16px;font-weight:600;">{j.title}</span>
          </div>
          <div style="color:#8b8fa3;font-size:13px;margin-bottom:6px;">{j.company}</div>
          {"<div style='color:#4f8ff7;font-size:13px;margin-bottom:6px;'>💰 " + pay + "</div>" if pay else ""}
          {"<div style='color:#c4c8d8;font-size:13px;line-height:1.5;margin-bottom:10px;'>" + analysis + "</div>" if analysis else ""}
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <a href="{approve_url}" style="display:inline-block;background:rgba(52,211,153,.15);color:#34d399;border:1px solid rgba(52,211,153,.3);border-radius:6px;padding:5px 14px;font-size:12px;font-weight:600;text-decoration:none;">✅ Approve</a>
            <a href="{reject_url}" style="display:inline-block;background:rgba(248,113,113,.15);color:#f87171;border:1px solid rgba(248,113,113,.3);border-radius:6px;padding:5px 14px;font-size:12px;font-weight:600;text-decoration:none;">✖ Pass</a>
            <a href="{JSHQ_URL}" style="display:inline-block;background:rgba(79,143,247,.15);color:#4f8ff7;border:1px solid rgba(79,143,247,.3);border-radius:6px;padding:5px 14px;font-size:12px;text-decoration:none;">Open in JSHQ →</a>
          </div>
        </div>""")

    html_body = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#0f1117;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
  <div style="max-width:680px;margin:0 auto;padding:24px 16px;">

    <div style="display:flex;align-items:center;gap:10px;margin-bottom:24px;">
      <span style="color:#4f8ff7;font-size:22px;font-weight:700;">JOB SEARCH HQ</span>
    </div>

    <div style="background:#1a1d27;border:1px solid #2e3347;border-radius:10px;padding:20px;margin-bottom:20px;">
      <div style="color:#e1e4ed;font-size:18px;font-weight:600;margin-bottom:4px;">
        {len(eligible)} job{'s' if len(eligible) != 1 else ''} ready for review
      </div>
      <div style="color:#8b8fa3;font-size:13px;">Scored &ge;{threshold}/10 &middot; Pending your go/no-go</div>
    </div>

    {"".join(cards_html)}

    <div style="text-align:center;margin-top:24px;">
      <a href="{JSHQ_URL}" style="display:inline-block;background:#4f8ff7;color:#fff;border-radius:8px;padding:12px 32px;font-size:15px;font-weight:600;text-decoration:none;">Open Job Search HQ</a>
    </div>

    <div style="color:#4a4f68;font-size:11px;text-align:center;margin-top:20px;">
      Sent by your homelab automation &middot; Job Search HQ
    </div>
  </div>
</body>
</html>"""

    to_addr = config.follow_up_email or config.smtp_user
    email_service.send_email(
        config=config,
        to=to_addr,
        subject=f"JSHQ: {len(eligible)} job(s) ready for review",
        body=plain_body,
        html_body=html_body if config.email_html else "",
    )
    return {"sent": True, "count": len(eligible), "to": to_addr}


# ── Digest one-click actions ───────────────────────────────────────────────────
# GET renders a confirmation page rather than mutating state directly — email
# security scanners (Outlook Safe Links, corporate gateways, etc.) often prefetch
# GET links in emails, which would otherwise silently approve/reject jobs the
# user never actually looked at. The real state change only happens on POST,
# which a link-prefetcher won't trigger.

_DIGEST_PAGE_STYLE = "margin:0;padding:40px 16px;background:#0f1117;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:#e1e4ed;text-align:center;"
_DIGEST_CARD_STYLE = "max-width:420px;margin:0 auto;background:#1a1d27;border:1px solid #2e3347;border-radius:10px;padding:28px;"


@app.get("/api/digest-action", response_class=HTMLResponse)
def digest_action_confirm(token: str):
    decoded = verify_digest_action(token)
    if not decoded:
        return HTMLResponse(
            f'<body style="{_DIGEST_PAGE_STYLE}"><div style="{_DIGEST_CARD_STYLE}">'
            f'<div style="font-size:16px;font-weight:600;">Link expired or invalid</div>'
            f'<div style="font-size:13px;color:#8b8fa3;margin-top:8px;">Open Job Search HQ directly to review this job.</div>'
            f'</div></body>',
            status_code=400,
        )
    job = storage.load_job(decoded["user_id"], decoded["job_id"])
    if not job:
        return HTMLResponse(f'<body style="{_DIGEST_PAGE_STYLE}"><div style="{_DIGEST_CARD_STYLE}">Job not found</div></body>', status_code=404)

    is_approve = decoded["action"] == "approve"
    action_label = "Approve" if is_approve else "Pass on"
    btn_color = "#34d399" if is_approve else "#f87171"
    return HTMLResponse(f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="{_DIGEST_PAGE_STYLE}">
  <div style="{_DIGEST_CARD_STYLE}">
    <div style="font-size:13px;color:#8b8fa3;margin-bottom:8px;">{job.effective_total if job.effective_total is not None else '?'}/10</div>
    <div style="font-size:18px;font-weight:600;margin-bottom:4px;">{job.title}</div>
    <div style="font-size:14px;color:#8b8fa3;margin-bottom:24px;">{job.company}</div>
    <form method="post" action="/api/digest-action?token={token}">
      <button type="submit" style="background:{btn_color};color:#0f1117;border:none;border-radius:8px;padding:12px 32px;font-size:15px;font-weight:700;cursor:pointer;">
        Confirm: {action_label}
      </button>
    </form>
  </div>
</body></html>""")


@app.post("/api/digest-action", response_class=HTMLResponse)
def digest_action_submit(token: str):
    decoded = verify_digest_action(token)
    if not decoded:
        return HTMLResponse(
            f'<body style="{_DIGEST_PAGE_STYLE}"><div style="{_DIGEST_CARD_STYLE}">Link expired or invalid</div></body>',
            status_code=400,
        )
    job = storage.load_job(decoded["user_id"], decoded["job_id"])
    if not job:
        return HTMLResponse(f'<body style="{_DIGEST_PAGE_STYLE}"><div style="{_DIGEST_CARD_STYLE}">Job not found</div></body>', status_code=404)

    is_approve = decoded["action"] == "approve"
    review_status = ReviewStatus.APPROVED if is_approve else ReviewStatus.REJECTED
    job.set_review(review_status, "digest-link")
    job.updated_at = datetime.now(timezone.utc).isoformat()
    storage.save_job(decoded["user_id"], job)

    verb = "Approved" if is_approve else "Passed on"
    icon = "✅" if is_approve else "✖"
    return HTMLResponse(f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="{_DIGEST_PAGE_STYLE}">
  <div style="{_DIGEST_CARD_STYLE}">
    <div style="font-size:32px;margin-bottom:12px;">{icon}</div>
    <div style="font-size:18px;font-weight:600;">{verb}: {job.title}</div>
    <div style="font-size:14px;color:#8b8fa3;">{job.company}</div>
  </div>
</body></html>""")


@app.patch("/api/jobs/{job_id}")
def update_job(job_id: str, data: JobUpdate, user: User = Depends(get_current_user)):
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if data.title is not None: job.title = data.title
    if data.company is not None: job.company = data.company
    if data.url is not None: job.url = data.url
    if data.pay_range is not None: job.pay_range = data.pay_range
    if data.market_lane is not None: job.market_lane = data.market_lane
    if data.resume_lane_override is not None:
        if data.resume_lane_override not in ("", *lanes.LANE_KEYS):
            raise HTTPException(400, "resume_lane_override must be blank or one of: " + ", ".join(lanes.LANE_KEYS))
        job.resume_lane_override = data.resume_lane_override
    if data.notes is not None: job.notes = data.notes
    if data.review_status is not None and job.set_review(data.review_status, "human-session"):
        job.agent_log.append(AgentEvent(
            event_type=AgentEventType.RESOLVE, success=True,
            notes=f"review status set to {data.review_status.value} in the UI"))
    if data.status is not None:
        job.update_status(data.status, applied_date=data.applied_at or "")
    elif data.applied_at is not None:
        job.applied_at = data.applied_at
        if not job.follow_up.due_at:
            try:
                dt = datetime.fromisoformat(data.applied_at)
                job.follow_up.due_at = (dt + timedelta(days=14)).isoformat()
            except ValueError:
                pass
    if data.gut_interest is not None and job.score:
        job.score.gut_interest = data.gut_interest
        job.score.total = (
            job.score.skills_match + job.score.scope_impact
            + job.score.pay_alignment + job.score.gut_interest
        )
    job.updated_at = datetime.now(timezone.utc).isoformat()
    storage.save_job(user.id, job)
    return enrich_job(job)


class ScoreOverrideRequest(BaseModel):
    total: int
    note: str = ""


@app.put("/api/jobs/{job_id}/score-override")
def put_score_override(job_id: str, data: ScoreOverrideRequest, user: User = Depends(get_current_user)):
    """The user's own score for a job. The model's score and every earlier score stay in the history."""
    if not 0 <= data.total <= 10:
        raise HTTPException(400, "Score must be a whole number from 0 to 10.")
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    job.set_user_score(data.total, data.note.strip()[:500])
    job.updated_at = datetime.now(timezone.utc).isoformat()
    storage.save_job(user.id, job)
    d = enrich_job(job)
    d.update(_lane_info(job, user.id))
    return d


@app.delete("/api/jobs/{job_id}/score-override")
def delete_score_override(job_id: str, user: User = Depends(get_current_user)):
    """Go back to the AI score (the override is recorded in the history)."""
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    job.clear_user_score()
    job.updated_at = datetime.now(timezone.utc).isoformat()
    storage.save_job(user.id, job)
    d = enrich_job(job)
    d.update(_lane_info(job, user.id))
    return d


@app.get("/api/intake/debug-url")
def debug_url_intake(url: str, user: User = Depends(get_current_user)):
    """Show what the server/container can extract from a job URL."""
    if not url.strip():
        raise HTTPException(400, "No URL provided")
    try:
        gd_cookie = storage.load_config(user.id).glassdoor_cookie
        job, attempts = company_site_search._fetch_best_job_page_with_diagnostics(
            url,
            company_site_search._company_from_host(url),
            glassdoor_cookie=gd_cookie,
        )
        return {
            "url": url,
            "selected": {
                "title": job.title,
                "company": job.company,
                "location": job.location,
                "pay_range": job.pay_range,
                "raw_jd_length": len(job.raw_jd),
                "has_real_job_description": company_site_search._has_real_job_description(job.raw_jd),
                "extraction_method": job.extraction_method,
                "preview": job.raw_jd[:800],
            },
            "attempts": [a.__dict__ for a in attempts],
        }
    except Exception as e:
        raise HTTPException(500, f"Debug scrape failed: {str(e)}")


@app.post("/api/jobs/{job_id}/refresh-from-url")
def refresh_job_from_url(job_id: str, user: User = Depends(get_current_user)):
    """Re-scrape a saved job URL and replace stale placeholder JD text."""
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if not job.url.strip():
        raise HTTPException(400, "Job has no URL to refresh")

    parsed = process_intake("url_scrape", job.url, user_id=user.id)
    raw_jd = parsed.get("raw_jd", "").strip()
    if not raw_jd or raw_jd.startswith("(Failed to scrape URL:"):
        raise HTTPException(502, raw_jd or "URL refresh returned no job description")

    job.raw_jd = raw_jd
    if parsed.get("title"):
        job.title = parsed["title"]
    if parsed.get("company"):
        job.company = parsed["company"]
    if parsed.get("pay_range"):
        job.pay_range = parsed["pay_range"]
    if parsed.get("url"):
        job.url = parsed["url"]
    job.source = parsed.get("source", job.source) or job.source
    job.updated_at = datetime.now(timezone.utc).isoformat()
    storage.save_job(user.id, job)
    return enrich_job(job)


class PasteJDRequest(BaseModel):
    raw_jd: str


@app.post("/api/jobs/{job_id}/paste-jd")
def paste_job_description(job_id: str, data: PasteJDRequest, user: User = Depends(get_current_user)):
    """Replace a job's JD text with one pasted by hand, for when scraping/refresh
    came back blank, boilerplate, or otherwise unusable."""
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    raw_jd = storage.sanitize_unicode(data.raw_jd).strip()
    if not raw_jd:
        raise HTTPException(400, "No job description text provided")

    job.raw_jd = raw_jd
    job.description_kind = "full"
    job.intake_source = IntakeSource.MANUAL_PASTE
    _extract_intake_metadata(job, user.id, initialize_config=False)
    job.updated_at = datetime.now(timezone.utc).isoformat()
    storage.save_job(user.id, job)
    return enrich_job(job)


@app.post("/api/jobs/{job_id}/check-posting")
def check_posting(job_id: str, user: User = Depends(get_current_user)):
    """Re-check whether this job's posting is still open."""
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if not job.url.strip():
        raise HTTPException(400, "Job has no URL to check")
    gd_cookie = storage.load_config(user.id).glassdoor_cookie
    job_liveness.check_job(job, glassdoor_cookie=gd_cookie)
    storage.save_job(user.id, job)
    return enrich_job(job)


class PostingStatusUpdate(BaseModel):
    status: str   # "closed" | "open"


@app.post("/api/jobs/{job_id}/posting-status")
def set_posting_status(job_id: str, data: PostingStatusUpdate, user: User = Depends(get_current_user)):
    """Mark a posting closed (or open again) by hand, e.g. when the page says it isn't accepting applications."""
    if data.status not in ("closed", "open"):
        raise HTTPException(400, "status must be 'closed' or 'open'")
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    now = datetime.now(timezone.utc).isoformat()
    if data.status == "closed" and job.posting_status != "closed":
        job.posting_closed_at = now
    job.posting_status = data.status
    job.posting_reason = f"{job_liveness.MANUAL_REASON} (marked {data.status} in the UI)"
    job.posting_checked_at = now
    job.agent_log.append(AgentEvent(event_type=AgentEventType.RESOLVE, success=True,
                                    notes=f"posting marked {data.status} in the UI"))
    storage.save_job(user.id, job)
    return enrich_job(job)


@app.post("/api/inbox/scan-rejections")
def scan_inbox_rejections(dry_run: bool = False, days: int = rejection_intake.DEFAULT_LOOKBACK_DAYS,
                          user: User = Depends(get_current_user)):
    """Scan the Gmail inbox for rejection emails and mark matching applied jobs rejected (dry_run: report only)."""
    res = rejection_intake.run(user.id, lookback_days=max(1, min(days, 90)), dry_run=dry_run, notify=not dry_run)
    if res.get("error"):
        raise HTTPException(400, res["error"])
    return res


@app.post("/api/jobs/check-postings")
def check_postings_now(user: User = Depends(get_current_user)):
    """Kick off a background open/closed pass over due tracker jobs."""
    if job_liveness.run_status(user.id).get("running"):
        return job_liveness.run_status(user.id)
    limit = storage.load_config(user.id).posting_check_batch
    threading.Thread(target=job_liveness.run_pass, args=(user.id, limit), daemon=True).start()
    return {"running": True, "started": True}


@app.get("/api/jobs/check-postings/status")
def check_postings_status(user: User = Depends(get_current_user)):
    return job_liveness.run_status(user.id)


@app.delete("/api/jobs/{job_id}")
def remove_job(job_id: str, user: User = Depends(get_current_user)):
    if not storage.delete_job(user.id, job_id):
        raise HTTPException(404, "Job not found")
    return {"ok": True}


# ── Archive ───────────────────────────────────────────────────────────────────
# Stale jobs (old + rejected/passed/low-scoring) move out of the active jobs/
# dir so the tracker/dashboard stop paying to load them on every request. They
# stay on disk under jobs_archive/ and keep a dedup fingerprint, so scrapers
# never re-import something already looked at and passed on.

@app.post("/api/jobs/{job_id}/archive")
def archive_one_job(job_id: str, user: User = Depends(get_current_user)):
    if not storage.archive_job(user.id, job_id):
        raise HTTPException(404, "Job not found")
    return {"ok": True}


@app.post("/api/jobs/{job_id}/unarchive")
def unarchive_one_job(job_id: str, user: User = Depends(get_current_user)):
    if not storage.unarchive_job(user.id, job_id):
        raise HTTPException(404, "Archived job not found")
    return {"ok": True}


@app.post("/api/archive/run")
def run_archive_now(
    max_age_days: int = archiving.DEFAULT_MAX_AGE_DAYS,
    min_score: int | None = None,
    user: User = Depends(get_current_user),
):
    return archiving.run_archive_pass(user.id, max_age_days=max_age_days, min_score=min_score)


# ── Scoring ───────────────────────────────────────────────────────────────────

@app.post("/api/jobs/{job_id}/score")
def score_job(job_id: str, user: User = Depends(get_current_user)):
    require_search_active(user.id)
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if not job.raw_jd.strip():
        raise HTTPException(400, "No JD text to score")
    try:
        result = scoring.score_job(job, user.id)
        job.set_model_score(result)
        job.update_status(JobStatus.SCORED)
        if result.recommended_lane:
            job.market_lane = result.recommended_lane
        storage.save_job(user.id, job)
        enriched = enrich_job(job)
        enriched["scored_with"] = ai_router.get_last_model("fast")
        return enriched
    except quotas.QuotaExceededError as e:
        raise HTTPException(429, str(e))
    except Exception as e:
        raise HTTPException(500, f"Scoring failed: {str(e)}")


# ── Resume Generation ─────────────────────────────────────────────────────────

@app.post("/api/jobs/{job_id}/tailored-resume")
def generate_tailored_resume(job_id: str, user: User = Depends(get_current_user)):
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if not job.score:
        raise HTTPException(400, "Job must be scored first")
    op_id = activity.start("resume-generated", job_id=job_id, detail=f"{job.company}: {job.title}")
    try:
        resume_text = scoring.generate_tailored_resume(job, user.id)
        job.tailored_resume = resume_text
        docx_path = docx_builder.generate_resume_docx(
            resume_text, job.id, user.id, job.company, job.title
        )
        job.tailored_resume_docx = docx_path
        job.updated_at = datetime.now(timezone.utc).isoformat()
        storage.save_job(user.id, job)
        activity.finish(op_id, status="done")
        return {
            "tailored_resume": resume_text,
            "docx_path": docx_path,
            "docx_filename": Path(docx_path).name,
        }
    except quotas.QuotaExceededError as e:
        activity.finish(op_id, status="error", detail=str(e)[:200])
        raise HTTPException(429, str(e))
    except ai_router.ProviderConfigError as e:
        activity.finish(op_id, status="error", detail=str(e)[:200])
        raise HTTPException(400, str(e))
    except Exception as e:
        activity.finish(op_id, status="error", detail=str(e)[:200])
        raise HTTPException(500, f"Resume generation failed: {str(e)}")


@app.get("/api/jobs/{job_id}/download-resume")
def download_resume(job_id: str, user: User = Depends(get_current_user)):
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if not job.tailored_resume_docx or not Path(job.tailored_resume_docx).exists():
        raise HTTPException(404, "No resume .docx generated yet")
    return FileResponse(
        job.tailored_resume_docx,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=Path(job.tailored_resume_docx).name,
    )


# ── Cover Letters ─────────────────────────────────────────────────────────────

@app.post("/api/jobs/{job_id}/cover-letters")
def generate_cover_letters(job_id: str, user: User = Depends(get_current_user)):
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if not job.score:
        raise HTTPException(400, "Job must be scored first")
    op_id = activity.start("cover-letters-generated", job_id=job_id, detail=f"{job.company}: {job.title}")
    try:
        config = storage.load_config(user.id)
        letters = scoring.generate_cover_letters(job, user.id)
        for letter in letters:
            docx_path = docx_builder.generate_cover_letter_docx(
                content=letter.content,
                variant=letter.variant,
                job_id=job.id,
                user_id=user.id,
                company=job.company,
                title=job.title,
                author_name=config.author_name,
                author_location=config.author_location,
                author_phone=config.author_phone,
                author_email=config.smtp_user or config.follow_up_email,
            )
            letter.docx_path = docx_path
        job.cover_letters = letters
        job.updated_at = datetime.now(timezone.utc).isoformat()
        storage.save_job(user.id, job)
        activity.finish(op_id, status="done", detail=f"{len(letters)} variant(s)")
        return [l.model_dump() for l in letters]
    except quotas.QuotaExceededError as e:
        activity.finish(op_id, status="error", detail=str(e)[:200])
        raise HTTPException(429, str(e))
    except ai_router.ProviderConfigError as e:
        activity.finish(op_id, status="error", detail=str(e)[:200])
        raise HTTPException(400, str(e))
    except Exception as e:
        activity.finish(op_id, status="error", detail=str(e)[:200])
        raise HTTPException(500, f"Cover letter generation failed: {str(e)}")


@app.get("/api/jobs/{job_id}/cover-letters/{letter_id}/download")
def download_cover_letter(job_id: str, letter_id: str, user: User = Depends(get_current_user)):
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    letter = next((cl for cl in job.cover_letters if cl.id == letter_id), None)
    if not letter:
        raise HTTPException(404, "Cover letter not found")
    if not letter.docx_path or not Path(letter.docx_path).exists():
        raise HTTPException(404, "No .docx generated for this cover letter")
    return FileResponse(
        letter.docx_path,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=Path(letter.docx_path).name,
    )


# ── Generate Docs (resume + cover letters in one call) ────────────────────────

@app.post("/api/jobs/{job_id}/generate-docs")
def generate_docs(job_id: str, user: User = Depends(get_current_user)):
    """Generate tailored resume + all 3 cover letter variants in a single call."""
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if not job.score:
        raise HTTPException(400, "Job must be scored first")
    config = storage.load_config(user.id)
    errors = []

    # Resume
    try:
        resume_text = scoring.generate_tailored_resume(job, user.id)
        job.tailored_resume = resume_text
        docx_path = docx_builder.generate_resume_docx(
            resume_text, job.id, user.id, job.company, job.title
        )
        job.tailored_resume_docx = docx_path
    except Exception as e:
        errors.append(f"Resume: {str(e)}")

    # Cover letters
    try:
        letters = scoring.generate_cover_letters(job, user.id)
        for letter in letters:
            docx_path = docx_builder.generate_cover_letter_docx(
                content=letter.content,
                variant=letter.variant,
                job_id=job.id,
                user_id=user.id,
                company=job.company,
                title=job.title,
                author_name=config.author_name,
                author_location=config.author_location,
                author_phone=config.author_phone,
                author_email=config.smtp_user or config.follow_up_email,
            )
            letter.docx_path = docx_path
        job.cover_letters = letters
    except Exception as e:
        errors.append(f"Cover letters: {str(e)}")

    job.updated_at = datetime.now(timezone.utc).isoformat()
    storage.save_job(user.id, job)
    result = enrich_job(job)
    result["errors"] = errors
    return result


# ── Lightweight status check ──────────────────────────────────────────────────

@app.get("/api/jobs/{job_id}/status")
def get_job_status(job_id: str, user: User = Depends(get_current_user)):
    """Lightweight status snapshot — no full JD/resume text, fast to call."""
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    return {
        "id": job.id,
        "title": job.title,
        "company": job.company,
        "status": job.status,
        "market_lane": job.market_lane,
        "score": job.effective_total, "model_score": job.score.total if job.score else None, "score_is_user": job.score_override is not None,
        "has_resume": job.has_resume_file,
        "has_cover_letters": job.has_cover_letter_files,
        "ready_to_apply": job.ready_to_apply,
        "applied_at": job.applied_at,
        "follow_up_due": job.follow_up_due,
        "url": job.url,
    }


# ── Application package (full payload for browser automation) ─────────────────

@app.get("/api/jobs/{job_id}/application-package")
def get_application_package(job_id: str, user: User = Depends(get_current_user)):
    """Everything Claude needs to fill out an application form in one payload."""
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    config = storage.load_config(user.id)
    return {
        "job": enrich_job(job),
        "profile": {
            "name": config.author_name,
            "email": config.author_email or config.smtp_user or config.follow_up_email,
            "phone": config.author_phone,
            "location": config.author_location,
        },
        "resume_download_url": f"/api/jobs/{job_id}/download-resume" if job.tailored_resume_docx else None,
        "resume_text": job.tailored_resume,
        "cover_letter_direct": next(
            (cl.content for cl in job.cover_letters if cl.variant == "direct"), None
        ),
        "cover_letter_brief": next(
            (cl.content for cl in job.cover_letters if cl.variant == "brief"), None
        ),
        "ready_to_apply": job.ready_to_apply,
    }


# ── Application result write-back ─────────────────────────────────────────────

_application_result_lock = threading.Lock()
_EVIDENCE_KEYS = 20
_EVIDENCE_LEN = 2000


def _apply_application_result(user_id: str, job_id: str, result: ApplicationResult) -> Job:
    """Record an executor's application result. Idempotent by idempotency_key (a repeat returns the job
    unchanged). outcome=unconfirmed records the attempt and holds the job out of the ready-queue without
    marking it applied; outcome=not_submitted clears that hold. The lock makes check-and-record atomic
    against a concurrent retry of the same report."""
    outcome = (result.outcome or "").strip().lower()
    if outcome not in ("", "confirmed", "unconfirmed", "not_submitted"):
        raise HTTPException(400, "outcome must be confirmed, unconfirmed or not_submitted")
    with _application_result_lock:
        job = storage.load_job(user_id, job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        key = (result.idempotency_key or "").strip()
        if key and any(r.idempotency_key == key for r in job.submissions):
            return job
        evidence = {str(k)[:100]: (v[:_EVIDENCE_LEN] if isinstance(v, str) else v)
                    for k, v in list((result.evidence or {}).items())[:_EVIDENCE_KEYS]}
        if key or outcome or result.run_id:
            job.submissions.append(SubmissionRecord(idempotency_key=key, run_id=result.run_id, outcome=outcome or "confirmed",
                                                    notes=result.notes[:_EVIDENCE_LEN], evidence=evidence))
        if outcome in ("", "confirmed") and not (result.status == job.status == JobStatus.APPLIED):
            job.update_status(result.status, applied_date=result.applied_at)
        if result.notes:
            label = {"unconfirmed": "Submitted, confirmation not seen: ", "not_submitted": "Not submitted: "}.get(outcome, "")
            note = label + result.notes
            job.notes = (job.notes + "\n" + note).strip() if job.notes else note
        if result.portal_url:
            portal_note = f"Portal: {result.portal_url}"
            job.follow_up.notes = (
                job.follow_up.notes + "\n" + portal_note
            ).strip() if job.follow_up.notes else portal_note
        if result.error:
            job.notes = (job.notes + f"\nAutomation error: {result.error}").strip()
        job.updated_at = datetime.now(timezone.utc).isoformat()
        storage.save_job(user_id, job)
        return job


@app.post("/api/jobs/{job_id}/application-result")
def record_application_result(
    job_id: str,
    result: ApplicationResult,
    user: User = Depends(get_current_user),
):
    """Called by Claude after attempting to submit an application."""
    return enrich_job(_apply_application_result(user.id, job_id, result))


# ── Agent: ATS URL + event log ────────────────────────────────────────────────

class AtsUrlPayload(BaseModel):
    ats_url: str


@app.get("/api/agent/jobs/{job_id}/package")
def get_job_package(job_id: str, admin_id: str = agent_scope("executor_read")):
    """Return job details + download URLs for resume and cover letter. Called by dispatch.js."""
    job = storage.load_job(admin_id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    base = f"/api/agent/jobs/{job_id}"
    choice = _agent_resume_choice(admin_id, job)
    return {
        "job": {
            "id": job.id,
            "title": job.title,
            "company": job.company,
            "url": job.url,
            "ats_url": job.ats_url,
            "score": job.effective_total, "model_score": job.score.total if job.score else None, "score_is_user": job.score_override is not None,
            "lane": job.market_lane,
            "recommended_resume": choice["lane"] or (job.score.recommended_resume if job.score else "base"),
            "resume_lane": choice["lane"],
            "resume_lane_label": choice["lane_label"],
            "resume_source": choice["source"],
        },
        "downloads": {
            "resume": f"{base}/resume/download",
            "cover_letter_direct": f"{base}/cover-letter/download?variant=direct",
            "cover_letter_brief": f"{base}/cover-letter/download?variant=brief",
        }
    }


@app.get("/api/agent/jobs/{job_id}/research")
def agent_get_job_research(job_id: str, admin_id: str = agent_scope("management")):
    """Return existing company research (contacts, summary) for a job, if
    any has been run. Read-only - does NOT trigger a new (paid) research
    run. Called by company-intel."""
    job = storage.load_job(admin_id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    return {
        "job_id": job_id,
        "company": job.company,
        "title": job.title,
        "research": job.research,
    }


@app.post("/api/agent/jobs/{job_id}/research")
def agent_trigger_job_research(job_id: str, admin_id: str = agent_scope("management")):
    """Trigger a NEW company research run for a job (uses the paid Claude
    web-search API, same as the session-authenticated /api/jobs/{id}/research
    route). Deliberately a separate opt-in endpoint from the GET above, so
    an agent reading job data doesn't silently incur API cost. Called by
    company-intel."""
    job = storage.load_job(admin_id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if not job.company or job.company.lower() in ("nan", "unknown", ""):
        raise HTTPException(400, "Job has no company name to research")
    op_id = activity.start("research", job_id=job_id, detail=job.company)
    try:
        result = company_research.research_company(
            company=job.company, job_title=job.title, user_id=admin_id,
        )
        from models import CompanyResearch, Contact
        job.research = CompanyResearch(
            contacts=[Contact(**c) for c in result.get("contacts", [])],
            company_summary=result.get("company_summary", ""),
            researched_at=datetime.now(timezone.utc).isoformat(),
            searches_run=result.get("searches_run", []),
        )
        job.updated_at = datetime.now(timezone.utc).isoformat()
        storage.save_job(admin_id, job)
        activity.finish(op_id, status="done", detail=f"{len(result.get('contacts', []))} contacts found")
    except Exception as e:
        activity.finish(op_id, status="error", detail=str(e)[:200])
        raise HTTPException(500, f"Research failed: {str(e)}")
    return {"job_id": job_id, "researched": True}


def _agent_resume_choice(admin_id: str, job: Job) -> dict:
    """The resume JobPilot gets for a job: its tailored resume, or nothing. A job with no tailored resume
    is not ready to apply (Job.ready_to_apply), so there is deliberately no fallback to an untailored one."""
    config = storage.load_config(admin_id)
    lane, lane_source = lanes.resolve(job, admin_id)
    has = bool(job.tailored_resume_docx) and Path(job.tailored_resume_docx).exists()
    return {"lane": lane, "lane_label": lanes.label(config, lane) if lane else "", "lane_source": lane_source,
            "source": "tailored" if has else "none", "path": job.tailored_resume_docx if has else None}


@app.get("/api/agent/jobs/{job_id}/resume")
def agent_get_job_resume(job_id: str, admin_id: str = agent_scope("executor_read")):
    """The job's resume lane (which uploaded resume its tailored resume is built from) and whether a tailored resume exists."""
    job = storage.load_job(admin_id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    choice = _agent_resume_choice(admin_id, job)
    return {
        "job_id": job_id, "lane": choice["lane"], "lane_label": choice["lane_label"],
        "lane_source": choice["lane_source"], "resume_source": choice["source"],
        "available": choice["source"] == "tailored",
        "download": f"/api/agent/jobs/{job_id}/resume/download",
    }


@app.get("/api/agent/jobs/{job_id}/resume/download")
def download_agent_resume(job_id: str, admin_id: str = agent_scope("executor_read")):
    """Download the tailored resume .docx for a job. Called by dispatch.js. 404 if the job has none."""
    job = storage.load_job(admin_id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    choice = _agent_resume_choice(admin_id, job)
    if not choice["path"]:
        raise HTTPException(404, "No tailored resume found for this job")
    return FileResponse(
        choice["path"], filename=f"resume_{job.company}_{job.id}.docx",
        headers={"X-Resume-Lane": choice["lane"], "X-Resume-Source": choice["source"]},
    )


@app.get("/api/agent/jobs/{job_id}/cover-letter/download")
def download_agent_cover_letter(job_id: str, variant: str = "direct", admin_id: str = agent_scope("executor_read")):
    """Download a cover letter .docx for a job. Called by dispatch.js."""
    job = storage.load_job(admin_id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    cl = next((c for c in job.cover_letters if c.variant == variant), None)
    if not cl or not cl.docx_path or not Path(cl.docx_path).exists():
        raise HTTPException(404, f"No cover letter variant '{variant}' found for this job")
    return FileResponse(cl.docx_path, filename=f"cover_letter_{variant}_{job.company}_{job.id}.docx")


@app.patch("/api/agent/jobs/{job_id}/ats-url")
def set_ats_url(job_id: str, payload: AtsUrlPayload, admin_id: str = agent_scope("management")):
    """Save the resolved ATS URL for a job. Called by dispatch.js."""
    job = storage.load_job(admin_id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    job.ats_url = payload.ats_url
    job.updated_at = datetime.now(timezone.utc).isoformat()
    storage.save_job(admin_id, job)
    return {"id": job_id, "ats_url": job.ats_url}


@app.post("/api/agent/jobs/{job_id}/log")
def append_agent_log(job_id: str, event: AgentEvent, admin_id: str = agent_scope("executor_write")):
    """Append an automation event to a job's agent_log. Called by Hermes/dispatch."""
    with storage.job_activity_lock:
        job = storage.load_job(admin_id, job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        job.agent_log.append(event)
        job.updated_at = datetime.now(timezone.utc).isoformat()
        storage.save_job_activity(admin_id, job)
        return {"id": job_id, "agent_log_count": len(job.agent_log)}


@app.get("/api/agent/jobs/{job_id}/log")
def get_agent_log(job_id: str, admin_id: str = agent_scope("executor_read")):
    """Return the full agent_log for a job."""
    job = storage.load_job(admin_id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    total_tokens_in  = sum(e.claude_tokens_in  for e in job.agent_log)
    total_tokens_out = sum(e.claude_tokens_out for e in job.agent_log)
    return {
        "job_id": job_id,
        "events": [e.model_dump() for e in job.agent_log],
        "totals": {
            "events": len(job.agent_log),
            "claude_tokens_in":  total_tokens_in,
            "claude_tokens_out": total_tokens_out,
            "claude_tokens_total": total_tokens_in + total_tokens_out,
        }
    }



@app.post("/api/agent/jobs/{job_id}/application-result")
def agent_record_application_result(job_id: str, result: ApplicationResult, admin_id: str = agent_scope("executor_write")):
    """Agent-auth twin of /api/jobs/{job_id}/application-result — that endpoint requires
    an OIDC session cookie, which no agent (Codex, dispatch.js, Hermes) can ever hold.
    Called by an agent after attempting to submit an application."""
    return enrich_job(_apply_application_result(admin_id, job_id, result))


@app.post("/api/agent/jobs/{job_id}/evidence")
def agent_record_evidence(job_id: str, evidence: PostingEvidence, admin_id: str = agent_scope("executor_write")):
    """Record a posting or accessibility observation in the job log.
    Closed-posting verdicts also persist posting_status='closed' so the job leaves /api/agent/ready-queue."""
    with storage.job_activity_lock:
        job = storage.load_job(admin_id, job_id)
        if not job:
            raise HTTPException(404, "Job not found")
        now = datetime.now(timezone.utc).isoformat()
        event = AgentEvent(event_type=AgentEventType.EVIDENCE, evidence=evidence)
        job.agent_log.append(event)
        if evidence.kind == "closed_posting" and (evidence.verdict or "").strip().lower() in ("closed", "expired", "unavailable"):
            if (job.posting_status or "").strip().lower() != "closed":
                job.posting_closed_at = evidence.observed_at or now
            job.posting_status = "closed"
            job.posting_checked_at = evidence.observed_at or now
            job.posting_reason = (evidence.note or evidence.verdict or "closed on employer site")[:500]
            job.updated_at = now
        storage.save_job_activity(admin_id, job)
        return {"id": job_id, "posting_status": job.posting_status, "event": job.agent_log[-1].model_dump()}


@app.get("/api/agent/jobs/{job_id}/eligibility")
def agent_job_eligibility(job_id: str, admin_id: str = agent_scope("executor_read")):
    """Report whether the job meets the current ready-queue criteria."""
    job = storage.load_job(admin_id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    active = (storage.get_user_dir(admin_id) / "jobs" / f"{job_id}.json").is_file()
    reasons = []
    if not active:
        reasons.append("archived")
    if not job.ready_to_apply:
        reasons.append("not_ready_to_apply")
    return JSONResponse({"eligible": not reasons, "reasons": reasons}, headers={"Cache-Control": "no-store"})


@app.patch("/api/agent/jobs/{job_id}/review")
def agent_set_review_status(job_id: str, body: dict, admin_id: str = agent_scope("management")):
    """Set review_status on a job (pending/approved/rejected). Agent-auth."""
    status_val = body.get("review_status", "")
    try:
        new_status = ReviewStatus(status_val)
    except ValueError:
        raise HTTPException(400, f"Invalid review_status '{status_val}'. Use: pending, approved, rejected")
    job = storage.load_job(admin_id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    job.set_review(new_status, "agent-management")
    job.updated_at = datetime.now(timezone.utc).isoformat()
    storage.save_job(admin_id, job)
    return {"job_id": job_id, "review_status": new_status}


@app.get("/api/agent/jobs/needs-refresh")
def agent_jobs_needing_refresh(url_contains: str = "", limit: int = 500, admin_id: str = agent_scope("management")):
    """
    List pending jobs whose raw_jd is too thin to score (e.g. digest-sourced
    listings awaiting a full JD fetch). Optionally filter by URL substring
    (e.g. 'linkedin.com') so a single-site refresher only pulls its own jobs.
    """
    jobs = storage.load_all_jobs(admin_id)
    candidates = [
        j for j in jobs
        if j.review_status == ReviewStatus.PENDING
        and not j.score
        and len((j.raw_jd or "").strip()) < 200
        and j.url
        and (url_contains in j.url if url_contains else True)
    ]
    candidates = candidates[:limit]
    return {
        "count": len(candidates),
        "jobs": [{"id": j.id, "url": j.url, "title": j.title, "company": j.company} for j in candidates],
    }


class RefreshAndScorePayload(BaseModel):
    raw_jd: str
    title: str = ""
    company: str = ""
    pay_range: str = ""


@app.post("/api/agent/jobs/{job_id}/refresh-and-score")
def agent_refresh_and_score(job_id: str, payload: RefreshAndScorePayload, admin_id: str = agent_scope("management")):
    """Replace a job's raw_jd with a freshly-fetched full JD and score it. Agent-auth."""
    if not payload.raw_jd.strip():
        raise HTTPException(400, "raw_jd is required")
    job = storage.load_job(admin_id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")

    job.raw_jd = payload.raw_jd.strip()
    if payload.title:
        job.title = payload.title
    if payload.company:
        job.company = payload.company
    if payload.pay_range:
        job.pay_range = payload.pay_range
    job.updated_at = datetime.now(timezone.utc).isoformat()

    op_id = activity.start("refresh-and-score", job_id=job_id, detail=f"{job.company}: {job.title}")
    try:
        result = scoring.score_job(job, admin_id)
        job.set_model_score(result)
        job.update_status(JobStatus.SCORED)
        if result.recommended_lane:
            job.market_lane = result.recommended_lane
        storage.save_job(admin_id, job)
        activity.finish(op_id, status="done", detail=f"scored {result.total}/10")
        return {"job_id": job_id, "total": result.total, "recommended_lane": job.market_lane}
    except Exception as e:
        storage.save_job(admin_id, job)
        activity.finish(op_id, status="error", detail=str(e)[:200])
        raise HTTPException(500, f"Scoring failed after refresh: {str(e)}")


# ── Email ─────────────────────────────────────────────────────────────────────

@app.post("/api/jobs/{job_id}/send-email")
def send_job_email(job_id: str, data: EmailCompose, user: User = Depends(get_current_user)):
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    config = storage.load_config(user.id)

    attachments = []
    if data.attach_resume and job.tailored_resume_docx and Path(job.tailored_resume_docx).exists():
        attachments.append(job.tailored_resume_docx)

    try:
        result = email_service.send_email(
            config=config, to=data.to, subject=data.subject,
            body=data.body, cc=data.cc, attachments=attachments,
        )
        job.emails.append(EmailRecord(
            direction="sent", to=data.to, subject=data.subject,
            body=data.body, attachments=[Path(a).name for a in attachments],
        ))
        job.updated_at = datetime.now(timezone.utc).isoformat()
        storage.save_job(user.id, job)
        return result
    except Exception as e:
        raise HTTPException(500, f"Email send failed: {str(e)}")


@app.post("/api/jobs/{job_id}/parse-confirmation")
async def parse_confirmation(job_id: str, request: Request, user: User = Depends(get_current_user)):
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    body = await request.json()
    raw_email = body.get("raw_email", "")
    if not raw_email.strip():
        raise HTTPException(400, "No email text provided")

    try:
        parsed = email_service.parse_confirmation_email(raw_email)

        if parsed.get("contact_email") and not parsed["contact_email"].startswith("noreply"):
            job.follow_up.contact_email = parsed["contact_email"]
        elif parsed.get("reply_to") and not parsed["reply_to"].startswith("noreply"):
            job.follow_up.contact_email = parsed["reply_to"]
        if not job.follow_up.contact_email and parsed.get("contact_emails"):
            job.follow_up.contact_email = parsed["contact_emails"][0]
        if parsed.get("contact_name"):
            job.follow_up.contact_name = parsed["contact_name"]
        if parsed.get("contact_phone"):
            job.follow_up.contact_phone = parsed["contact_phone"]
        if parsed.get("all_emails"):
            job.follow_up.extracted_emails = parsed["all_emails"]
        if parsed.get("all_urls"):
            job.follow_up.extracted_links = parsed["all_urls"]

        notes_parts = []
        if parsed.get("next_steps"):
            notes_parts.append(parsed["next_steps"])
        if parsed.get("portal_url"):
            notes_parts.append(f"Portal: {parsed['portal_url']}")
        if notes_parts:
            job.follow_up.notes = " | ".join(notes_parts)

        job.emails.append(EmailRecord(
            direction="received", body=raw_email[:2000],
            subject=f"Confirmation from {job.company}",
        ))

        if parsed.get("is_interview_request") and job.status == JobStatus.APPLIED:
            job.update_status(JobStatus.INTERVIEW)
        elif parsed.get("is_rejection"):
            job.update_status(JobStatus.REJECTED)

        job.updated_at = datetime.now(timezone.utc).isoformat()
        storage.save_job(user.id, job)
        return {"parsed": parsed, "job": enrich_job(job)}
    except Exception as e:
        raise HTTPException(500, f"Parsing failed: {str(e)}")


# ── Follow-Up Tracking ────────────────────────────────────────────────────────

@app.get("/api/follow-ups")
def get_follow_ups(user: User = Depends(get_current_user)):
    jobs = storage.load_all_jobs(user.id)
    due = [enrich_job(j) for j in jobs if j.follow_up_due]
    upcoming = [
        enrich_job(j) for j in jobs
        if j.status in (JobStatus.APPLIED, JobStatus.INTERVIEW)
        and not j.follow_up_due and j.follow_up.due_at
    ]
    return {
        "due_now": due,
        "upcoming": upcoming[:10],
        "total_applied": len([j for j in jobs if j.status == JobStatus.APPLIED]),
    }


@app.post("/api/jobs/{job_id}/snooze-follow-up")
def snooze_follow_up(job_id: str, days: int = 7, user: User = Depends(get_current_user)):
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    job.follow_up.due_at = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
    job.updated_at = datetime.now(timezone.utc).isoformat()
    storage.save_job(user.id, job)
    return enrich_job(job)


@app.post("/api/jobs/{job_id}/set-contact")
def set_contact_email(
    job_id: str, email: str = "", name: str = "",
    user: User = Depends(get_current_user),
):
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if email:
        job.follow_up.contact_email = email
    if name:
        job.follow_up.contact_name = name
    job.updated_at = datetime.now(timezone.utc).isoformat()
    storage.save_job(user.id, job)
    return enrich_job(job)


@app.post("/api/jobs/{job_id}/mark-followed-up")
def mark_followed_up(job_id: str, user: User = Depends(get_current_user)):
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    config = storage.load_config(user.id)
    job.follow_up.count += 1
    job.follow_up.due_at = (datetime.now(timezone.utc) + timedelta(days=config.follow_up_days)).isoformat()
    job.updated_at = datetime.now(timezone.utc).isoformat()
    storage.save_job(user.id, job)
    return enrich_job(job)


# ── Company Research ───────────────────────────────────────────────────────────

@app.post("/api/jobs/{job_id}/research")
def research_job_company(job_id: str, user: User = Depends(get_current_user)):
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    if not job.company or job.company.lower() in ("nan", "unknown", ""):
        raise HTTPException(400, "Job has no company name to research")
    try:
        result = company_research.research_company(
            company=job.company,
            job_title=job.title,
            user_id=user.id,
        )
        from models import CompanyResearch, Contact
        job.research = CompanyResearch(
            contacts=[Contact(**c) for c in result.get("contacts", [])],
            company_summary=result.get("company_summary", ""),
            researched_at=datetime.now(timezone.utc).isoformat(),
            searches_run=result.get("searches_run", []),
        )
        job.updated_at = datetime.now(timezone.utc).isoformat()
        storage.save_job(user.id, job)
        return enrich_job(job)
    except Exception as e:
        raise HTTPException(500, f"Research failed: {str(e)}")


@app.post("/api/jobs/{job_id}/research/contacts/{index}/reveal")
def reveal_research_contact(job_id: str, index: int, user: User = Depends(get_current_user)):
    """Apollo search hides last names and contact details. Spend one of this account's Apollo credits to reveal one person."""
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    contacts = job.research.contacts if job.research else []
    if not 0 <= index < len(contacts):
        raise HTTPException(404, "Contact not found")
    c = contacts[index]
    person_id = (c.provider_ids or {}).get("apollo")
    if not person_id:
        raise HTTPException(400, "Only Apollo contacts can be revealed")
    try:
        found = people_search.apollo_reveal(storage.load_config(user.id), person_id)
    except people_search.PeopleSearchError as e:
        raise HTTPException(400, f"Reveal failed: {e}")
    c.name = found["name"] or c.name
    c.title = found["title"] or c.title
    c.email = found["email"] or c.email
    c.linkedin_url = found["linkedin_url"] or c.linkedin_url
    c.masked = False
    c.confidence = "high" if (c.email or c.linkedin_url) else c.confidence
    job.updated_at = datetime.now(timezone.utc).isoformat()
    storage.save_job(user.id, job)
    return enrich_job(job)


class ContactMessageRequest(BaseModel):
    contact_name: str
    contact_title: str


@app.post("/api/jobs/{job_id}/contact-message")
def generate_contact_message(
    job_id: str,
    req: ContactMessageRequest,
    user: User = Depends(get_current_user),
):
    """Generate a 300-char LinkedIn connection message for a specific contact."""
    job = storage.load_job(user.id, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    config = storage.load_config(user.id)
    try:
        message = scoring.generate_linkedin_message(
            job=job,
            contact_name=req.contact_name,
            contact_title=req.contact_title,
            author_name=config.author_name or user.name or "",
            user_id=user.id,
        )
        return {"message": message}
    except Exception as e:
        raise HTTPException(500, f"Message generation failed: {str(e)}")


@app.post("/api/follow-ups/send-digest")
def send_follow_up_digest(user: User = Depends(get_current_user)):
    config = storage.load_config(user.id)
    jobs = storage.load_all_jobs(user.id)
    due_jobs = [j for j in jobs if j.follow_up_due]
    try:
        return email_service.send_follow_up_digest(config, due_jobs)
    except Exception as e:
        raise HTTPException(500, f"Email send failed: {str(e)}")




# ── Config, Profile & Resumes ─────────────────────────────────────────────────

@app.post("/api/test-email")
def test_email(user: User = Depends(get_current_user)):
    config = storage.load_config(user.id)
    if not config.smtp_user or not config.smtp_password:
        raise HTTPException(400, "SMTP not configured.")
    try:
        email_service.send_email(
            config=config,
            to=config.follow_up_email or config.smtp_user,
            subject="Job Search HQ — Test Email",
            body="This is a test email from Job Search HQ.\n\nSMTP is working correctly.",
        )
        return {"sent": True}
    except Exception as e:
        raise HTTPException(500, f"SMTP test failed: {str(e)}")


@app.post("/api/config/test-ai-provider")
def test_ai_provider(tier: str, user: User = Depends(get_current_user)):
    if tier not in ("fast", "strong", "batch"):
        raise HTTPException(400, "tier must be 'fast', 'strong' or 'batch'")
    config = storage.load_config(user.id)
    if tier == "batch" and not (config.batch_ollama_url or "").strip():
        raise HTTPException(400, "No batch server URL is set. Enter one above to test it.")
    try:
        # "batch" exercises the batch route (strong-tier call, batch mode) the way a backfill would.
        with (ai_router.batch_mode() if tier == "batch" else contextlib.nullcontext()):
            reply = ai_router.chat(
                system="You are a connectivity test.",
                user_msg="Reply with exactly one word: OK",
                tier="strong" if tier == "batch" else tier,
                config=config,
                max_tokens=1000,   # thinking models spend part of the cap on reasoning
            )
        model = ai_router.get_last_model("strong" if tier == "batch" else tier)
        return {"success": True, "model": model, "reply": reply.strip()[:200]}
    except Exception as e:
        raise HTTPException(400, str(e))


@app.post("/api/config/test-people-search")
def test_people_search(provider: str, user: User = Depends(get_current_user)):
    """Check this account's saved key for one people search source. Spends no credits."""
    if provider not in people_search.PROVIDERS:
        raise HTTPException(400, "provider must be one of: " + ", ".join(people_search.PROVIDERS))
    try:
        return {"success": True, "message": people_search.check_key(storage.load_config(user.id), provider)}
    except people_search.PeopleSearchError as e:
        raise HTTPException(400, str(e))


@app.get("/api/config/ai-status")
def ai_status(user: User = Depends(get_current_user)):
    """Per-tier provider health, so Settings can warn before a resume run fails."""
    config = storage.load_config(user.id)
    out = {}
    for tier in ("fast", "strong"):
        try:
            ai_router.validate_provider(tier, config)
            out[tier] = {"ok": True, "message": ""}
        except ai_router.ProviderConfigError as e:
            out[tier] = {"ok": False, "message": str(e)}
    return out


def _normalize_people_search(config: AppConfig) -> None:
    seen = []
    for p in config.people_search_providers or []:
        if p in people_search.PROVIDERS and p not in seen:
            seen.append(p)
    config.people_search_providers = seen
    if config.people_search_mode not in ("first", "all"):
        config.people_search_mode = "first"
    config.people_search_max_results = max(1, min(int(config.people_search_max_results or 8), 25))
    config.people_search_cache_days = max(0, min(int(config.people_search_cache_days or 0), 365))
    titles = []
    for t in config.people_search_titles or []:
        t = " ".join(str(t).split())[:80]
        if t and t.lower() not in (x.lower() for x in titles):
            titles.append(t)
    config.people_search_titles = titles[:20]
    for p in people_search.PROVIDERS:
        setattr(config, f"{p}_api_key", (getattr(config, f"{p}_api_key") or "").strip())


class GlassdoorCookieRequest(BaseModel):
    cookie: str = ""


class ConnectorGlassdoorSessionRequest(BaseModel):
    cookies: list[dict] = []
    cookie: str = ""


def _resolve_connector_user(request: Request) -> str:
    token = request.headers.get("x-connector-token", "")
    user_id = browser_connector.find_user_by_connector_token(token)
    if not user_id:
        raise HTTPException(401, "Invalid or revoked connector token. Download a fresh connector from JSHQ Settings.")
    return user_id


def _save_parsed_glassdoor_cookie(user_id: str, raw_input: str) -> dict:
    cookie_header, csrf_token = glassdoor_scraper.parse_session_input(raw_input)
    if not cookie_header:
        raise HTTPException(
            400,
            "No valid Glassdoor cookies found. Make sure you are signed into glassdoor.com and try again.",
        )
    stored = f"Cookie: {cookie_header}"
    if csrf_token:
        stored += f"\ngd-csrf-token: {csrf_token}"
    config = storage.load_config(user_id)
    config.glassdoor_cookie = stored
    config.glassdoor_cookie_updated_at = datetime.now(timezone.utc).isoformat()
    storage.save_config(user_id, config)
    summary = glassdoor_scraper.cookie_summary(config.glassdoor_cookie)
    summary["updated_at"] = config.glassdoor_cookie_updated_at
    summary["connector_configured"] = bool(config.glassdoor_connector_token_hash)
    return summary


@app.get("/api/config/glassdoor-status")
def get_glassdoor_status(user: User = Depends(get_current_user)):
    """Return safe metadata about this account's saved Glassdoor session (never raw cookie values)."""
    config = storage.load_config(user.id)
    summary = glassdoor_scraper.cookie_summary(config.glassdoor_cookie)
    summary["updated_at"] = config.glassdoor_cookie_updated_at
    summary["connector_configured"] = bool(config.glassdoor_connector_token_hash)
    return summary


@app.get("/api/config/glassdoor-connector.zip")
def download_glassdoor_connector(request: Request, user: User = Depends(get_current_user)):
    """Generate a pre-configured Chrome/Edge MV3 connector extension zip for this user."""
    raw_token, token_hash = browser_connector.mint_token()
    config = storage.load_config(user.id)
    config.glassdoor_connector_token_hash = token_hash
    storage.save_config(user.id, config)

    scheme = "https" if (_is_https(request) or request.url.scheme == "https") else "http"
    host = _request_host(request) or request.url.netloc
    origin = browser_connector.normalize_server_origin(f"{scheme}://{host}")
    zip_bytes = browser_connector.build_extension_zip(
        server_origin=origin,
        connector_token=raw_token,
        account_label=user.email or user.name or "",
    )
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="jshq-connector.zip"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/config/glassdoor-cookie")
def save_glassdoor_cookie(req: GlassdoorCookieRequest, user: User = Depends(get_current_user)):
    """Parse and store a per-user Glassdoor session cookie (accepts Cookie header, Copy-as-cURL, or JSON)."""
    return _save_parsed_glassdoor_cookie(user.id, req.cookie)


@app.delete("/api/config/glassdoor-cookie")
def clear_glassdoor_cookie(revoke_connector: bool = False, user: User = Depends(get_current_user)):
    """Remove this account's saved Glassdoor session cookie (and optionally revoke the browser connector token)."""
    config = storage.load_config(user.id)
    config.glassdoor_cookie = ""
    config.glassdoor_cookie_updated_at = ""
    if revoke_connector:
        config.glassdoor_connector_token_hash = ""
    storage.save_config(user.id, config)
    return {
        "configured": False,
        "cookie_count": 0,
        "cookie_names": [],
        "has_csrf_token": False,
        "updated_at": "",
        "connector_configured": bool(config.glassdoor_connector_token_hash),
    }


@app.post("/api/config/test-glassdoor")
def test_glassdoor_session(req: GlassdoorCookieRequest | None = None, user: User = Depends(get_current_user)):
    """Verify Glassdoor GraphQL connectivity (using the supplied cookie, saved cookie, or public session)."""
    cookie_input = (req.cookie if req and req.cookie.strip() else storage.load_config(user.id).glassdoor_cookie)
    try:
        return glassdoor_scraper.test_session(cookie_input)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, str(e))


@app.get("/api/connector/status")
def connector_status(request: Request):
    """Scoped status check for the JSHQ Browser Connector extension."""
    user_id = _resolve_connector_user(request)
    config = storage.load_config(user_id)
    summary = glassdoor_scraper.cookie_summary(config.glassdoor_cookie)
    return {
        "ok": True,
        "configured": summary["configured"],
        "cookie_count": summary["cookie_count"],
        "updated_at": config.glassdoor_cookie_updated_at,
    }


@app.post("/api/connector/glassdoor-session")
def connector_save_glassdoor_session(req: ConnectorGlassdoorSessionRequest, request: Request):
    """Receive Glassdoor browser cookies from the JSHQ Browser Connector extension."""
    user_id = _resolve_connector_user(request)
    raw = json.dumps(req.cookies) if req.cookies else req.cookie
    summary = _save_parsed_glassdoor_cookie(user_id, raw)
    verified = False
    test_message = ""
    try:
        test_res = glassdoor_scraper.test_session(storage.load_config(user_id).glassdoor_cookie)
        verified = bool(test_res.get("success"))
        test_message = "Glassdoor verified and ready in Job Search HQ."
    except Exception as e:
        test_message = f"Saved your session, but Glassdoor verification returned an error: {e}"
    return {
        **summary,
        "verified": verified,
        "test_message": test_message,
    }


@app.get("/api/config/usage")
def get_config_usage(user: User = Depends(get_current_user)):
    """Return this account's daily AI usage counts and configured limits."""
    return quotas.get_usage(user.id)


@app.get("/api/config")
def get_config(user: User = Depends(get_current_user)):
    d = storage.load_config(user.id).model_dump()
    d["glassdoor_cookie"] = ""  # managed via /api/config/glassdoor-*; never expose raw session cookies here
    d["glassdoor_connector_token_hash"] = ""
    return d


@app.put("/api/config")
def update_config(config: AppConfig, user: User = Depends(get_current_user)):
    # Settings' form only edits name/email/phone/location directly (preserve
    # only when left blank, same as before). Every other profile field —
    # address/city/state/zip/linkedin/github/website/portfolio/work history/education/
    # certifications — belongs to /api/profile and isn't present in this
    # form at all, so it must always be carried over here or a plain
    # "Save All Settings" click silently wipes it back to defaults.
    existing = storage.load_config(user.id)
    if not config.author_name:     config.author_name     = existing.author_name
    if not config.author_email:    config.author_email    = existing.author_email
    if not config.author_phone:    config.author_phone    = existing.author_phone
    if not config.author_location: config.author_location = existing.author_location
    config.author_address  = existing.author_address
    config.author_city     = existing.author_city
    config.author_state    = existing.author_state
    config.author_zip      = existing.author_zip
    config.author_linkedin = existing.author_linkedin
    config.author_website  = existing.author_website
    config.author_github   = existing.author_github
    config.author_portfolio = existing.author_portfolio
    config.resume_lane_descriptions = existing.resume_lane_descriptions
    config.resume_lane_pay = existing.resume_lane_pay
    # Not editable from the Settings form: wizard state and intake pre-filter knobs.
    config.onboarding_completed = existing.onboarding_completed
    config.prefilter_w2_floor = existing.prefilter_w2_floor
    config.prefilter_hourly_floor = existing.prefilter_hourly_floor
    config.prefilter_dc_metro_only = existing.prefilter_dc_metro_only
    config.prefilter_manager_plus_only = existing.prefilter_manager_plus_only
    config.work_experience = existing.work_experience
    config.education       = existing.education
    config.certifications  = existing.certifications
    config.languages       = existing.languages
    config.glassdoor_cookie = existing.glassdoor_cookie
    config.glassdoor_cookie_updated_at = existing.glassdoor_cookie_updated_at
    config.glassdoor_connector_token_hash = existing.glassdoor_connector_token_hash
    config.daily_score_limit = existing.daily_score_limit
    config.daily_resume_limit = existing.daily_resume_limit
    config.daily_cover_letter_limit = existing.daily_cover_letter_limit
    # Older Settings clients omit these new fields. An explicit empty choice still clears them.
    for field in ("scheduled_search_job_type", "scheduled_search_tracks"):
        if field not in config.model_fields_set:
            setattr(config, field, getattr(existing, field))
    _normalize_people_search(config)
    storage.save_config(user.id, config)
    scheduler.update_schedule(config, user.id)
    if config.auto_approve_enabled:
        # Settings changed (cap, threshold, switch): approve what now qualifies instead of waiting for the nightly run.
        threading.Thread(target=auto_approve.run, args=(user.id, config), daemon=True).start()
    d = config.model_dump()
    d["glassdoor_cookie"] = ""
    d["glassdoor_connector_token_hash"] = ""
    return d


@app.get("/api/config/export")
def export_config(user: User = Depends(get_current_user)):
    """
    Download the full config (settings + profile) as JSON, for manual
    backup/restore. Includes API keys and SMTP password in plain text —
    it's a personal backup file, not a shareable one; store it somewhere
    only you can access.
    """
    config = storage.load_config(user.id)
    filename = f"jshq_config_backup_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.json"
    import json as _json
    return Response(
        content=_json.dumps(config.model_dump(), indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/config/import")
def import_config(config: AppConfig, user: User = Depends(get_current_user)):
    """Restore config from a previously exported backup JSON file."""
    _normalize_people_search(config)
    storage.save_config(user.id, config)
    scheduler.update_schedule(config, user.id)
    return config.model_dump()


@app.get("/api/profile")
def get_profile(user: User = Depends(get_current_user)):
    config = storage.load_config(user.id)
    return {
        "name": config.author_name,
        "email": config.author_email or config.smtp_user or config.follow_up_email,
        "phone": config.author_phone,
        "location": config.author_location,
        "address": config.author_address,
        "city": config.author_city,
        "state": config.author_state,
        "zip": config.author_zip,
        "linkedin": config.author_linkedin,
        "website": config.author_website,
        "github": config.author_github,
        "portfolio": config.author_portfolio,
        "work_experience": [w.model_dump() for w in config.work_experience],
        "education": config.education.model_dump(),
        "certifications": config.certifications,
        "languages": [l.model_dump() for l in config.languages],
    }


@app.put("/api/profile")
def update_profile(data: ProfileUpdate, user: User = Depends(get_current_user)):
    config = storage.load_config(user.id)
    if data.name: config.author_name = data.name
    if data.email: config.author_email = data.email
    if data.phone: config.author_phone = data.phone
    if data.location: config.author_location = data.location
    if data.address is not None: config.author_address = data.address
    if data.city is not None: config.author_city = data.city
    if data.state is not None: config.author_state = data.state
    if data.zip is not None: config.author_zip = data.zip
    if data.linkedin is not None: config.author_linkedin = data.linkedin
    if data.website is not None: config.author_website = data.website
    if data.github is not None: config.author_github = data.github
    if data.portfolio is not None: config.author_portfolio = data.portfolio
    if data.work_experience is not None: config.work_experience = data.work_experience
    if data.education is not None: config.education = data.education
    if data.certifications is not None: config.certifications = data.certifications
    if data.languages is not None: config.languages = data.languages
    storage.save_config(user.id, config)
    return get_profile(user)


@app.post("/api/profile/extract-from-resume")
def extract_profile_from_resume(user: User = Depends(get_current_user)):
    """Parse the Full Employment History resume into proposed work_experience/education/
    certifications/languages. Returns a proposal only -- never writes to the profile. The
    client merges it into the Profile page's editable fields for the user to review and
    edit before Save Profile."""
    config = storage.load_config(user.id)
    resume_text = storage.load_resume_text(user.id, "full_history")
    if not resume_text:
        raise HTTPException(400, "Upload your Full Employment History resume first (Settings -> Resumes).")
    try:
        with quotas.use_quota(user.id, "scores"):
            return resume_extraction.extract_from_resume_text(resume_text, config)
    except quotas.QuotaExceededError as e:
        raise HTTPException(429, str(e))
    except Exception as e:
        logging.getLogger(__name__).error(f"Resume extraction failed: {e}", exc_info=True)
        raise HTTPException(502, f"Could not parse that resume: {e}")


# ── First-login setup wizard ───────────────────────────────────────────────────

class OnboardingAI(BaseModel):
    provider: str                      # anthropic | gemini | openai | ollama (applied to Fast and Strong)
    api_key: str = ""
    ollama_url: str = ""
    ollama_model: str = ""
    openai_base_url: str = ""
    model: str = ""                    # optional pinned model (blank = auto/recommended)


class OnboardingPreferences(BaseModel):
    job_titles: list[str] = []
    location: str = ""
    work_mode: str = ""                # "remote" | "hybrid" | "onsite" | "any" (blank = leave as is)
    w2_salary_min: int = 0
    w2_salary_max: int = 0
    contract_hourly_min: int = 0
    contract_hourly_max: int = 0
    deal_breakers: list[str] = []
    preferred_keywords: list[str] = []


def _clean_list(items: list[str]) -> list[str]:
    seen, out = set(), []
    for x in items:
        x = (x or "").strip()
        if x and x.lower() not in seen:
            seen.add(x.lower()); out.append(x)
    return out


class ModelListRequest(BaseModel):
    provider: str
    api_key: str = ""          # key being typed (unsaved); blank = use the saved/env key
    base_url: str = ""         # openai-compatible base URL or ollama URL


@app.post("/api/ai/models")
def ai_models(data: ModelListRequest, user: User = Depends(get_current_user)):
    """Models available to this key, for the wizard/Settings pickers."""
    config = storage.load_config(user.id)
    base = data.base_url.strip() or (config.ollama_url if data.provider == "ollama" else config.openai_base_url)
    key = data.api_key.strip()
    try:
        if data.provider != "ollama" and not key:
            key = ai_router._resolve_key(data.provider, config)
        return ai_router.list_models(data.provider, key, (base or "").strip())
    except quotas.QuotaExceededError as e:
        activity.finish(op_id, status="error", detail=str(e)[:200])
        raise HTTPException(429, str(e))
    except ai_router.ProviderConfigError as e:
        raise HTTPException(400, str(e))


@app.put("/api/onboarding/ai")
def onboarding_ai(data: OnboardingAI, user: User = Depends(get_current_user)):
    if data.provider not in ("anthropic", "gemini", "openai", "ollama"):
        raise HTTPException(400, "Unknown provider")
    config = storage.load_config(user.id)
    config.fast_provider = config.strong_provider = data.provider
    key = data.api_key.strip()
    if data.provider in ("anthropic", "gemini", "openai") and key:
        setattr(config, f"{data.provider}_api_key", key)
    if data.provider == "ollama":
        config.ollama_url = data.ollama_url.strip()
        config.ollama_model = data.ollama_model.strip()
    if data.provider == "openai":
        config.openai_base_url = data.openai_base_url.strip()
    config.fast_model = config.strong_model = ("" if data.provider == "ollama" else data.model.strip())  # blank = auto
    storage.save_config(user.id, config)
    return {"ok": True}


@app.put("/api/onboarding/preferences")
def onboarding_preferences(data: OnboardingPreferences, user: User = Depends(get_current_user)):
    config = storage.load_config(user.id)
    config.scheduled_search_terms = _clean_list(data.job_titles)
    config.scheduled_search_location = data.location.strip()
    if data.work_mode in ("remote", "hybrid", "onsite", "any"):
        config.scheduled_search_remote = data.work_mode == "remote"
        config.scheduled_search_hybrid = data.work_mode in ("hybrid", "any")
        config.scheduled_search_onsite = data.work_mode in ("onsite", "any")
    # The wizard only has one resume slot (uploaded in the previous step, into "base"),
    # so a pay target entered here applies to that lane. Lane-specific overrides for
    # additional resumes are set later in Settings → Resumes.
    if data.w2_salary_max or data.contract_hourly_max:
        lane_pay = dict(config.resume_lane_pay or {})
        lane_pay["base"] = LanePayTarget(
            w2_salary_min=max(0, data.w2_salary_min), w2_salary_max=max(0, data.w2_salary_max),
            contract_hourly_min=max(0, data.contract_hourly_min), contract_hourly_max=max(0, data.contract_hourly_max),
        )
        config.resume_lane_pay = lane_pay
    config.deal_breakers = _clean_list(data.deal_breakers)
    config.preferred_keywords = _clean_list(data.preferred_keywords)
    storage.save_config(user.id, config)
    scheduler.update_schedule(config, user.id)
    return {"ok": True}


@app.post("/api/onboarding/complete")
def onboarding_complete(user: User = Depends(get_current_user)):
    config = storage.load_config(user.id)
    config.onboarding_completed = True
    storage.save_config(user.id, config)
    return {"ok": True}


@app.post("/api/onboarding/reset")
def onboarding_reset(user: User = Depends(get_current_user)):
    """Re-open the setup wizard (Settings → "Run setup again"). Changes no data."""
    config = storage.load_config(user.id)
    config.onboarding_completed = False
    storage.save_config(user.id, config)
    return {"ok": True}


@app.get("/api/resumes")
def list_resumes(user: User = Depends(get_current_user)):
    variants = ["director", "base", "contract", "full_history"]
    result = {}
    for v in variants:
        text = storage.load_resume_text(user.id, v)
        original = storage.load_resume_original(user.id, v)
        result[v] = {
            "loaded": bool(text),
            "length": len(text),
            "preview": text[:200] + "..." if len(text) > 200 else text,
            "has_original": bool(original),
            "original_filename": original[1] if original else "",
        }
    return result


@app.put("/api/resumes/{variant}")
async def upload_resume(variant: str, request: Request, user: User = Depends(get_current_user)):
    if variant not in ["director", "base", "contract", "full_history"]:
        raise HTTPException(400, "Invalid variant")
    body = await request.json()
    content = body.get("content", "")
    storage.save_resume_text(user.id, variant, content)
    storage.delete_resume_original(user.id, variant)  # pasted text replaces any uploaded file
    return {"ok": True, "variant": variant, "length": len(content)}


@app.put("/api/resumes/{variant}/upload-docx")
async def upload_resume_docx(variant: str, user: User = Depends(get_current_user), file: UploadFile = File(...)):
    """Upload a .docx resume directly instead of pasting text — extracts text via docx_utils."""
    if variant not in ["director", "base", "contract", "full_history"]:
        raise HTTPException(400, "Invalid variant")
    if not file.filename.lower().endswith(".docx"):
        raise HTTPException(400, "Only .docx files are supported")
    import tempfile
    data = await file.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(400, "File is too large (10 MB max)")
    with tempfile.NamedTemporaryFile(suffix=".docx") as tmp:
        tmp.write(data)
        tmp.flush()
        try:
            content = docx_utils.extract_text_from_docx(tmp.name)
        except Exception as e:
            raise HTTPException(400, f"Could not read .docx file: {str(e)}")
    if not content.strip():
        raise HTTPException(400, "No text found in that .docx file")
    storage.save_resume_text(user.id, variant, content)
    storage.save_resume_original(user.id, variant, data, file.filename)
    return {"ok": True, "variant": variant, "length": len(content)}


@app.get("/api/resumes/{variant}/original")
def download_resume_original(variant: str, user: User = Depends(get_current_user)):
    """Download the .docx this variant was last uploaded from."""
    if variant not in ["director", "base", "contract", "full_history"]:
        raise HTTPException(400, "Invalid variant")
    original = storage.load_resume_original(user.id, variant)
    if not original:
        raise HTTPException(404, "No original file stored for that resume (it was pasted, or uploaded before files were kept)")
    path, name = original
    return FileResponse(
        path, filename=name,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


# ── Writing samples (voice/style guidance for generated cover letters and resumes) ──

@app.get("/api/writing-samples")
def list_writing_samples(user: User = Depends(get_current_user)):
    return {
        "enabled": writing_samples.is_enabled(user.id),
        "samples": writing_samples.list_samples(user.id),
        "limits": {"max_samples": writing_samples.MAX_SAMPLES, "max_sample_chars": writing_samples.MAX_SAMPLE_CHARS,
                   "prompt_budget_chars": writing_samples.PROMPT_BUDGET_CHARS,
                   "extensions": list(writing_samples.ALLOWED_EXTENSIONS)},
    }


@app.post("/api/writing-samples")
async def add_writing_sample(request: Request, user: User = Depends(get_current_user)):
    """Add a pasted writing sample: JSON {"name": str, "content": str}."""
    body = await request.json()
    try:
        return writing_samples.add_sample(user.id, str(body.get("name", "")), str(body.get("content", "")))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/writing-samples/upload")
async def upload_writing_sample(user: User = Depends(get_current_user), file: UploadFile = File(...), name: str = ""):
    """Upload a writing sample file (.docx, .pdf, .txt, .md); text is extracted and stored."""
    data = await file.read(writing_samples.MAX_FILE_BYTES + 1)
    if len(data) > writing_samples.MAX_FILE_BYTES:
        raise HTTPException(400, "File is too large (5 MB max)")
    try:
        text = writing_samples.extract_text(data, file.filename or "")
        return writing_samples.add_sample(user.id, name, text, file.filename or "")
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.put("/api/writing-samples/settings")
async def put_writing_samples_settings(request: Request, user: User = Depends(get_current_user)):
    body = await request.json()
    if not isinstance(body.get("enabled"), bool):
        raise HTTPException(400, "enabled must be true or false")
    writing_samples.set_enabled(user.id, body["enabled"])
    return {"ok": True, "enabled": body["enabled"]}


@app.get("/api/writing-samples/{sample_id}")
def get_writing_sample(sample_id: str, user: User = Depends(get_current_user)):
    text = writing_samples.get_text(user.id, sample_id)
    if text is None:
        raise HTTPException(404, "No such writing sample")
    meta = next((m for m in writing_samples.list_samples(user.id) if m["id"] == sample_id), {"id": sample_id})
    return {**meta, "content": text}


@app.delete("/api/writing-samples/{sample_id}")
def delete_writing_sample(sample_id: str, user: User = Depends(get_current_user)):
    if not writing_samples.delete_sample(user.id, sample_id):
        raise HTTPException(404, "No such writing sample")
    return {"ok": True}


# ── Resume template (user-uploaded layout for tailored resumes) ─────────────

@app.get("/api/resume-template")
def get_resume_template(user: User = Depends(get_current_user)):
    import resume_template
    return resume_template.template_info(user.id)


@app.put("/api/resume-template")
async def upload_resume_template(user: User = Depends(get_current_user), file: UploadFile = File(...)):
    """Upload a .docx whose layout tailored resumes should copy."""
    import resume_template
    data = await file.read(resume_template.MAX_TEMPLATE_BYTES + 1)
    try:
        return resume_template.save_template(user.id, data, file.filename or "")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(400, f"Could not read template: {e}")


@app.delete("/api/resume-template")
def delete_resume_template(user: User = Depends(get_current_user)):
    import resume_template
    resume_template.delete_template(user.id)
    return {"ok": True}


@app.get("/api/resume-template/preview")
def preview_resume_template(user: User = Depends(get_current_user)):
    """Render sample resume content through the user's template."""
    import resume_template
    if not resume_template.has_template(user.id):
        raise HTTPException(404, "No resume template uploaded")
    out = storage.get_generated_dir(user.id) / "template_preview.docx"
    try:
        resume_template.render_sample(user.id, out)
    except Exception as e:
        raise HTTPException(500, f"Template render failed: {e}")
    return FileResponse(out, filename="template_preview.docx")


@app.delete("/api/resumes/{variant}")
def delete_resume(variant: str, user: User = Depends(get_current_user)):
    """Delete a stored resume variant's text."""
    if variant not in ["director", "base", "contract", "full_history"]:
        raise HTTPException(400, "Invalid variant")
    if not storage.delete_resume_text(user.id, variant):
        raise HTTPException(404, "That resume is not loaded")
    return {"ok": True, "variant": variant}


@app.get("/api/resumes/{variant}/text")
def get_resume_text(variant: str, user: User = Depends(get_current_user)):
    """Get full resume text for a variant."""
    if variant not in ["director", "base", "contract", "full_history"]:
        raise HTTPException(400, "Invalid variant")
    text = storage.load_resume_text(user.id, variant)
    return {"variant": variant, "content": text, "length": len(text)}


# ── Stats ─────────────────────────────────────────────────────────────────────

@app.get("/api/stats")
def dashboard_stats(user: User = Depends(get_current_user)):
    jobs = storage.load_all_jobs(user.id)
    by_status, by_lane, scores, follow_ups_due = {}, {}, [], 0
    ready_count = 0
    for j in jobs:
        by_status[j.status] = by_status.get(j.status, 0) + 1
        by_lane[j.market_lane] = by_lane.get(j.market_lane, 0) + 1
        if j.effective_total is not None:
            scores.append(j.effective_total)
        if j.follow_up_due:
            follow_ups_due += 1
        if j.ready_to_apply:
            ready_count += 1
    return {
        "total": len(jobs),
        "by_status": by_status,
        "by_lane": by_lane,
        "follow_ups_due": follow_ups_due,
        "ready_to_apply": ready_count,
        "avg_score": round(sum(scores) / len(scores), 1) if scores else 0,
        "score_distribution": {
            "high_8_10": len([s for s in scores if s >= 8]),
            "mid_5_7": len([s for s in scores if 5 <= s <= 7]),
            "low_0_4": len([s for s in scores if s < 5]),
        },
    }


# ── Scheduler / Automation ────────────────────────────────────────────────────

@app.get("/api/scheduler/status")
def scheduler_status(user: User = Depends(get_current_user)):
    """Get current scheduler status, next run, and config."""
    return scheduler.get_schedule_status(user.id)


def _job_label(job) -> str:
    company = job.company or "Unknown company"
    title = job.title or "Untitled"
    return f"{company}: {title}"


def _intake_label(job) -> str:
    src = (job.source or "").lower()
    if src.startswith("jobspy_"):
        return f"Scraped ({src[len('jobspy_'):].title()})"
    if src == "linkedin_email_alert":
        return "LinkedIn email alert"
    return {
        IntakeSource.MANUAL_PASTE: "Pasted JD",
        IntakeSource.URL_SCRAPE: "Added from URL",
        IntakeSource.EMAIL_FORWARD: "Forwarded email",
        IntakeSource.API: "Added via API",
    }.get(job.intake_source, "Added")


def build_history(user_id: str, before: str, limit: int = 150) -> list[dict]:
    """
    Reconstruct historical activity events from job storage (job creation,
    resume/cover-letter generation) — data that already persists on each
    Job, so no separate event log is needed. Only returns events older than
    `before` (the current process's start time); everything since then is
    covered live by activity.py, so the two never overlap.
    """
    events = []
    for job in storage.load_all_jobs(user_id):
        if job.created_at < before:
            events.append({
                "type": "job-added", "job_id": job.id,
                "detail": f"{_intake_label(job)} — {_job_label(job)}",
                "started_at": job.created_at, "finished_at": job.created_at,
                "status": "done",
            })
        if job.tailored_resume_docx and job.updated_at < before:
            events.append({
                "type": "resume-generated", "job_id": job.id,
                "detail": _job_label(job),
                "started_at": job.updated_at, "finished_at": job.updated_at,
                "status": "done",
            })
        for cl in job.cover_letters:
            if cl.created_at < before:
                events.append({
                    "type": "cover-letters-generated", "job_id": job.id,
                    "detail": _job_label(job),
                    "started_at": cl.created_at, "finished_at": cl.created_at,
                    "status": "done",
                })
                break  # one event per job, not per variant
    events.sort(key=lambda e: e["finished_at"], reverse=True)
    return events[:limit]


@app.get("/api/activity")
def get_activity(user: User = Depends(get_current_user)):
    """
    Combined status + history feed for the Activity tab: in-flight agent
    operations, a merged log of live (this-process) and reconstructed
    (from job storage) events — job adds, scoring, resume/cover-letter
    generation — plus the score-all batch runner and daily scheduler.
    """
    snap = activity.snapshot()
    history = build_history(user.id, before=activity.PROCESS_STARTED_AT)
    merged = sorted(
        snap["recent"] + history,
        key=lambda e: e.get("finished_at") or e.get("started_at") or "",
        reverse=True,
    )[:150]
    return {
        "active": snap["active"],
        "recent": merged,
        "score_all": {
            "running": _score_task["running"],
            "total": _score_task["total"],
            "done": _score_task["done"],
            "scored": _score_task["scored"],
            "errors": _score_task["errors"],
            "current": _score_task["current"],
            "started_at": _score_task["started_at"],
            "finished_at": _score_task["finished_at"],
        },
        "scheduler": scheduler.get_schedule_status(user.id),
        "recent_runs": scheduler.get_recent_logs(5),
    }


@app.post("/api/scheduler/run-now")
def scheduler_run_now(user: User = Depends(get_current_user)):
    """Manually trigger the daily search pipeline."""
    try:
        result = scheduler.run_pipeline_now(user.id)
        return result
    except Exception as e:
        raise HTTPException(500, f"Pipeline failed: {str(e)}")


@app.get("/api/resumes/missing")
def missing_resumes(threshold: int | None = None, user: User = Depends(get_current_user)):
    """Scored jobs at/above the threshold (default: the auto-generate threshold) with no tailored resume."""
    if threshold is None:
        threshold = storage.load_config(user.id).auto_generate_threshold
    return backfill.summarize(user.id, threshold)


@app.post("/api/resumes/generate-missing")
async def generate_missing_resumes(request: Request, user: User = Depends(get_current_user)):
    """Start generating the missing resumes in the background; poll GET /api/resumes/missing."""
    body = await request.json() if (await request.body()) else {}
    threshold = int(body.get("threshold") or storage.load_config(user.id).auto_generate_threshold)
    limit = body.get("limit")
    try:
        backfill.start_background(user.id, threshold, int(limit) if limit else None)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"started": True, "threshold": threshold}


@app.post("/api/resumes/cancel-generate")
def cancel_generate_missing(user: User = Depends(get_current_user)):
    """Stop the running backfill after the resume currently being generated."""
    return {"cancelling": backfill.cancel(user.id)}


@app.get("/api/research/missing")
def unresearched_jobs(threshold: int | None = None, user: User = Depends(get_current_user)):
    """Scored jobs at/above the threshold (default: the auto-research threshold) with no company research."""
    if threshold is None:
        threshold = storage.load_config(user.id).auto_research_threshold
    return research_batch.summarize(user.id, threshold)


@app.post("/api/research/run-missing")
async def research_missing_companies(request: Request, user: User = Depends(get_current_user)):
    """Start researching the unresearched companies in the background; poll GET /api/research/missing."""
    body = await request.json() if (await request.body()) else {}
    threshold = int(body.get("threshold") or storage.load_config(user.id).auto_research_threshold)
    limit = body.get("limit")
    try:
        research_batch.start_background(user.id, threshold, int(limit) if limit else None)
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return {"started": True, "threshold": threshold}


@app.post("/api/research/cancel")
def cancel_research_missing(user: User = Depends(get_current_user)):
    """Stop the running batch after the company currently being researched."""
    return {"cancelling": research_batch.cancel(user.id)}


@app.get("/api/scheduler/logs")
def scheduler_logs(count: int = 10, user: User = Depends(get_current_user)):
    """Get recent scheduler run logs."""
    return scheduler.get_recent_logs(count)


# ── Static, marketing & root ─────────────────────────────────────────────────

import marketing_site

app.mount("/static", StaticFiles(directory="static"), name="static")
marketing_site.register_marketing_routes(app)


@app.get("/app", include_in_schema=False)
def serve_app():
    return FileResponse("static/index.html")


@app.get("/")
def serve_root(request: Request):
    if marketing_site.marketing_root_enabled():
        from auth import get_session_from_cookie
        session = get_session_from_cookie(request)
        authed = bool(session and session_is_valid(session))
        return marketing_site.serve_root_or_marketing(request, authed)
    return FileResponse("static/index.html")


if __name__ == "__main__":
    port = int(os.environ.get("APP_PORT", 8094))
    uvicorn.run(app, host="0.0.0.0", port=port)
