"""Author: Codex. Staging-only inbox ledger. No MIME, SMTP secrets or arbitrary tasks."""

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager

import storage

DAY = 86400


def now():
    return int(time.time())


def enabled():
    return (
        os.getenv("JSHQ_INBOX_MODE") == "synthetic"
        and len(os.getenv("JSHQ_INBOX_SECRET", "")) >= 32
    )


def allowed(uid):
    return enabled() and uid and uid in os.getenv("JSHQ_INBOX_USERS", "").split(",")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def limits():
    return {
        k: max(0, min(n, int(os.getenv("JSHQ_INBOX_" + k.upper(), n))))
        for k, n in {
            "messages": 10,
            "candidates": 20,
            "imports": 50,
            "queue": 200,
        }.items()
    }


def address(generation):
    secret = os.environ["JSHQ_INBOX_SECRET"].encode()
    token = hmac.new(
        secret, ("address:" + generation).encode(), hashlib.sha256
    ).hexdigest()[:48]
    return "jobs-" + token + "@inbox.example.invalid"


def new_alias():
    seed = secrets.token_hex(24)
    return seed, digest(address(seed))


def path():
    return storage.DATA_DIR / "job-inbox.sqlite3"


SCHEMA = """
CREATE TABLE IF NOT EXISTS aliases(
 uid TEXT PRIMARY KEY, generation TEXT NOT NULL UNIQUE, lookup TEXT UNIQUE NOT NULL, active INTEGER NOT NULL,
 auto_import INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS senders(
 uid TEXT REFERENCES aliases ON DELETE CASCADE, email TEXT, token TEXT,
 expires INTEGER, verified INTEGER DEFAULT 0, PRIMARY KEY(uid,email));
CREATE TABLE IF NOT EXISTS messages(
 uid TEXT REFERENCES aliases ON DELETE CASCADE, id TEXT, sender TEXT, created INTEGER,
 state TEXT, reason TEXT, attempts INTEGER DEFAULT 0, due INTEGER DEFAULT 0,
 lease TEXT, prior_imported INTEGER DEFAULT 0, prior_duplicates INTEGER DEFAULT 0, PRIMARY KEY(uid,id));
CREATE INDEX IF NOT EXISTS inbox_due ON messages(state,due);
CREATE INDEX IF NOT EXISTS inbox_history ON messages(uid,created);
CREATE TABLE IF NOT EXISTS candidates(
 uid TEXT, mid TEXT, id TEXT, payload TEXT, state TEXT, job_id TEXT DEFAULT '',
 PRIMARY KEY(uid,mid,id), FOREIGN KEY(uid,mid) REFERENCES messages ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS events(
 event TEXT PRIMARY KEY, uid TEXT REFERENCES aliases ON DELETE CASCADE,
 fingerprint TEXT, created INTEGER, UNIQUE(uid,fingerprint));
CREATE TABLE IF NOT EXISTS counters(
 uid TEXT, kind TEXT, bucket INTEGER, n INTEGER, PRIMARY KEY(uid,kind,bucket));
"""


@contextmanager
def transaction():
    storage.DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.close(os.open(path(), os.O_CREAT | os.O_RDWR, 0o600))
    db = sqlite3.connect(path(), timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA secure_delete=ON")
        db.executescript(SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        db.close()


def purge(db):
    t = now()
    db.execute("DELETE FROM senders WHERE verified=0 AND expires<=?", (t,))
    db.execute(
        """UPDATE messages SET
        prior_imported=(SELECT count(*) FROM candidates WHERE uid=messages.uid AND mid=messages.id AND state='imported'),
        prior_duplicates=(SELECT count(*) FROM candidates WHERE uid=messages.uid AND mid=messages.id AND state='duplicate')
        WHERE created<=? AND sender!=''""",
        (t - 14 * DAY,),
    )
    db.execute(
        "DELETE FROM candidates WHERE (uid,mid) IN (SELECT uid,id FROM messages WHERE created<=?)",
        (t - 14 * DAY,),
    )
    db.execute(
        """UPDATE messages SET sender='', state=CASE WHEN state IN
        ('queued','processing','failed','review') THEN 'expired' ELSE state END
        WHERE created<=? AND sender!=''""",
        (t - 14 * DAY,),
    )
    db.execute("DELETE FROM messages WHERE created<=?", (t - 30 * DAY,))
    db.execute("DELETE FROM events WHERE created<=?", (t - 30 * DAY,))
    db.execute("DELETE FROM counters WHERE bucket<=?", (t - 90 * DAY,))


def forget(uid):
    if path().exists():
        with transaction() as db:
            db.execute("DELETE FROM aliases WHERE uid=?", (uid,))
            db.execute("DELETE FROM counters WHERE uid=?", (uid,))


def count(db, uid, kind, cap=None, window=DAY):
    bucket = now() // window * window
    row = db.execute(
        """INSERT INTO counters VALUES (?,?,?,1)
        ON CONFLICT(uid,kind,bucket) DO UPDATE SET n=n+1 RETURNING n""",
        (uid, kind, bucket),
    ).fetchone()
    return cap is None or row[0] <= cap


def full(db):
    return (
        db.execute(
            "SELECT count(*) FROM messages WHERE state IN ('queued','processing')"
        ).fetchone()[0]
        >= limits()["queue"]
    )


def accept(event):
    """Input is a validated relay report, never an email or a provider's raw webhook."""
    with transaction() as db:
        purge(db)
        if not count(db, "", "relay", 120, 60):
            return 503
        row = db.execute(
            """SELECT a.uid FROM aliases a JOIN senders s USING(uid)
            WHERE lookup=? AND active=1 AND verified=1 AND email=?""",
            (digest(event.recipient), event.sender),
        ).fetchone()
        if not row or not allowed(row[0]) or not event.authenticated:
            count(db, "", "rejected")
            return 204
        uid = row[0]
        if db.execute(
            "SELECT 1 FROM events WHERE event=? OR (uid=? AND fingerprint=?)",
            (event.event, uid, event.fingerprint),
        ).fetchone():
            count(db, uid, "replay")
            return 204
        if event.candidates and event.state in ("ok", "review") and full(db):
            return 503
        if not count(db, uid, "attempt", 30, 3600):
            return 503
        state = event.state
        reason = ""
        policy = limits()
        if state in ("ok", "review"):
            if not event.candidates:
                state = "no_jobs" if state == "ok" else "review"
                reason = "unknown_template" if state == "review" else ""
            elif len(event.candidates) > policy["candidates"]:
                state, reason = "blocked", "candidate_limit"
            elif not count(db, uid, "messages", policy["messages"]):
                state, reason = "blocked", "message_limit"
            else:
                reason = "review_required" if state == "review" else ""
                state = "queued"
        mid = secrets.token_hex(16)
        db.execute(
            "INSERT INTO events VALUES (?,?,?,?)",
            (event.event, uid, event.fingerprint, now()),
        )
        db.execute(
            "INSERT INTO messages(uid,id,sender,created,state,reason) VALUES(?,?,?,?,?,?)",
            (
                uid,
                mid,
                event.sender if state not in ("blocked", "junk") else "",
                now(),
                state,
                reason,
            ),
        )
        if state == "queued":
            for item in event.candidates:
                db.execute(
                    "INSERT INTO candidates(uid,mid,id,payload,state) VALUES(?,?,?,?,?)",
                    (
                        uid,
                        mid,
                        secrets.token_hex(16),
                        item.model_dump_json(),
                        "pending",
                    ),
                )
        count(db, uid, "received_" + state)
        return 204


def finish(db, uid, mid):
    states = {
        r[0]
        for r in db.execute(
            "SELECT state FROM candidates WHERE uid=? AND mid=?", (uid, mid)
        )
    }
    state = (
        "review"
        if "review" in states
        else "imported"
        if "imported" in states
        else "duplicates"
    )
    db.execute(
        """UPDATE messages SET state=?,lease=NULL,reason=CASE WHEN ?='review'
        THEN reason ELSE '' END WHERE uid=? AND id=?""",
        (state, state, uid, mid),
    )
    count(db, uid, "finished_" + state)


def apply(db, row, edits=None):
    from inbox_import import import_candidate

    item = json.loads(row["payload"])
    uid, mid, cid = row["uid"], row["mid"], row["id"]
    if edits:
        item.update(title=edits.title, company=edits.company, reviewed=True)
    state, job_id = "review", ""
    if edits or (
        row["auto_import"]
        and item["confidence"] == "high"
        and row["reason"] != "review_required"
    ):
        bucket = now() // DAY * DAY
        usage = db.execute(
            "SELECT n FROM counters WHERE uid=? AND kind='imports' AND bucket=?",
            (uid, bucket),
        ).fetchone()
        reason = ""
        if storage.load_config(uid, initialize=False).job_search_paused:
            reason = "search_paused"
        elif (usage[0] if usage else 0) >= limits()["imports"]:
            reason = "import_limit"
        else:
            result = import_candidate(uid, item, digest(uid + "|" + mid + "|" + cid))
            state, job_id = result["state"], result.get("job_id") or ""
            if state == "imported":
                count(db, uid, "imports")
            elif state == "review":
                reason = "review_required"
        if reason:
            db.execute(
                "UPDATE messages SET reason=? WHERE uid=? AND id=?", (reason, uid, mid)
            )
    db.execute(
        "UPDATE candidates SET state=?,job_id=?,payload=? WHERE uid=? AND mid=? AND id=?",
        (state, job_id, json.dumps(item), uid, mid, cid),
    )
    count(db, uid, "candidate_" + state)


def work_once():
    """Claim one message. Check the lease again before each filesystem side effect."""
    if not enabled():
        return False
    with transaction() as db:
        purge(db)
        row = db.execute(
            """SELECT m.* FROM messages m JOIN aliases a USING(uid)
            WHERE active=1 AND state IN ('queued','processing') AND due<=?
            ORDER BY due,created LIMIT 1""",
            (now(),),
        ).fetchone()
        if not row:
            return False
        uid, mid = row["uid"], row["id"]
        if not allowed(uid) or row["attempts"] >= 3:
            db.execute(
                "UPDATE messages SET state='failed', reason='attempt_limit' WHERE uid=? AND id=?",
                (uid, mid),
            )
            return True
        lease = secrets.token_hex(16)
        db.execute(
            """UPDATE messages SET state='processing',attempts=attempts+1,lease=?,due=?
            WHERE uid=? AND id=?""",
            (lease, now() + 120, uid, mid),
        )
    try:
        while True:
            with transaction() as db:
                current = db.execute(
                    """SELECT * FROM messages JOIN aliases USING(uid)
                    WHERE uid=? AND id=? AND active=1 AND lease=? AND state='processing'""",
                    (uid, mid, lease),
                ).fetchone()
                if not current or not allowed(uid):
                    break
                item = db.execute(
                    """SELECT c.*,a.auto_import,m.reason FROM candidates c
                    JOIN aliases a USING(uid) JOIN messages m ON m.uid=c.uid AND m.id=c.mid
                    WHERE c.uid=? AND c.mid=? AND c.state='pending' LIMIT 1""",
                    (uid, mid),
                ).fetchone()
                if not item:
                    finish(db, uid, mid)
                    break
                apply(db, item)
    except Exception:  # noqa: BLE001 - queue boundary, limited retries
        # Never log content or upstream exception strings. Permanent failures are bounded.
        with transaction() as db:
            failed = row["attempts"] >= 2
            db.execute(
                """UPDATE messages SET state=?,due=?,reason=?,lease=NULL
                WHERE uid=? AND id=? AND lease=?""",
                (
                    "failed" if failed else "queued",
                    now() + 10 * 2 ** row["attempts"] + secrets.randbelow(6),
                    "temporary_failure" if failed else row["reason"],
                    uid,
                    mid,
                    lease,
                ),
            )
            count(db, uid, "dead_letter" if failed else "retry")
    return True
