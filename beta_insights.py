"""Author: Codex. Aggregate beta activity without storing page or ticket contents."""

import json
import logging
import sqlite3
import time
from collections import Counter, defaultdict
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
    db.execute("CREATE TABLE IF NOT EXISTS beta_start(day INTEGER PRIMARY KEY)")
    db.execute(
        "INSERT INTO beta_start SELECT ? WHERE NOT EXISTS (SELECT 1 FROM beta_start)",
        (today,),
    )
    db.execute("DELETE FROM beta_days WHERE day < ?", (today - 59,))


def record(uid, *, feedback=False):
    if not auth.beta_review_enabled() or not local_users.is_local_id(uid):
        return
    try:
        today = int(time.time()) // DAY
        with mail.database() as db:
            _tables(db, today)
            db.execute(
                """INSERT INTO beta_days(account,day,opened,tickets) VALUES(?,?,?,?)
                ON CONFLICT(account,day) DO UPDATE SET
                opened=max(opened,excluded.opened), tickets=tickets+excluded.tickets""",
                (_key(uid), today, int(not feedback), int(feedback)),
            )
    except (OSError, sqlite3.Error):
        log.warning("Unable to record beta activity")


def _jobs(base, totals):
    # Read one record at a time, including archives. Avoid populating the shared job cache.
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


def _has_resume(base):
    for path in (base / "resumes").glob("*.txt"):
        try:
            if path.is_file() and path.stat().st_size:
                return True
        except OSError:
            continue
    return False


def summary():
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
    admin = auth.get_admin_user_id()
    users = [u for u in local_users.list_users() if u["id"] != admin]
    totals = Counter(
        dict.fromkeys(
            (
                "setup",
                "resume",
                "jobs",
                "scored",
                "applied",
                "unreadable",
                "scores",
                "resumes",
                "cover_letters",
                "feedback",
                "active7",
                "active30",
            ),
            0,
        )
    )
    retention = {n: {"eligible": 0, "returned": 0} for n in (7, 30)}
    for user in users:
        uid = user["id"]
        key = _key(uid)
        days = visits[key]
        totals["feedback"] += tickets[key]
        joined = user["created_at"] // DAY
        for n, cohort in retention.items():
            totals[f"active{n}"] += int(any(day > today - n for day in days))
            # Last 30 completed anniversary dates. Never infer visits before measurement.
            if joined >= start and today - 30 <= joined + n < today:
                cohort["eligible"] += 1
                cohort["returned"] += int(joined + n in days)
        base = storage.get_user_dir(uid)
        cfg = storage.load_config(uid, initialize=False)
        totals["setup"] += int(cfg.onboarding_completed)
        totals["resume"] += int(_has_resume(base))
        usage = quotas.get_usage(uid, cfg)
        for kind in ("scores", "resumes", "cover_letters"):
            totals[kind] += usage[kind]["used"]
        _jobs(base, totals)
    return dict(totals, registered=len(users), retention=retention, since=start * DAY)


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
