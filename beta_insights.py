"""Author: Codex. Admin beta reporting without storing page or ticket contents."""

import json
import logging
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256
from statistics import median

import auth
import local_users
import quotas
import storage
import transactional_email as mail

DAY = 86400
log = logging.getLogger(__name__)


def _key(uid):
    return sha256(uid.encode()).hexdigest()


def _tables(db, today):
    db.execute("""CREATE TABLE IF NOT EXISTS beta_days(
        account TEXT, day INTEGER, opened INTEGER DEFAULT 0, tickets INTEGER DEFAULT 0,
        PRIMARY KEY(account,day))""")
    db.execute("""CREATE TABLE IF NOT EXISTS beta_totals(
        account TEXT PRIMARY KEY, login INTEGER, seen INTEGER,
        scores INTEGER DEFAULT 0, resumes INTEGER DEFAULT 0, cover_letters INTEGER DEFAULT 0)""")
    db.execute("CREATE TABLE IF NOT EXISTS beta_start(day INTEGER PRIMARY KEY)")
    db.execute(
        "INSERT INTO beta_start SELECT ? WHERE NOT EXISTS (SELECT 1 FROM beta_start)",
        (today,),
    )
    db.execute("DELETE FROM beta_days WHERE day < ?", (today - 59,))


def record(uid, *, feedback=False, login=False, unit=None):
    if not auth.beta_review_enabled() or not local_users.is_local_id(uid):
        return
    try:
        now = int(time.time())
        today = now // DAY
        with mail.database() as db:
            _tables(db, today)
            key = _key(uid)
            # Scheduled work consumes units, but is not evidence of a visit.
            db.execute(
                """INSERT INTO beta_totals(account,login,seen,scores,resumes,cover_letters)
                VALUES(?,?,?,?,?,?) ON CONFLICT(account) DO UPDATE SET
                login=coalesce(excluded.login, login),seen=coalesce(excluded.seen, seen),
                scores=scores+excluded.scores,resumes=resumes+excluded.resumes,
                cover_letters=cover_letters+excluded.cover_letters""",
                (
                    key,
                    now if login else None,
                    None if unit else now,
                    int(unit == "scores"),
                    int(unit == "resumes"),
                    int(unit == "cover_letters"),
                ),
            )
            if unit is None:
                db.execute(
                    """INSERT INTO beta_days(account,day,opened,tickets) VALUES(?,?,1,?)
                    ON CONFLICT(account,day) DO UPDATE SET opened=1,tickets=tickets+excluded.tickets""",
                    (key, today, int(feedback)),
                )
    except (OSError, sqlite3.Error):
        log.warning("Unable to record beta activity")


def forget(uid):
    if not auth.beta_review_enabled():
        return
    with mail.database() as db:
        _tables(db, int(time.time()) // DAY)
        db.execute("DELETE FROM beta_days WHERE account=?", (_key(uid),))
        db.execute("DELETE FROM beta_totals WHERE account=?", (_key(uid),))


def _jobs(base, totals):
    # Read one record at a time, including archives. Avoid populating the shared job cache.
    latest = None
    for folder in ("jobs", "jobs_archive"):
        for path in (base / folder).glob("*.json"):
            try:
                job = json.loads(path.read_bytes())
                if not isinstance(job, dict):
                    raise TypeError
            except (OSError, TypeError, ValueError):
                totals["unreadable"] += 1
                continue
            totals["jobs"] += 1
            totals["scored"] += int(job.get("score") is not None)
            totals["applied"] += int(bool(job.get("applied_at")))
            totals["tailored"] += int(
                bool(job.get("tailored_resume") or job.get("tailored_resume_docx"))
            )
            totals["letters"] += int(bool(job.get("cover_letters")))
            history = job.get("score_history")
            scores = (
                sum(
                    isinstance(entry, dict) and entry.get("source", "model") == "model"
                    for entry in history
                )
                if isinstance(history, list)
                else 0
            )
            totals["model_scores"] += max(scores, int(job.get("score") is not None))
            if job.get("created_at"):
                try:
                    date = int(datetime.fromisoformat(job["created_at"]).timestamp())
                    latest = max(latest or date, date)
                except (TypeError, ValueError, OverflowError, OSError):
                    pass
    return latest


def _has_resume(base):
    for path in (base / "resumes").glob("*.txt"):
        try:
            if path.is_file() and path.stat().st_size:
                return True
        except OSError:
            continue
    return False


def segment(row):
    if row["unreadable"]:
        return "review"
    if row["applied"]:
        return "applied"
    if (
        row["tailored"]
        or row["letters"]
        or row["units_resumes"]
        or row["units_cover_letters"]
    ):
        return "documents"
    if row["model_scores"]:
        return "scored"
    if row["jobs"]:
        return "imported"
    if row["setup"] or row["resume"]:
        return "ready"
    return "setup"


def summary(include_all=False):
    today = int(time.time()) // DAY
    visits = defaultdict(set)
    tickets = Counter()
    with mail.database() as db:
        _tables(db, today)
        start = db.execute("SELECT min(day) FROM beta_start").fetchone()[0]
        for account, day, opened, count in db.execute("SELECT * FROM beta_days"):
            if opened:
                visits[account].add(day)
            if day >= today - 29:
                tickets[account] += count
        cumulative = {
            r[0]: r[1:]
            for r in db.execute(
                "SELECT account,login,seen,scores,resumes,cover_letters FROM beta_totals"
            )
        }
    admin = auth.get_admin_user_id()
    owners = {
        email.lower()
        for email, uid in (
            auth.load_system_config().get("oidc_email_map") or {}
        ).items()
        if uid == admin
    }
    users = local_users.list_users()
    owners.update(u["email"].lower() for u in users if u["id"] == admin)
    members = []
    totals = Counter()
    excluded = 0
    retention = {n: {"eligible": 0, "returned": 0} for n in (7, 30)}
    for user in users:
        uid = user["id"]
        if uid == admin:
            continue
        cfg = storage.load_config(uid, initialize=False)
        usage = quotas.get_usage(uid, cfg)
        email = user["email"].lower()
        local, _, domain = email.partition("@")
        internal = (
            not usage["has_any_limit"]
            or domain.endswith(".example")
            or local.split("+", 1)[0] + "@" + domain in owners
        )
        if internal and not include_all:
            excluded += 1
            continue
        key = _key(uid)
        login, seen, scores, resumes, letters = cumulative.get(
            key, (None, None, 0, 0, 0)
        )
        days = visits[key]
        joined = user["created_at"] // DAY
        base = storage.get_user_dir(uid)
        row = Counter(
            dict.fromkeys(
                (
                    "jobs",
                    "scored",
                    "model_scores",
                    "applied",
                    "unreadable",
                    "tailored",
                    "letters",
                ),
                0,
            )
        )
        row.update(
            setup=int(cfg.onboarding_completed),
            resume=int(_has_resume(base)),
            feedback=tickets[key],
            units_scores=scores,
            units_resumes=resumes,
            units_cover_letters=letters,
        )
        latest = _jobs(base, row)
        for n, cohort in retention.items():
            row[f"days{n}"] = sum(today - n < day <= today for day in days)
            row[f"active{n}"] = int(bool(row[f"days{n}"]))
            if joined >= start and today - 30 <= joined + n < today:
                cohort["eligible"] += 1
                cohort["returned"] += int(joined + n in days)
        for kind in ("scores", "resumes", "cover_letters"):
            row[kind] = usage[kind]["used"]
        totals.update(row)
        members.append(
            dict(
                row,
                name=user["name"],
                email=user["email"],
                joined=user["created_at"],
                login=login,
                seen=seen,
                latest=latest,
                usage=usage,
                stage="internal" if internal else segment(row),
            )
        )
    return dict(
        totals,
        registered=len(members),
        retention=retention,
        since=start * DAY,
        members=members,
        excluded=excluded,
    )


def queue_stats(db):
    rows = db.execute(
        "SELECT state,verified_at,reviewed_at FROM beta_requests WHERE verified_at IS NOT NULL"
    ).fetchall()
    counts = Counter(row[0] for row in rows)
    times = [
        end - begin
        for state, begin, end in rows
        if state == "approved" and end is not None
    ]
    return {"counts": counts, "median_seconds": median(times) if times else None}


# Author: Codex. Preview copy only. No recipient, send operation or schedule.
OUTREACH = {
    "setup": (
        "Did anything get in the way of getting started?",
        "Thanks for joining the Job Search HQ beta. Was there a step during setup that felt confusing or asked for more than you wanted to share? If you haven’t had time to try it yet, that’s fine too.",
    ),
    "ready": (
        "How did getting set up go?",
        "Were you able to get from setup to scoring a job? If something got in the way, what was the last step that worked? You can try a listing you already have by pasting the description into Add Job.",
    ),
    "imported": (
        "How was your first job search?",
        "Did you find any jobs worth scoring? If you did, was it clear how to get a match score, or did you run into a problem? If the results missed the mark, what were you hoping to find?",
    ),
    "scored": (
        "Did the job scores feel right?",
        "Did the higher-scoring jobs feel like good fits? We’d love to hear about a score you disagreed with and why. If you applied outside Job Search HQ, was it clear how to mark a job as Applied?",
    ),
    "documents": (
        "Were the application drafts useful?",
        "Did the jobs feel like a good fit, and did you agree with the scores? How much editing did your drafts need? If you applied outside Job Search HQ, was it easy to track that here?",
    ),
    "applied": (
        "How is application tracking working for you?",
        "Once you marked a job as Applied, was it easy to keep track of interviews and follow-ups? What’s one thing you still need to manage somewhere else?",
    ),
}


def preview(stage):
    subject, prompt = OUTREACH[stage]
    return mail.render_branded(
        mail.public_origin() + "/",
        subject,
        subject,
        prompt,
        "Open Job Search HQ",
        "A short reply is plenty. You can also use Help in the app to capture or upload a screenshot. Please hide private details first. To stop beta emails, reply with “unsubscribe”.",
    )
