"""Deployment-owned, branded account email. Author: Codex."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from html import escape
import logging
import os
from pathlib import Path
import smtplib
import sqlite3
import ssl
import time
from urllib.parse import urlsplit

logger = logging.getLogger("uvicorn.error")
MARKETING_URL = "https://ninjamonkey.dev/jobsearchhq/"
DEFAULT_LOGO = MARKETING_URL + "logo.png"


def public_origin():
    origin = (os.getenv("JSHQ_PUBLIC_APP_URL") or "http://localhost:8094").rstrip("/")
    url = urlsplit(origin)
    if (not url.hostname or url.username or url.password or url.path or url.query or url.fragment
            or (url.scheme != "https" and not (
                url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
            ))):
        raise ValueError("JSHQ_PUBLIC_APP_URL must be a trusted HTTPS origin or local loopback")
    return origin


def configured():
    return all(os.getenv(key) for key in (
        "JSHQ_PUBLIC_APP_URL", "JSHQ_TRANSACTIONAL_SMTP_HOST", "JSHQ_TRANSACTIONAL_FROM",
    ))


@dataclass(frozen=True)
class Message:
    subject: str
    text: str
    html: str


def render(kind, url, *, google=False, minutes=30, expires_at=None):
    invite_expiry = (f"Your invitation expires on {datetime.fromtimestamp(expires_at, timezone.utc):%Y-%m-%d at %H:%M UTC}."
                     if expires_at else "Your invitation expires in seven days.")
    copy = {
        "beta_review": (
            "New verified beta request | Job Search HQ",
            "A beta request is ready for review",
            "Someone confirmed their email address and is waiting for your decision.",
            "Review beta requests",
            "Sign in with your admin account to approve, waitlist or decline the request.",
        ),
        "beta_verify": (
            "Confirm your email for the Job Search HQ beta",
            "Confirm your email",
            "Confirm your email address so our team can review your request to test Job Search HQ.",
            "Review and confirm",
            "This link expires in 30 minutes. If you didn’t make this request, ignore this email.",
        ),
        "invite": (
            "You’re invited! Your job search just got an upgrade.",
            "Your next adventure starts here.",
            "You’ve been invited to Job Search HQ. Discover opportunities, focus on your strongest matches, and prepare tailored applications.",
            "Accept your invitation",
            ("Sign in with Google using your invited email address, or create a local account." if google
             else "Create a local account using your invited email address.") + " " + invite_expiry,
        ),
        "welcome": (
            "Welcome to Job Search HQ!",
            "Welcome aboard!",
            "Start by adding your résumé, choosing the roles you’re looking for, and setting your job search preferences.",
            "Set up my job search",
            "",
        ),
        "password_reset": (
            "Reset your Job Search HQ password",
            "Let’s get you back on track.",
            "We received a request to reset your Job Search HQ password.",
            "Reset my password",
            f"This link expires in {minutes} minutes and can only be used once. If you didn’t request it, ignore this email. Your password has not changed.",
        ),
        "password_changed": (
            "Your Job Search HQ password was changed",
            "Your password was changed",
            f"Your Job Search HQ password was changed on {datetime.now(timezone.utc):%Y-%m-%d at %H:%M UTC}.",
            "Get help",
            "If you didn’t make this change, contact support and request a password reset.",
        ),
        "google_recovery": (
            "Sign in to Job Search HQ with Google",
            "Get back into your workspace",
            "This Job Search HQ account signs in through Google.",
            "Recover your Google account",
            "If you didn’t request help, you can ignore this email.",
        ),
    }
    # Preview-only until trusted billing events and entitlements exist.
    billing = {
        "subscription_activated": ("Your subscription is active", "Your Job Search HQ subscription is active."),
        "payment_confirmed": ("Payment confirmed", "We received your Job Search HQ payment."),
        "payment_failed": ("Payment needs attention", "We couldn’t process your Job Search HQ payment."),
        "plan_changed": ("Your plan has changed", "Your Job Search HQ plan was updated."),
        "subscription_cancelled": ("Cancellation confirmed", "Your Job Search HQ subscription was cancelled."),
        "trial_expired": ("Your trial has ended", "Your Job Search HQ trial has ended."),
        "allowance_warning": ("Check your usage", "You’re approaching a usage limit in Job Search HQ."),
        "allowance_exhausted": ("Usage limit reached", "You’ve reached a usage limit in Job Search HQ."),
    }
    if kind in billing:
        headline, intro = billing[kind]
        copy[kind] = (headline + " | Job Search HQ", headline, intro, "View your account", "")
    return render_branded(url, *copy[kind])


def render_branded(url, subject, headline, intro, action, note):
    support = os.getenv("JSHQ_TRANSACTIONAL_REPLY_TO", "")
    support_url = "https://ninjamonkey.dev/#contact"
    logo = os.getenv("JSHQ_TRANSACTIONAL_LOGO_URL", DEFAULT_LOGO)
    if not logo.startswith("https://"):
        logo = DEFAULT_LOGO
    text = "\n\n".join(filter(None, [
        "Job Search HQ", headline, intro, f"{action}: {url}", note,
        f"Support: {support or support_url}", "A Ninjamonkey LLC product",
    ]))
    html = f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<body style="margin:0;background:#edf3f9;color:#102744;font-family:Arial,sans-serif">
<table role="presentation" width="100%" cellspacing="0" cellpadding="16"><tr><td align="center">
<table role="presentation" width="100%" cellspacing="0" cellpadding="24" style="max-width:600px;background:#fff;color:#102744">
<tr><td style="background:#0b1934;color:#fff;font-size:20px;font-weight:bold">
<img src="{escape(logo, quote=True)}" width="64" height="64" alt="Job Search HQ logo" style="vertical-align:middle;margin-right:10px"> Job Search HQ
</td></tr><tr><td>
<h1 style="font-size:26px;margin-top:0">{escape(headline)}</h1>
<p style="line-height:1.6">{escape(intro)}</p>
<p><a href="{escape(url, quote=True)}" style="display:inline-block;background:#a63e08;color:#fff;padding:14px 20px;font-weight:bold;text-decoration:none;border-radius:6px">{escape(action)}</a></p>
<p style="line-height:1.6">{escape(note)}</p>
</td></tr><tr><td style="background:#e8f4fb;color:#102744">
<a href="{support_url}" style="color:#174777">Support</a><br>A Ninjamonkey LLC product
</td></tr></table></td></tr></table></body></html>"""
    return Message(subject, text, html)


@contextmanager
def database():
    path = Path(os.environ.get("JSHQ_DATA_DIR", "/app/data")) / "transactional.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    db = sqlite3.connect(path, timeout=5)
    try:
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS delivery (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, account TEXT NOT NULL,
                created INTEGER NOT NULL, attempted INTEGER, status TEXT NOT NULL, error TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS throttle (
                key TEXT NOT NULL, created INTEGER NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS throttle_lookup ON throttle(key, created)")
            yield db
    finally:
        db.close()


def allow_attempt(limits):
    """Check and record all rate limits under one SQLite write lock."""
    now = int(time.time())
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM throttle WHERE created <= ?", (now - 3600,))
        for key, count, seconds in limits:
            recent = db.execute(
                "SELECT COUNT(*) FROM throttle WHERE key = ? AND created > ?", (key, now - seconds)
            ).fetchone()[0]
            if recent >= count:
                return False
        db.executemany("INSERT INTO throttle VALUES (?, ?)", ((key, now) for key, _, _ in limits))
    return True


def deliver(kind, account, recipient, message):
    """Submit once via deployment SMTP. Ambiguous delivery failures are not retried."""
    reference = make_msgid(domain="jshq")
    now = int(time.time())
    tracked = False
    status, error = "unavailable", None
    try:
        with database() as db:
            db.execute("INSERT INTO delivery VALUES (?, ?, ?, ?, NULL, ?, NULL)",
                       (reference, kind, account, now, "queued"))
        tracked = True
        if not configured():
            return status
        public_origin()
        email = EmailMessage()
        sender = os.environ["JSHQ_TRANSACTIONAL_FROM"]
        email["From"] = formataddr(("Job Search HQ", sender))
        email["To"] = recipient
        email["Subject"] = message.subject
        email["Message-ID"] = reference
        reply_to = os.getenv("JSHQ_TRANSACTIONAL_REPLY_TO")
        if reply_to:
            email["Reply-To"] = reply_to
        email.set_content(message.text)
        email.add_alternative(message.html, subtype="html")
        with database() as db:
            db.execute("UPDATE delivery SET attempted = ?, status = 'attempted' WHERE id = ?", (int(time.time()), reference))
        with smtplib.SMTP(os.environ["JSHQ_TRANSACTIONAL_SMTP_HOST"],
                          int(os.getenv("JSHQ_TRANSACTIONAL_SMTP_PORT", "587")), timeout=10) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            if os.getenv("JSHQ_TRANSACTIONAL_SMTP_USER"):
                smtp.login(os.environ["JSHQ_TRANSACTIONAL_SMTP_USER"], os.environ["JSHQ_TRANSACTIONAL_SMTP_PASSWORD"])
            smtp.send_message(email, from_addr=sender, to_addrs=[recipient])
            status = "submitted"
    except (OSError, ValueError, KeyError, smtplib.SMTPException, sqlite3.Error) as exc:
        status, error = "failed", type(exc).__name__
        logger.warning("JSHQ transactional email failed: type=%s category=%s", kind, error)
    finally:
        if tracked:
            try:
                with database() as db:
                    db.execute("UPDATE delivery SET status = ?, error = ? WHERE id = ?", (status, error, reference))
            except sqlite3.Error:
                logger.warning("JSHQ transactional email status could not be saved: type=%s", kind)
    return status


def welcome(account):
    if configured():
        try:
            link = public_origin() + "/"
        except ValueError:
            logger.warning("JSHQ welcome email unavailable: invalid public application origin")
            return
        deliver("welcome", account["id"], account["email"], render("welcome", link))
